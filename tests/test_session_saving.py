import csv
import json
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
