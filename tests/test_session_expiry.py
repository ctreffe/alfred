from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from alfred3.testutil import get_exp_session


@pytest.fixture
def session(tmp_path):
    exp = get_exp_session(tmp_path, "tests/res/script-hello_world.py", timeout=60)
    exp._start()
    return exp


@pytest.mark.parametrize("first", ["reload", "move", "forward"])
def test_expiry_aborts_once_before_render_or_move(session, first, monkeypatch):
    aborts = []
    saves = []
    session.abort_functions.append(lambda exp: aborts.append(exp.current_page.name))
    monkeypatch.setattr(session, "_save_data", lambda: saves.append(session.aborted))
    session._start_time -= 61

    if first == "move":
        session.movement_manager.move("forward")
    elif first == "forward":
        session.forward()

    assert "Session expired" in session.ui.render_html("first")
    assert session.aborted and not session.finished
    page = session.current_page
    session.movement_manager.move("forward")
    assert "Session expired" in session.ui.render_html("again")
    assert session.current_page is page
    assert aborts == ["p1"]
    assert saves == [True]


def test_overlapping_expiry_checks_run_abort_hooks_once(session):
    entered, release = Event(), Event()
    calls = []

    def on_abort(exp):
        calls.append(exp)
        entered.set()
        assert release.wait(5)
        exp.forward()

    session.abort_functions.append(on_abort)
    session._start_time -= 61
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(session.forward)
        assert entered.wait(5)
        second = pool.submit(session.ui.render_html, "reload")
        release.set()
        first.result(timeout=5)
        assert "Session expired" in second.result(timeout=5)
    assert calls == [session]


@pytest.mark.parametrize("completed", [True, False])
def test_timeout_preserves_terminal_state(session, completed):
    if completed:
        session.forward()
    else:
        session.abort(reason="withdrawal")

    page = session.current_page
    session._start_time -= 61
    session.ui.render_html("reload")
    session.movement_manager.move("forward")
    assert session.current_page is page
    assert session.finished is completed
    assert session.aborted is not completed
    if not completed:
        assert session._aborted_because == "withdrawal"
