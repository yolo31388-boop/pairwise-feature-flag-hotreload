import pytest
import full.featflag as mod

CASES = [
    ("flg_account_reset", (1,)),
    ("flg_fallback_version", (1,)),
    ("flg_subscribe_apply", (1,)),
    ("flg_stable_hash", (1,)),
    ("flg_unknown_key", (1,)),
    ("flg_cache_first", (1,)),
    ("load_featflag", (1,)),
    ("build_featflag", (1,)),
    ("render_featflag", (1,)),
    ("validate_featflag", (1,)),
    ("metrics_featflag", (1,)),
    ("audit_featflag", (1,)),
    ("fallback_featflag", (1,)),
    ("determinism_featflag", (1,)),
    ("replay_featflag", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
