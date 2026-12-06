import pytest
import mobile.powersave as mod

CASES = [
    ("pws_animation_switch", (1,)),
    ("pws_transition_setting", (1,)),
    ("pws_degrade_hint", (1,)),
    ("pws_frame_restore", (1,)),
    ("pws_background_pause", (1,)),
    ("pws_state_listen", (1,)),
    ("load_powersave", (1,)),
    ("build_powersave", (1,)),
    ("render_powersave", (1,)),
    ("validate_powersave", (1,)),
    ("metrics_powersave", (1,)),
    ("audit_powersave", (1,)),
    ("fallback_powersave", (1,)),
    ("determinism_powersave", (1,)),
    ("replay_powersave", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
