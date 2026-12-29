"""
General tests that have not yet been refactored into specific test
modules.
"""

import pytest
from dotenv import load_dotenv

import alfred3 as al
from alfred3.config import ExperimentConfig, ExperimentSecrets
from alfred3.testutil import clear_db, get_exp_session

load_dotenv()


@pytest.fixture
def expfin(tmp_path):
    script = "tests/res/script-finish.py"
    secrets = "tests/res/secrets-default.conf"

    exp = get_exp_session(tmp_path, script_path=script, secrets_path=secrets)
    exp._start()

    yield exp

    clear_db()


def test_early_finish(expfin):
    expfin.forward()
    assert expfin.finished
    assert expfin.First.is_closed
    assert not expfin.Second.is_closed


def test_normal_finish(expfin):
    expfin.forward()
    expfin.forward()
    assert expfin.finished
    assert expfin.Second.is_closed


def test_finish_decorator_registers_original_function():
    exp = al.Experiment()

    def callback(session):
        session.adata["done"] = True

    assert exp.finish(callback) is callback
    assert exp.finish_functions == [callback]


def test_finish_callbacks_run_in_order_at_completion(tmp_path):
    exp = al.Experiment()
    exp += al.Page(name="First")
    calls = []

    @exp.finish
    def first(session):
        calls.append(("first", session))

    @exp.finish
    def second(session):
        calls.append(("second", session))

    config = ExperimentConfig(expdir=tmp_path)
    config.read_dict({"data": {"save_data": "false"}})
    session = exp.create_session(
        session_id="test", config=config, secrets=ExperimentSecrets(expdir=tmp_path)
    )
    session._start()
    assert calls == []

    session.forward()
    assert session.finished
    assert calls == [("first", session), ("second", session)]


def test_session_status_warns(expfin):
    with pytest.warns(FutureWarning):
        expfin.session_status = "test"

    with pytest.warns(FutureWarning):
        assert expfin.session_status == "test"
