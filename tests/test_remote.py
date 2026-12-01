"""remote.py against fake boto3 clients: waking/stopping the DB and running executions."""

import json

import pytest

from afs import remote


class FakeRDS:
    """Reports a scripted sequence of statuses (the last one repeats)."""

    def __init__(self, *statuses):
        self.statuses = list(statuses)
        self.calls = []

    def describe_db_instances(self, DBInstanceIdentifier):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"DBInstances": [{"DBInstanceStatus": status}]}

    def start_db_instance(self, DBInstanceIdentifier):
        self.calls.append(("start", DBInstanceIdentifier))

    def stop_db_instance(self, DBInstanceIdentifier):
        self.calls.append(("stop", DBInstanceIdentifier))


def quiet(**kwargs):
    return {"log": lambda _: None, "sleep": lambda _: None, **kwargs}


def test_available_db_is_left_alone():
    rds = FakeRDS("available")
    with remote.db_awake(rds, "afs-dev", **quiet()):
        pass
    assert rds.calls == []


def test_stopped_db_is_started_then_stopped_again():
    rds = FakeRDS("stopped", "starting", "starting", "available")
    with remote.db_awake(rds, "afs-dev", **quiet()):
        assert rds.calls == [("start", "afs-dev")]
    assert rds.calls == [("start", "afs-dev"), ("stop", "afs-dev")]


def test_db_is_stopped_even_if_the_body_fails():
    rds = FakeRDS("stopped", "available")
    with pytest.raises(ValueError):
        with remote.db_awake(rds, "afs-dev", **quiet()):
            raise ValueError("migration failed")
    assert rds.calls[-1] == ("stop", "afs-dev")


def test_stopping_db_is_waited_out_then_started():
    """StartDBInstance fails while an instance is still 'stopping', so wait for 'stopped'."""
    rds = FakeRDS("stopping", "stopping", "stopped", "starting", "available")
    assert remote.ensure_available(rds, "afs-dev", **quiet()) is True
    assert rds.calls == [("start", "afs-dev")]


def test_wake_times_out():
    rds = FakeRDS("starting")
    with pytest.raises(TimeoutError):
        remote.ensure_available(rds, "afs-dev", **quiet(timeout=60))


class FakeSFN:
    def __init__(self, *statuses, **final):
        self.statuses = list(statuses)
        self.final = final
        self.started = None

    def start_execution(self, stateMachineArn, input):
        self.started = (stateMachineArn, json.loads(input))
        return {"executionArn": "arn:exec"}

    def describe_execution(self, executionArn):
        status = self.statuses.pop(0)
        return {"status": status, **(self.final if not self.statuses else {})}


def test_run_execution_waits_for_success():
    sfn = FakeSFN("RUNNING", "RUNNING", "SUCCEEDED", output='{"ok":true}')
    result = remote.run_execution(sfn, "arn:sm", **quiet())
    assert sfn.started == ("arn:sm", {})
    assert result["output"] == '{"ok":true}'


def test_run_execution_raises_on_failure():
    sfn = FakeSFN("RUNNING", "FAILED", error="LoadError", cause="too many rejects")
    with pytest.raises(RuntimeError, match="FAILED: LoadError too many rejects"):
        remote.run_execution(sfn, "arn:sm", **quiet())


def test_run_execution_no_wait():
    sfn = FakeSFN()
    assert remote.run_execution(sfn, "arn:sm", wait=False, **quiet())["status"] == "RUNNING"
