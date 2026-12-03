"""F-580: the /ws/system gate frame says WHY its state is what it is.

The intermittent "Output state not confirmed" with the gate open could not be
explained from the logs (CI 47087440968). The collector's gate_state_reason()
names the rule that decided, the gate frame carries it as "state_reason", and
ws_system logs one line on every change of (state, reason).
"""

import logging
import time

import pytest

from app import gain_guard, ws_system
from app.collectors import filterchain_collector as fcm
from app.collectors.filterchain_collector import FilterChainCollector


def _fc(state=None, age=0.0, connected=True):
    fc = FilterChainCollector()
    fc._connected = connected
    if state is not None:
        fc._state = state
        fc._state_time = time.monotonic() - age
        fc._state_sent = fc._state_time
    return fc


# Built at test time (a "fresh" reading made at collection would be stale
# by the time a long suite reaches this test).
@pytest.mark.parametrize("make, expected", [
    (lambda: _fc(), ("unknown", "no_reading")),
    (lambda: _fc({"ok": True, "gate_open": True}, connected=False), ("unknown", "disconnected")),
    (lambda: _fc({"ok": True, "gate_open": True}, age=fcm.GATE_STATE_MAX_AGE_S + 0.5),
     ("unknown", "reading_older_than_max_age")),
    (lambda: _fc({"ok": True, "gate_open": True, "gate_state": "unknown"}),
     ("unknown", "gm_gate_state_unknown")),
    (lambda: _fc({"ok": True, "gate_open": True, "gate_state": "open"}), ("open", "gm_open")),
    (lambda: _fc({"ok": True, "gate_open": False, "gate_state": "closed"}), ("closed", "gm_closed")),
])
def test_reason_names_the_rule(make, expected):
    fc = make()
    assert fc.gate_state_reason() == expected
    assert fc.gate_state() == expected[0]


def test_reason_after_a_level_raise():
    fc = _fc({"ok": True, "gate_open": False})
    fc.mark_stale()
    assert fc.gate_state_reason() == ("unknown", "reading_before_a_level_raise")


def test_gate_frame_carries_the_reason_and_logs_changes(caplog):
    gain_guard._reset_for_tests()
    ws_system._last_gate_state = None
    caplog.set_level(logging.INFO, logger=ws_system.log.name)
    fc = _fc({"ok": True, "gate_open": True, "gate_state": "open"})
    section = ws_system._gate_section(fc)
    assert (section["state"], section["state_reason"]) == ("open", "gm_open")
    ws_system._gate_section(fc)                       # unchanged: no new line
    fc._connected = False
    assert ws_system._gate_section(fc)["state_reason"] == "disconnected"
    lines = [r.getMessage() for r in caplog.records
             if r.getMessage().startswith("Gate state for /ws/system")]
    assert lines == ["Gate state for /ws/system: open (gm_open)",
                     "Gate state for /ws/system: unknown (disconnected)"]


def test_a_collector_without_the_reason_still_works():
    class Old:
        def gate_state(self):
            return "closed"

        def get_gm_state(self):
            return None

    gain_guard._reset_for_tests()
    section = ws_system._gate_section(Old())
    assert (section["state"], section["state_reason"]) == ("closed", "unspecified")
