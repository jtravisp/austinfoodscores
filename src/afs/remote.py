"""Operator helpers for the AWS environments, used by the CLI's remote-* commands.

The RDS instance is stopped except while the weekly ingest runs (see the
ingest state machine), so anything that needs the database from outside
that run wakes it first and, if it was the one to wake it, puts it back to sleep.

Clients are passed in (boto3 rds / stepfunctions clients) so tests can use fakes.
"""

import json
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

POLL_SECONDS = 15
WAKE_TIMEOUT_SECONDS = 20 * 60  # a stopped db.t4g.micro usually takes 5-10 minutes to start


def db_identifier(env: str) -> str:
    return f"afs-{env}"


def db_status(rds, identifier: str) -> str:
    return rds.describe_db_instances(DBInstanceIdentifier=identifier)["DBInstances"][0]["DBInstanceStatus"]


def ensure_available(
    rds, identifier: str, *, log: Callable[[str], None] = print,
    sleep: Callable[[float], None] = time.sleep, timeout: float = WAKE_TIMEOUT_SECONDS,
) -> bool:
    """Start the instance if it's stopped and wait until it's available.

    Returns True if this call started it (so the caller should stop it again).
    """
    started = False
    waited = 0.0
    while True:
        status = db_status(rds, identifier)
        if status == "available":
            return started
        if status == "stopped" and not started:
            log(f"{identifier} is stopped; starting it (usually 5-10 minutes)")
            rds.start_db_instance(DBInstanceIdentifier=identifier)
            started = True
        elif waited >= timeout:
            raise TimeoutError(f"{identifier} still '{status}' after {timeout:.0f}s")
        else:
            log(f"{identifier}: {status}")
        sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def stop(rds, identifier: str, *, log: Callable[[str], None] = print) -> None:
    rds.stop_db_instance(DBInstanceIdentifier=identifier)
    log(f"{identifier}: stopping")


@contextmanager
def db_awake(rds, identifier: str, *, log: Callable[[str], None] = print, **kwargs) -> Iterator[None]:
    """Run the body with the database available; stop it afterwards only if we started it."""
    started = ensure_available(rds, identifier, log=log, **kwargs)
    try:
        yield
    finally:
        if started:
            stop(rds, identifier, log=log)


def run_execution(
    sfn, state_machine_arn: str, payload: dict | None = None, *, wait: bool = True,
    log: Callable[[str], None] = print, sleep: Callable[[float], None] = time.sleep,
) -> dict:
    """Start a Step Functions execution and (by default) wait for it to finish.

    Returns describe_execution's result. Raises RuntimeError if it didn't succeed.
    """
    arn = sfn.start_execution(stateMachineArn=state_machine_arn, input=json.dumps(payload or {}))["executionArn"]
    log(f"started {arn}")
    if not wait:
        return {"executionArn": arn, "status": "RUNNING"}
    while True:
        execution = sfn.describe_execution(executionArn=arn)
        if execution["status"] != "RUNNING":
            break
        sleep(POLL_SECONDS)
    if execution["status"] != "SUCCEEDED":
        raise RuntimeError(
            f"execution {execution['status']}: {execution.get('error', '')} {execution.get('cause', '')}".strip()
        )
    return execution
