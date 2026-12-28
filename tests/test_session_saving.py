import json

import pytest
from cryptography.fernet import Fernet

import alfred3 as al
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
