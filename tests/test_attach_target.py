import pytest

from cockpit import attach

COMMAND = "sleep 300"

@pytest.mark.parametrize("running, target, window", [("bash", "current", "@2"), ("sleep", "older", "@1")])
def test_an_old_window_changes_target_only_while_it_is_reusable(tmp_path, monkeypatch, running, target, window):
    calls = []
    monkeypatch.setattr(attach, "last_attached", lambda: "current")

    def call(*args):
        calls.append(args)
        if args[0] == "list-windows":
            return f"older\t@1\taaaa111\t{running}"
        if args[0] == "new-window":
            return "@2"
        return ""

    monkeypatch.setattr(attach, "_tmux", call)
    assert attach.open_window("aaaa111", "Work", tmp_path, COMMAND) == (target, window)
    if running == "bash":
        created = next(call for call in calls if call[0] == "new-window")
        assert created[created.index("-t") + 1] == "current:"
        assert ("set-option", "-w", "-u", "-t", "@1", attach.WINDOW_OPTION) in calls
    else:
        assert len(calls) == 1
