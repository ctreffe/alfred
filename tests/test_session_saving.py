import csv
import json
import threading
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet

import alfred3 as al
from alfred3 import localserver
from alfred3.config import ExperimentConfig, ExperimentSecrets
from alfred3.exceptions import SavingAgentRunException
from alfred3.saving_agent import SavingAgent, wait_for_saving_thread


class FailingAgent(SavingAgent):
    def _save(self, data):
        raise OSError("synthetic write failure")


@pytest.fixture
def session(tmp_path):
    config = ExperimentConfig(expdir=tmp_path)
    config.read_dict(
        {
            "local_saving_agent": {"use": True},
            "local_saving_agent_unlinked": {
                "use": True,
                "level": 99,
                "path": str(tmp_path / "unlinked"),
            },
            "failure_local_saving_agent": {"use": False},
            "data": {"export_exp_data": True, "export_unlinked_data": True},
        }
    )
    secrets = ExperimentSecrets(expdir=tmp_path)
    secrets.read_dict(
        {
            "encryption": {"key": Fernet.generate_key().decode()},
            "mongo_saving_agent": {"use": False},
            "mongo_saving_agent_unlinked": {"use": False},
        }
    )
    experiment = al.Experiment()
    page = al.UnlinkedDataPage(name="survey")
    page += al.TextEntry(name="answer")
    experiment += page
    session = experiment.create_session(
        session_id="synthetic", config=config, secrets=secrets
    )
    session.start()
    session.current_page._set_data({"answer": "sample"})
    return session


def add_failure(session):
    broken = FailingAgent(experiment=session, name="broken", activation_level=99)
    session.data_saver.main.append(broken)
    return broken


def test_main_failure_does_not_prevent_unlinked_save(session):
    add_failure(session)
    with pytest.raises(SavingAgentRunException):
        session._save_data(sync=True)
    wait_for_saving_thread()

    path = session.data_saver.unlinked.agents["local_unlinked"].file
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["exp_data"]["answer"]["value"] == "sample"


@pytest.mark.parametrize(
    ("mode", "agent_encrypt", "encrypted"),
    [("agent", True, True), ("always", False, True), ("never", True, False)],
)
def test_page_attempts_later_writers(session, mode, agent_encrypt, encrypted):
    controller = session.data_saver.unlinked
    local = controller.agents["local_unlinked"]
    controller.remove_agent(local.name)
    controller.append(FailingAgent(experiment=session, name="first"))
    local.encrypt = agent_encrypt
    controller.append(local)
    session.current_page.encrypt = mode

    with pytest.raises(SavingAgentRunException):
        session.current_page.save_data(level=99, sync=True)
    wait_for_saving_thread()

    data = json.loads(local.file.read_text(encoding="utf-8"))
    value = data["exp_data"]["answer"]["value"]
    if encrypted:
        assert value != "sample"
        value = session.decrypt(value)
    assert value == "sample"


def test_preparation_failure_does_not_skip_other_agents(session, monkeypatch):
    controller = session.data_saver.unlinked
    local = controller.agents["local_unlinked"]
    controller.remove_agent(local.name)
    first = FailingAgent(experiment=session, name="first")
    controller.append(first)
    controller.append(local)
    manager = session.data_manager
    prepare = manager.unlinked_data_with

    def fail_first(agent):
        if agent is first:
            raise ValueError("synthetic preparation failure")
        return prepare(agent)

    monkeypatch.setattr(manager, "unlinked_data_with", fail_first)
    with pytest.raises(SavingAgentRunException) as error:
        session.current_page.save_data(level=99, sync=True)
    wait_for_saving_thread()

    assert isinstance(error.value.__cause__.exceptions[0], ValueError)
    assert local.file.exists()


