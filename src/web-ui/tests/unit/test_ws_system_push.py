"""WS-A (UX): /ws/system pushes on change; the timestamp alone is no change."""

from app import ws_system


def test_change_key_ignores_timestamp():
    a = {"timestamp": 1.0, "pipewire": {"quantum": 256}}
    b = {"timestamp": 2.0, "pipewire": {"quantum": 256}}
    assert ws_system._change_key(a) == ws_system._change_key(b)


def test_change_key_sees_graph_change():
    a = {"timestamp": 1.0, "pipewire": {"quantum": 256}}
    b = {"timestamp": 1.0, "pipewire": {"quantum": 1024}}
    assert ws_system._change_key(a) != ws_system._change_key(b)


def test_cadence_constants():
    # Graph values within 1 s, at least one message per second (stale after 3 s).
    assert ws_system._CHANGE_CHECK_S <= 0.5
    assert ws_system._HEARTBEAT_S <= 1.0
