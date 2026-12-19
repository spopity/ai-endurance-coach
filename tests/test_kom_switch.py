"""The KOM agent's on/off switch: the bot's side (core/kom_switch.py) and the root script that
applies it (scripts/kom_switch.py), which may only toggle the two KOM units."""
import importlib.util
import json
import os

import pytest

from core import kom_switch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("kom_switch_root", os.path.join(ROOT, "scripts", "kom_switch.py"))
root = importlib.util.module_from_spec(spec)
spec.loader.exec_module(root)


@pytest.fixture
def switch(tmp_path, monkeypatch):
    path = str(tmp_path / "kom_switch.json")
    monkeypatch.setattr(kom_switch, "SWITCH", path)
    return path


def test_set_and_read(switch):
    assert kom_switch.wanted() is None
    kom_switch.set_switch(True)
    assert kom_switch.wanted() is True and root.read_switch(switch) is True
    kom_switch.set_switch(False)
    assert kom_switch.wanted() is False and root.read_switch(switch) is False
    assert not os.path.exists(switch + ".tmp")


def test_root_side_only_takes_true_or_false(switch, tmp_path):
    for bad in ('{"on": "yes; rm -rf /"}', '{"on": 1}', "[]", "not json"):
        with open(switch, "w") as f:
            f.write(bad)
        assert root.read_switch(switch) is None, bad
    link = str(tmp_path / "link.json")
    with open(switch, "w") as f:
        json.dump({"on": True}, f)
    os.symlink(switch, link)
    assert root.read_switch(link) is None, "a symlink is refused"


def test_root_side_commands():
    assert root.commands(True) == [["systemctl", "enable", "--now", "kom-api.service", "kom-sync.timer"]]
    assert root.commands(False) == [["systemctl", "disable", "--now", "kom-api.service", "kom-sync.timer"]]
    assert root.UNITS == kom_switch.UNITS


def test_wait_for():
    states = iter([{"a": True, "b": True}, {"a": False, "b": True}, {"a": False, "b": False}])
    assert kom_switch.wait_for(False, timeout=5, poll=0, probe=lambda: next(states))
    assert not kom_switch.wait_for(True, timeout=0, poll=0, probe=lambda: {"a": False, "b": True})


def test_status_text(switch, monkeypatch):
    monkeypatch.setattr(kom_switch, "running", lambda: {u: False for u in kom_switch.UNITS})
    assert kom_switch.status_text().startswith("⏹ The KOM agent is STOPPED")
    assert kom_switch.current() == "stop"
    monkeypatch.setattr(kom_switch, "running", lambda: {u: True for u in kom_switch.UNITS})
    kom_switch.set_mode("start")
    assert kom_switch.status_text().startswith("🟢 The KOM agent is ON") and kom_switch.current() == "start"
    kom_switch.set_mode("pause")
    assert kom_switch.status_text().startswith("⏸ The KOM agent is PAUSED") and kom_switch.current() == "pause"


def test_modes(switch):
    """pause keeps the units running ("on" true: the root side starts them); only stop turns them off.
    on/off stay as start/stop."""
    assert kom_switch.mode() is None
    for word, mode, on in (("start", "start", True), ("pause", "pause", True), ("stop", "stop", False),
                           ("on", "start", True), ("off", "stop", False)):
        kom_switch.set_mode(word)
        assert kom_switch.mode() == mode and kom_switch.wanted() is on and root.read_switch(switch) is on, word
    with open(switch, "w") as f:   # a file from before the modes
        json.dump({"on": True}, f)
    assert kom_switch.mode() == "start"
    with open(switch, "w") as f:
        json.dump({"on": False}, f)
    assert kom_switch.mode() == "stop"
    try:
        kom_switch.set_mode("restart")
        raise AssertionError("unknown mode accepted")
    except ValueError:
        pass