@pytest.mark.parametrize("failure", ["none", "main", "unlinked", "both"])
def test_finish_writes_each_copy_once(session, tmp_path, failure, monkeypatch):
    main_agent = session.data_saver.main.agents["data"]
    local = session.data_saver.unlinked.agents["local_unlinked"]
    writes = Mock()
    writes.unlinked.side_effect = local._save
    writes.main.side_effect = main_agent._save
    monkeypatch.setattr(local, "_save", writes.unlinked)
    monkeypatch.setattr(main_agent, "_save", writes.main)
    if failure in ("main", "both"):
        broken = add_failure(session)
        monkeypatch.setattr(broken, "_save", Mock(side_effect=OSError("main")))
    if failure in ("unlinked", "both"):
        # Put the failing agent before the healthy local writer.
        controller = session.data_saver.unlinked
        controller.remove_agent(local.name)
        broken_ul = FailingAgent(
            experiment=session, name="broken_ul", activation_level=99
        )
        monkeypatch.setattr(broken_ul, "_save", Mock(side_effect=OSError("unlinked")))
        controller.append(broken_ul)
        controller.append(local)

    session.forward()
    wait_for_saving_thread()

    assert [call[0] for call in writes.mock_calls] == ["unlinked", "main"]
    if failure in ("main", "both"):
        broken._save.assert_called_once()
    if failure in ("unlinked", "both"):
        broken_ul._save.assert_called_once()
    assert session.finished and session.current_page is session.final_page
    main = json.loads(main_agent.file.read_text(encoding="utf-8"))
    assert main["exp_finished"] is True
    answers = json.loads(local.file.read_text(encoding="utf-8"))["exp_data"]
    assert answers["answer"]["value"] == "sample"
    with (tmp_path / "data/exp_data.csv").open(encoding="utf-8") as f:
        assert next(csv.DictReader(f, delimiter=";"))["exp_finished"] == "True"
    with (tmp_path / "data/unlinked.csv").open(encoding="utf-8") as f:
        assert next(csv.DictReader(f, delimiter=";"))["answer"] == "sample"


def test_skipped_main_save_does_not_count_as_success(session):
    session.data_saver.main.agents["data"].activation_level = 100
    with pytest.raises(SavingAgentRunException):
        session.forward()
    wait_for_saving_thread()

    assert not session.finished
    assert session.current_page is not session.final_page
    assert session.data_saver.unlinked.agents["local_unlinked"].file.exists()


def test_missing_unlinked_writer_prevents_completion(session):
    session.data_saver.unlinked.remove_agent("local_unlinked")
    with pytest.raises(SavingAgentRunException):
        session.forward()
    wait_for_saving_thread()

    assert not session.finished
    main = session.data_saver.main.agents["data"].file
    assert json.loads(main.read_text(encoding="utf-8"))["exp_finished"] is False


def test_sole_unlinked_writer_fails_before_completion(session, monkeypatch):
    writer = session.data_saver.unlinked.agents["local_unlinked"]
    monkeypatch.setattr(writer, "_save", Mock(side_effect=OSError("unlinked")))
    main = session.data_saver.main.agents["data"]
    record = Mock(wraps=main._save)
    monkeypatch.setattr(main, "_save", record)
    with pytest.raises(SavingAgentRunException):
        session.forward()
    wait_for_saving_thread()

    assert not session.finished
    record.assert_called_once()
    assert record.call_args.args[0]["exp_finished"] is False
    assert not writer.file.exists()


def test_successful_fallback_allows_completion(session):
    class Backup(SavingAgent):
        def _save(self, data):
            self.saved = data.copy()

    session.data_saver.main.remove_agent("data")
    backup = Backup(experiment=session, name="backup")
    add_failure(session).append_fallback(backup)
    session.forward()
    wait_for_saving_thread()

    assert session.finished and session.current_page is session.final_page
    assert backup.saved["exp_finished"] is True


@pytest.mark.parametrize("lose_unlinked", [False, True])
def test_no_main_copy_prevents_completion(session, lose_unlinked):
    session.data_saver.main.remove_agent("data")
    add_failure(session)
    if lose_unlinked:
        session.data_saver.unlinked.remove_agent("local_unlinked")
    with pytest.raises(SavingAgentRunException) as error:
        session.forward()
    wait_for_saving_thread()

    assert not session.finished
    assert session.current_page is not session.final_page
    assert len(error.value.__cause__.exceptions) == (2 if lose_unlinked else 1)
    if not lose_unlinked:
        path = session.data_saver.unlinked.agents["local_unlinked"].file
        assert json.loads(path.read_text())["exp_data"]["answer"]["value"] == "sample"


