"""停止の判定が他の部品と共有する定数の突き合わせ。値の写しが元から離れたら落ちる。"""

from agentic_fx.core import scheduler
from agentic_fx.datafeed import outage, outage_transition


def test_the_interruption_threshold_is_two_scheduler_ticks():
    assert outage._INTERRUPTION_SEC == 2 * scheduler.TICK_INTERVAL_SEC


def test_the_agreed_grace_values():
    assert outage_transition.EXPOSURE_STALL_SEC == 600
    assert outage_transition.RESTRICTED_MAX_SEC == 1800


def test_the_contact_notice_key_is_one_word_shared_with_the_sweep():
    from agentic_fx.ops import datafeed_notices
    assert outage_transition.CONTACT_NOTICE_KEY == datafeed_notices.CONTACT_NOTICE_KEY == "contact"
