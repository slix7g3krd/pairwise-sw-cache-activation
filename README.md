# pairwise-sw-cache-activation

## 领域

应用开发

## 主题

Service Worker 版本激活与回退

## 说明

更新按激活时机提示、旧缓存按引用延迟清理、回退按请求类型分流。

## 目录

- `web/__init__.py`
- `web/swcache.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_swcache.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
