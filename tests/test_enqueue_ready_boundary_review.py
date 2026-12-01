"""Isolated route-body contract; no database, queue or API startup."""

import ast
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        self.status_code = status_code
        self.detail = detail


def invoke(status):
    source = (Path(__file__).resolve().parents[1] / "src/assistx/api.py").read_text()
    node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.FunctionDef) and n.name == "api_enqueue_task"
    )
    node.decorator_list = []
    neo = MagicMock()
    session = neo._session.return_value.__enter__.return_value
    session.run.return_value.single.return_value = (
        None if status == "ABSENT" else {"status": status}
    )
    queue = Mock()
    queue.enqueue.return_value.get_id.return_value = "synthetic-job"
    get_q = Mock(return_value=queue)
    env = {
        "_neo": lambda: neo,
        "get_q": get_q,
        "execute_task_job": lambda: None,
        "EXECUTIONS": Mock(),
        "HTTPException": HTTPException,
        "Depends": lambda x: None,
        "auth": None,
    }
    # Compile only the trusted repository route body with mocked dependencies.
    exec(  # noqa: S102
        compile(ast.Module(body=[node], type_ignores=[]), "<isolated-route>", "exec"),
        env,
    )
    try:
        env["api_enqueue_task"]("synthetic-task")
        code = 200
    except HTTPException as exc:
        code = exc.status_code
    finally:
        neo.close.assert_called_once()
    return code, get_q.call_count, queue.enqueue.call_count


@pytest.mark.parametrize(
    "status",
    [
        "PROPOSED",
        "CLAIMED",
        "PAUSING",
        "CANCELLED",
        "FAILED",
        "RUNNING",
        "COMPLETED",
        None,
    ],
)
def test_nonready(status):
    assert invoke(status) == (409, 0, 0)


def test_absent():
    assert invoke("ABSENT") == (404, 0, 0)


def test_ready():
    assert invoke("READY") == (200, 1, 1)
