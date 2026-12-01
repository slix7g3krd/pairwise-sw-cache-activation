import pytest
import web.swcache as mod

CASES = [
    ("swc_activate_prompt", (1,)),
    ("swc_precache_fill", (1,)),
    ("swc_old_cache_delay", (1,)),
    ("swc_fallback_route", (1,)),
    ("swc_refresh_coord", (1,)),
    ("swc_form_draft", (1,)),
    ("load_swcache", (1,)),
    ("build_swcache", (1,)),
    ("render_swcache", (1,)),
    ("validate_swcache", (1,)),
    ("metrics_swcache", (1,)),
    ("audit_swcache", (1,)),
    ("fallback_swcache", (1,)),
    ("determinism_swcache", (1,)),
    ("replay_swcache", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