def test_export_failure_does_not_hide_save_failure(session, monkeypatch):
    def fail_export():
        raise OSError("synthetic export failure")

    session.data_saver.unlinked.remove_agent("local_unlinked")
    monkeypatch.setattr(session, "_export_data", fail_export)
    with pytest.raises(SavingAgentRunException) as error:
        session.forward()
    wait_for_saving_thread()

    assert session.current_page is not session.final_page
    save, export = error.value.__cause__.exceptions
    assert isinstance(save, SavingAgentRunException)
    assert isinstance(export, OSError)


def test_local_server_does_not_show_success_on_save_failure(session, monkeypatch):
    session.data_saver.unlinked.remove_agent("local_unlinked")
    log = Mock()
    monkeypatch.setattr(localserver.script, "exp_session", session)
    monkeypatch.setattr(localserver.script, "log", log, raising=False)
    monkeypatch.setattr(localserver.app, "secret_key", "synthetic")
    client = localserver.app.test_client()
    with client.session_transaction() as state:
        state["page_tokens"] = ["token"]
    response = client.post(
        "/experiment",
        data={"move": "forward", "page_token": "token", "answer": "sample"},
        follow_redirects=True,
    )
    wait_for_saving_thread()

    assert response.status_code == 200
    assert session.current_page is not session.final_page
    assert not session.finished and session.aborted
    assert b"Something went wrong" in response.data
    log.exception.assert_called_once()


def test_idle_retry_keeps_submitted_snapshot(session, monkeypatch):
    controller = session.data_saver.main
    writer = controller.agents["data"]
    saved = threading.Event()
    calls = []

    def fail_once(data):
        calls.append(data["additional_data"]["values"][:])
        if len(calls) == 1:
            raise OSError
        saved.set()

    monkeypatch.setattr(writer, "_save", fail_once)
    session.adata["values"] = [1]
    controller.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    session.adata["values"].append(2)
    assert saved.wait(3)
    assert calls == [[1], [1]]


