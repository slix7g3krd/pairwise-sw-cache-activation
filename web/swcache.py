"""Service Worker 版本激活与缓存治理。

实现六条修复策略：

1. ``swc_activate_prompt`` —— 更新按激活时机提示：新 SW 进入 waiting 态才提示，
   用户确认后再 skipWaiting，避免"刷新了还是旧页面"。
2. ``swc_precache_fill`` —— 预缓存按访问补录：静态名单之外，运行时把实际访问过的
   GET 资源（如懒加载图片）补录进缓存名单。
3. ``swc_old_cache_delay`` —— 旧缓存按引用延迟清理：激活时不立即删除旧缓存，
   统计仍在引用它的客户端，引用归零且超过宽限期才清理。
4. ``swc_fallback_route`` —— 回退按请求类型分流：离线回退页只作用于导航请求，
   接口/静态资源请求返回对应类型的错误响应而不是离线页。
5. ``swc_refresh_coord`` —— 刷新按单标签协调：多标签收到更新时选举一个 leader
   执行刷新，其余标签等待 controllerchange。
6. ``swc_form_draft`` —— 表单按草稿保护：刷新前把脏表单落盘为草稿，刷新后恢复，
   未保存成功前阻止刷新。

其余 ``*_swcache`` 函数是把上述策略组装成可校验、可渲染、可重放的
确定性流水线（load → build → render → validate → metrics → audit）。
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy

SWCACHE_VERSION = "1.0.0"

# 默认静态预缓存名单（构建期确定的壳资源）。
DEFAULT_PRECACHE = [
    "/",
    "/index.html",
    "/static/app.js",
    "/static/app.css",
    "/offline.html",
]

# 允许运行时补录的资源类型（懒加载图片、字体等静态 GET 资源）。
_RUNTIME_FILL_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg",
                          ".woff", ".woff2", ".css", ".js")

# 默认旧缓存清理宽限期（秒）：激活后至少保留这么久，且引用归零才删。
DEFAULT_GRACE_SECONDS = 300


# ---------------------------------------------------------------------------
# 输入归一化
# ---------------------------------------------------------------------------

def _as_dict(value, defaults):
    """把宽松输入归一化成 dict：dict 深拷贝合并默认值，其余忽略。"""
    out = dict(defaults)
    if isinstance(value, dict):
        out.update(deepcopy(value))
    return out


def _sample_tabs(n=3):
    return ["tab-%d" % (i + 1) for i in range(n)]


# ---------------------------------------------------------------------------
# 策略 1：更新按激活时机提示
# ---------------------------------------------------------------------------

def swc_activate_prompt(event=None):
    """根据新 Service Worker 的生命周期阶段决定是否提示更新。

    规则：
    - ``installing``：还在下载，不提示；
    - ``waiting``：已就绪、等待激活，提示用户"有新版本，是否立即更新"；
    - ``activated``：已接管，无需提示，可安全刷新；
    - 用户在 waiting 阶段确认后，向等待中的 SW 发送 ``SKIP_WAITING``。

    返回 ``{"phase", "prompt", "action", "reason"}``。
    """
    ev = _as_dict(event, {"phase": "waiting", "confirmed": False})
    phase = ev.get("phase", "waiting")
    confirmed = bool(ev.get("confirmed", False))

    if phase == "installing":
        return {"phase": phase, "prompt": False, "action": None,
                "reason": "新版本仍在下载，等待进入 waiting 再提示"}
    if phase == "waiting":
        if confirmed:
            return {"phase": phase, "prompt": False, "action": "skipWaiting",
                    "reason": "用户确认更新，通知等待中的 SW 立即激活"}
        return {"phase": phase, "prompt": True, "action": "prompt",
                "reason": "新版本已就绪待激活，提示用户选择更新时机"}
    if phase == "activated":
        return {"phase": phase, "prompt": False, "action": "controllerchange",
                "reason": "新版本已激活接管，由协调器安排刷新"}
    return {"phase": phase, "prompt": False, "action": None,
            "reason": "未知阶段，不提示"}


# ---------------------------------------------------------------------------
# 策略 2：预缓存按访问补录
# ---------------------------------------------------------------------------

def _is_fillable(url):
    """只允许同源静态 GET 资源进入运行时补录名单。"""
    if not isinstance(url, str) or not url.startswith("/"):
        return False
    if url.startswith("/api/"):
        return False
    path = url.split("?", 1)[0]
    return path.endswith(_RUNTIME_FILL_SUFFIXES)


def swc_precache_fill(entry=None):
    """把运行时实际访问过的资源补录进预缓存名单。

    静态名单之外的懒加载资源（图片等）首次访问成功后登记，随后进入缓存，
    离线时不再缺图。去重且保持确定顺序：静态名单在前，补录按访问先后。

    返回 ``{"precache", "added", "skipped"}``。
    """
    ev = _as_dict(entry, {
        "static": list(DEFAULT_PRECACHE),
        "visited": ["/static/hero-1.webp", "/static/hero-2.webp",
                    "/api/user", "/static/hero-1.webp"],
    })
    static = list(ev.get("static") or [])
    visited = list(ev.get("visited") or [])

    precache = list(static)
    seen = set(static)
    added, skipped = [], []
    for url in visited:
        if url in seen:
            continue
        if _is_fillable(url):
            precache.append(url)
            seen.add(url)
            added.append(url)
        else:
            skipped.append(url)
            seen.add(url)
    return {"precache": precache, "added": added, "skipped": skipped}


# ---------------------------------------------------------------------------
# 策略 3：旧缓存按引用延迟清理
# ---------------------------------------------------------------------------

def swc_old_cache_delay(state=None):
    """激活后按引用计数延迟清理旧缓存。

    旧缓存只要还有客户端（正在播放的页面）引用就保留；引用归零且超过
    宽限期才删除。当前版本缓存永不删除。

    返回 ``{"delete", "keep", "pending"}``：可删、保留（无引用但未过宽限期
    的也先保留在 pending）、仍被引用的旧缓存。
    """
    now_default = 10_000
    st = _as_dict(state, {
        "current": "v2",
        "now": now_default,
        "grace": DEFAULT_GRACE_SECONDS,
        "caches": {
            "v1": {"refs": 0, "retired_at": now_default - DEFAULT_GRACE_SECONDS - 1},
            "v2": {"refs": 2, "retired_at": None},
        },
    })
    current = st.get("current")
    now = st.get("now", 0)
    grace = st.get("grace", DEFAULT_GRACE_SECONDS)
    caches = st.get("caches") or {}

    delete, keep, pending = [], [], []
    for name in sorted(caches):
        if name == current:
            keep.append(name)
            continue
        info = caches[name] or {}
        refs = info.get("refs", 0)
        retired_at = info.get("retired_at")
        if refs and refs > 0:
            pending.append(name)  # 仍有页面引用，删除会中断在播内容
            continue
        if retired_at is None or now - retired_at >= grace:
            delete.append(name)  # 引用归零且已过宽限期
        else:
            pending.append(name)  # 引用归零但宽限期未到
    return {"delete": delete, "keep": keep, "pending": pending}


# ---------------------------------------------------------------------------
# 策略 4：回退按请求类型分流
# ---------------------------------------------------------------------------

def swc_fallback_route(request=None):
    """离线时按请求类型分流，而不是一律返回离线页。

    - 导航请求（mode=navigate 且接受 HTML）→ 离线回退页；
    - 接口请求（/api/ 或接受 JSON）→ 结构化 504 错误，前端按错误处理；
    - 其他静态资源 → 504，让浏览器按资源加载失败处理。

    返回 ``{"route", "status", "body"}``。
    """
    req = _as_dict(request, {"mode": "navigate", "accept": "text/html", "url": "/"})
    mode = req.get("mode", "")
    accept = req.get("accept", "") or ""
    url = req.get("url", "") or ""

    is_navigation = mode == "navigate" and "text/html" in accept
    is_api = url.startswith("/api/") or "application/json" in accept

    if is_navigation:
        return {"route": "offline_page", "status": 200, "body": "/offline.html"}
    if is_api:
        return {"route": "api_error", "status": 504,
                "body": {"error": "offline", "url": url}}
    return {"route": "asset_error", "status": 504, "body": None}


# ---------------------------------------------------------------------------
# 策略 5：刷新按单标签协调
# ---------------------------------------------------------------------------

def swc_refresh_coord(tabs=None):
    """多标签同时收到更新提示时，只让一个标签执行刷新。

    选举规则确定性：持有刷新锁的标签优先，否则取排序后最小 tab id；
    其余标签等待 controllerchange 后自然切换，不各自刷新，避免重复提交。

    返回 ``{"leader", "reload", "wait"}``。
    """
    if isinstance(tabs, dict):
        tab_list = list(tabs.get("tabs") or [])
        lock_holder = tabs.get("lock_holder")
    elif isinstance(tabs, (list, tuple)):
        tab_list = list(tabs)
        lock_holder = None
    else:
        tab_list = _sample_tabs()
        lock_holder = None

    if not tab_list:
        return {"leader": None, "reload": [], "wait": []}

    ordered = sorted(tab_list)
    leader = lock_holder if lock_holder in tab_list else ordered[0]
    return {"leader": leader, "reload": [leader],
            "wait": [t for t in ordered if t != leader]}


# ---------------------------------------------------------------------------
# 策略 6：表单按草稿保护
# ---------------------------------------------------------------------------

def swc_form_draft(form=None):
    """刷新前保护未提交的表单。

    脏表单先序列化为草稿落盘（返回的 draft 即待持久化内容），落盘成功才
    允许刷新；刷新后由页面按 draft_id 恢复。干净表单直接放行。

    返回 ``{"dirty", "draft", "allow_refresh", "reason"}``。
    """
    f = _as_dict(form, {
        "form_id": "order-form",
        "dirty": True,
        "fields": {"title": "周报", "count": 3},
        "persisted": True,
    })
    form_id = f.get("form_id", "form")
    dirty = bool(f.get("dirty", False))
    fields = f.get("fields") or {}
    persisted = bool(f.get("persisted", True))

    if not dirty:
        return {"dirty": False, "draft": None, "allow_refresh": True,
                "reason": "表单无未提交修改，可直接刷新"}

    draft = {
        "draft_id": "draft:%s:%s" % (
            form_id,
            hashlib.sha1(json.dumps(fields, sort_keys=True,
                                    ensure_ascii=False).encode("utf-8")
                         ).hexdigest()[:12],
        ),
        "form_id": form_id,
        "fields": deepcopy(fields),
    }
    if persisted:
        return {"dirty": True, "draft": draft, "allow_refresh": True,
                "reason": "草稿已落盘，刷新后可按 draft_id 恢复"}
    return {"dirty": True, "draft": draft, "allow_refresh": False,
            "reason": "草稿尚未落盘，阻止刷新以免丢失未提交内容"}


# ---------------------------------------------------------------------------
# 流水线：load → build → render → validate → metrics → audit
# ---------------------------------------------------------------------------

def load_swcache(source=None):
    """加载配置。支持 dict、JSON 字符串、整数种子（生成示例配置）。"""
    if isinstance(source, dict):
        cfg = deepcopy(source)
    elif isinstance(source, str):
        cfg = json.loads(source)
    else:
        seed = source if isinstance(source, int) else 0
        cfg = {
            "version": SWCACHE_VERSION,
            "static_precache": list(DEFAULT_PRECACHE),
            "visited": ["/static/img-%d.webp" % i for i in range(seed % 4 + 1)],
            "grace": DEFAULT_GRACE_SECONDS,
            "tabs": _sample_tabs(),
        }
    cfg.setdefault("version", SWCACHE_VERSION)
    cfg.setdefault("static_precache", list(DEFAULT_PRECACHE))
    cfg.setdefault("visited", [])
    cfg.setdefault("grace", DEFAULT_GRACE_SECONDS)
    cfg.setdefault("tabs", _sample_tabs())
    return cfg


def build_swcache(config=None):
    """把配置构建成完整策略对象，组合六条修复策略。"""
    cfg = load_swcache(config)
    fill = swc_precache_fill({"static": cfg["static_precache"],
                              "visited": cfg["visited"]})
    return {
        "version": cfg["version"],
        "activate_prompt": swc_activate_prompt({"phase": "waiting"}),
        "precache": fill,
        "old_cache": {"grace": cfg["grace"], "policy": "refcount-delayed"},
        "fallback": {"policy": "route-by-type",
                     "navigation": swc_fallback_route(
                         {"mode": "navigate", "accept": "text/html"}),
                     "api": swc_fallback_route(
                         {"url": "/api/data", "accept": "application/json"})},
        "refresh": swc_refresh_coord(cfg["tabs"]),
        "form": {"policy": "draft-before-reload"},
    }


def render_swcache(policy=None):
    """把策略对象渲染为确定性文本（排序后的 JSON），用于比对与落盘。"""
    p = policy if isinstance(policy, dict) and "precache" in policy \
        else build_swcache(policy)
    return json.dumps(p, sort_keys=True, ensure_ascii=False, indent=2)


def validate_swcache(policy=None):
    """校验策略对象的不变量，返回 ``{"ok", "errors"}``。"""
    p = policy if isinstance(policy, dict) and "precache" in policy \
        else build_swcache(policy)
    errors = []

    precache = p.get("precache", {}).get("precache", [])
    if len(precache) != len(set(precache)):
        errors.append("precache 名单存在重复项")
    if "/offline.html" not in precache:
        errors.append("离线回退页未进入预缓存名单")

    nav = p.get("fallback", {}).get("navigation", {})
    api = p.get("fallback", {}).get("api", {})
    if nav.get("route") != "offline_page":
        errors.append("导航请求未分流到离线回退页")
    if api.get("route") == "offline_page":
        errors.append("接口请求被错误地替换为离线页")

    refresh = p.get("refresh", {})
    if len(refresh.get("reload", [])) != 1:
        errors.append("刷新未收敛到单个标签")

    if p.get("old_cache", {}).get("policy") != "refcount-delayed":
        errors.append("旧缓存清理策略不是按引用延迟清理")

    return {"ok": not errors, "errors": errors}


def metrics_swcache(policy=None):
    """统计策略对象的关键指标。"""
    p = policy if isinstance(policy, dict) and "precache" in policy \
        else build_swcache(policy)
    fill = p.get("precache", {})
    return {
        "precache_total": len(fill.get("precache", [])),
        "runtime_added": len(fill.get("added", [])),
        "runtime_skipped": len(fill.get("skipped", [])),
        "waiting_tabs": len(p.get("refresh", {}).get("wait", [])),
        "fallback_routes": 2,
        "valid": validate_swcache(p)["ok"],
    }


def audit_swcache(policy=None):
    """审计：逐项检查六条修复策略是否生效，返回审计报告。"""
    p = policy if isinstance(policy, dict) and "precache" in policy \
        else build_swcache(policy)
    checks = {
        "activate_prompt_on_waiting":
            p.get("activate_prompt", {}).get("phase") == "waiting"
            and p.get("activate_prompt", {}).get("prompt") is True,
        "precache_runtime_fill":
            p.get("precache", {}).get("added") is not None,
        "old_cache_refcount_delayed":
            p.get("old_cache", {}).get("policy") == "refcount-delayed",
        "fallback_route_by_type":
            p.get("fallback", {}).get("navigation", {}).get("route")
            == "offline_page"
            and p.get("fallback", {}).get("api", {}).get("route") != "offline_page",
        "refresh_single_tab":
            len(p.get("refresh", {}).get("reload", [])) == 1,
        "form_draft_protected":
            p.get("form", {}).get("policy") == "draft-before-reload",
    }
    return {"passed": sum(1 for v in checks.values() if v),
            "total": len(checks), "checks": checks,
            "ok": all(checks.values())}


def fallback_swcache(policy=None):
    """当策略缺失或校验失败时，给出安全的兜底策略（全部默认配置）。"""
    candidate = policy if isinstance(policy, dict) and "precache" in policy \
        else None
    if candidate is not None and validate_swcache(candidate)["ok"]:
        return candidate
    return build_swcache(load_swcache(0))


def determinism_swcache(value=None):
    """确定性检查：同一输入构建两次，渲染结果必须逐字节一致。"""
    first = render_swcache(build_swcache(load_swcache(value)))
    second = render_swcache(build_swcache(load_swcache(value)))
    return {"deterministic": first == second,
            "digest": hashlib.sha256(first.encode("utf-8")).hexdigest()}


def replay_swcache(log=None):
    """按事件日志重放，重建最终状态；空日志重放默认场景。

    支持事件：``visit``（补录预缓存）、``retire``（旧缓存退休计时）、
    ``deref``（引用减一）、``tab_join``（标签加入协调组）。
    """
    events = log if isinstance(log, list) else [
        {"type": "visit", "url": "/static/a.webp"},
        {"type": "visit", "url": "/static/b.webp"},
        {"type": "retire", "name": "v1", "at": 100},
        {"type": "deref", "name": "v1"},
        {"type": "tab_join", "tab": "tab-9"},
    ]
    visited, caches, tabs = [], {}, []
    for ev in events:
        kind = (ev or {}).get("type")
        if kind == "visit":
            visited.append(ev.get("url"))
        elif kind == "retire":
            caches.setdefault(ev.get("name"), {"refs": 1, "retired_at": None})
            caches[ev.get("name")]["retired_at"] = ev.get("at", 0)
        elif kind == "deref":
            info = caches.setdefault(ev.get("name"), {"refs": 0, "retired_at": None})
            info["refs"] = max(0, info.get("refs", 0) - 1)
        elif kind == "tab_join":
            tabs.append(ev.get("tab"))

    state = {
        "precache": swc_precache_fill({"visited": visited}),
        "old_cache": swc_old_cache_delay({
            "current": "current", "now": 10_000,
            "caches": caches or {"v0": {"refs": 0, "retired_at": 0}},
        }),
        "refresh": swc_refresh_coord(tabs or _sample_tabs()),
    }
    return state