def test_newer_failure_keeps_first_deadline(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    controller = session.data_saver.unlinked
    writer = controller.agents["local_unlinked"]
    save = writer._save
    monkeypatch.setattr(writer, "_save", Mock(side_effect=OSError))
    session.current_page.save_data(99)
    wait_for_saving_thread()
    deadline = _recovery.pending[controller].deadline
    session.current_page._set_data({"answer": "updated"})
    session.current_page.save_data(99)
    wait_for_saving_thread()
    session.data_saver.main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    assert _recovery.pending[controller].deadline == deadline

    monkeypatch.setattr(writer, "_save", save)
    session.finish()
    assert controller not in _recovery.pending
    assert session.finished
    row = json.loads(writer.file.read_text(encoding="utf-8"))
    assert row["exp_data"]["answer"]["value"] == "updated"


def test_in_flight_retry_cannot_overwrite_newer_answer(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    writer = session.data_saver.unlinked.agents["local_unlinked"]
    entered, release = threading.Event(), threading.Event()
    calls = []

    def write(data):
        calls.append(data["exp_data"]["answer"]["value"])
        if len(calls) == 1:
            raise OSError
        if len(calls) == 2:
            entered.set()
            assert release.wait(3)

    monkeypatch.setattr(writer, "_save", write)
    session.current_page.save_data(99)
    assert entered.wait(3)
    try:
        session.current_page._set_data({"answer": "new"})
        session.current_page.save_data(99)
        assert session.data_saver.unlinked in _recovery.pending
    finally:
        release.set()
    wait_for_saving_thread()
    assert calls == ["sample", "sample", "new"]
    assert session.data_saver.unlinked not in _recovery.pending


@pytest.mark.parametrize("route", ["parallel", "fallback", "failure"])
def test_one_confirmed_copy_stops_recovery(session, monkeypatch, tmp_path, route):
    from alfred3.saving_agent import LocalSavingAgent, _recovery

    main = session.data_saver.main
    primary = main.agents["data"]
    broken = Mock(side_effect=OSError)
    monkeypatch.setattr(primary, "_save", broken)
    backup = LocalSavingAgent("copy.json", tmp_path, experiment=session, name="second")
    if route == "parallel":
        main.append(backup)
    elif route == "fallback":
        primary.append_fallback(backup)
    else:
        main.append_failure_agent(backup)

    main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    broken.assert_called_once()
    assert backup.file.exists()
    assert main not in _recovery.pending


def test_expiry_aborts_once_even_if_hook_fails(session, monkeypatch):
    from alfred3 import _save_recovery
    from alfred3.saving_agent import _recovery

    monkeypatch.setattr(_save_recovery, "_WINDOW", 0.2)
    monkeypatch.setattr(_save_recovery, "_OFFSETS", (0.01, 0.04, 0.08, 0.12))
    controller = session.data_saver.unlinked
    writer = controller.agents["local_unlinked"]
    broken = Mock(side_effect=OSError)
    monkeypatch.setattr(writer, "_save", broken)
    aborted = threading.Event()
    hook = Mock(side_effect=RuntimeError)
    session.abort_functions.extend([hook, lambda exp: aborted.set()])
    session.current_page.save_data(99)
    assert aborted.wait(3)
    session.forward()
    session.finish()
    wait_for_saving_thread()

    assert session.aborted and not session.finished
    assert session._aborted_because == "error"
    hook.assert_called_once()
    assert broken.call_count == 6  # Initial, four retries and the terminal save.
    assert controller not in _recovery.pending
    assert session.current_page.title == "Experiment aborted"


def test_custom_writer_is_not_replayed(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    main = session.data_saver.main
    main.remove_agent("data")
    writer = add_failure(session)
    broken = Mock(side_effect=OSError)
    monkeypatch.setattr(writer, "_save", broken)
    main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    assert _recovery.pending[main].replay is None
    session.abort(reason="synthetic")
    wait_for_saving_thread()
    assert main not in _recovery.pending
    assert broken.call_count == 2


def test_outdated_or_incomplete_write_cannot_clear_failure(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    main = session.data_saver.main
    writer = main.agents["data"]
    session.adata["answer"] = "original"
    data = session.data_manager.session_data
    write = Mock(side_effect=OSError)
    monkeypatch.setattr(writer, "_save", write)
    main.save_with_all_agents(data, 99)
    wait_for_saving_thread()
    write.side_effect = None
    main.save_with_agent(data, writer.name, 99, sync=True, data_time=1)
    with pytest.raises(SavingAgentRunException):
        main.save_with_all_agents({**data, "additional_data": {}}, 99, sync=True)
    write.assert_called_once()
    assert main in _recovery.pending

    session.adata["answer"] = "updated"
    main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    assert main not in _recovery.pending
    assert write.call_args.args[0]["additional_data"]["answer"] == "updated"


def test_failed_update_replaces_retry_payload(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    writer = session.data_saver.unlinked.agents["local_unlinked"]
    calls = []
    saved = threading.Event()

    def fail_twice(data):
        calls.append(data["exp_data"]["answer"]["value"])
        if len(calls) <= 2:
            raise OSError
        saved.set()

    monkeypatch.setattr(writer, "_save", fail_twice)
    session.current_page.save_data(99)
    wait_for_saving_thread()
    session.current_page._set_data({"answer": "updated"})
    session.current_page.save_data(99)
    assert saved.wait(3)
    # A synchronous task also acts as a barrier after the retry.
    session.data_saver.main.save_with_all_agents(
        session.data_manager.session_data, 99, sync=True
    )
    assert calls == ["sample", "updated", "updated"]
    assert session.data_saver.unlinked not in _recovery.pending


def test_incomplete_finish_cannot_claim_success(session, monkeypatch):
    main = session.data_saver.main
    writer = main.agents["data"]
    save = writer._save
    session.adata["required"] = "pending"
    monkeypatch.setattr(writer, "_save", Mock(side_effect=OSError))
    main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    monkeypatch.setattr(writer, "_save", save)
    del session.adata["required"]

    with pytest.raises(SavingAgentRunException):
        session.finish()
    assert not session.finished
    assert not json.loads(writer.file.read_text(encoding="utf-8"))["exp_finished"]
    session.abort(reason="synthetic")
    wait_for_saving_thread()


def test_skipped_and_disabled_writes_do_not_start_recovery(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    controller = session.data_saver.unlinked
    write = Mock(side_effect=OSError)
    monkeypatch.setattr(controller.agents["local_unlinked"], "_save", write)
    session.current_page.save_data(1)
    wait_for_saving_thread()
    session.config.set("data", "save_data", "false")
    session.current_page.save_data(99)
    wait_for_saving_thread()
    write.assert_not_called()
    assert controller not in _recovery.pending


def test_prioritized_save_supersedes_queued_write(session, monkeypatch):
    from alfred3 import saving_agent as sa

    main = session.data_saver.main
    writer = main.agents["data"]
    separate = session.data_saver.unlinked.agents["local_unlinked"]
    entered, release, queued = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def hold_worker(data):
        entered.set()
        assert release.wait(3)

    put = sa._queue.put

    def signal_submission(task):
        put(task)
        if task[0] == 1:
            queued.set()

    def record(data):
        calls.append(data["additional_data"]["answer"])

    def submit():
        main.save_with_all_agents(session.data_manager.session_data, 99, sync=True)

    monkeypatch.setattr(separate, "_save", hold_worker)
    monkeypatch.setattr(writer, "_save", record)
    monkeypatch.setattr(sa._queue, "put", signal_submission)
    session.current_page.save_data(99)
    assert entered.wait(3)
    try:
        session.adata["answer"] = "old"
        main.save_with_all_agents(session.data_manager.session_data, 99)
        session.adata["answer"] = "new"
        thread = threading.Thread(target=submit)
        thread.start()
        assert queued.wait(2)
    finally:
        release.set()
    thread.join(3)
    wait_for_saving_thread()
    assert not thread.is_alive()
    assert calls == ["new"]


def test_debug_skip_cannot_confirm_outstanding_save(session, monkeypatch):
    from alfred3.saving_agent import _recovery

    main = session.data_saver.main
    writer = main.agents["data"]
    save = writer._save
    monkeypatch.setattr(writer, "_save", Mock(side_effect=OSError))
    main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    session.config.set("general", "debug", "true")
    session.config.set("debug", "disable_saving", "true")
    main.save_with_all_agents(session.data_manager.session_data, 99)
    wait_for_saving_thread()
    assert main in _recovery.pending
    session.config.set("general", "debug", "false")
    monkeypatch.setattr(writer, "_save", save)
    session.finish()
    assert main not in _recovery.pending


@pytest.mark.parametrize("action", ["finish", "forward", "abort"])
def test_saving_failure_does_not_repeat_abort_hooks(session, monkeypatch, action):
    from alfred3 import _save_recovery

    monkeypatch.setattr(_save_recovery, "_WINDOW", 0.15)
    writer = session.data_saver.unlinked.agents["local_unlinked"]
    monkeypatch.setattr(writer, "_save", Mock(side_effect=OSError))
    entered = threading.Event()
    calls = []

    def on_abort(exp):
        calls.append(action)
        entered.set()
        if len(calls) == 1:
            if action == "abort":
                exp.abort(reason="nested")
            else:
                getattr(exp, action)()

    after = Mock()
    finish = Mock()
    session.abort_functions.extend([on_abort, after])
    session.finish_functions.append(finish)
    session.current_page.save_data(99)
    assert entered.wait(3)
    # Wait for the background transition to finish before checking its effects.
    with session._transition_lock:
        assert calls == [action]
        after.assert_called_once_with(session)
        finish.assert_not_called()
        assert session.aborted and not session.finished
        assert session._aborted_because == "error"
        assert session.current_page.title == "Experiment aborted"
    wait_for_saving_thread()


def test_failed_regular_abort_allows_another_attempt(session):
    hook = Mock(side_effect=[RuntimeError("synthetic"), None])
    session.abort_functions.append(hook)
    with pytest.raises(RuntimeError, match="synthetic"):
        session.abort(reason="first")
    assert not session.aborted
    session.abort(reason="second")
    wait_for_saving_thread()
    assert session.aborted and session._aborted_because == "second"
    assert hook.call_count == 2
