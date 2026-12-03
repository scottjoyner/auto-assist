"""Exercise the extracted enqueue routes via isolated FastAPI transport."""

import ast
from pathlib import Path
from unittest.mock import MagicMock, Mock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient


def fixture_app(status):
    source = (Path(__file__).resolve().parents[1] / "src/assistx/api.py").read_text()
    routes = [
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.FunctionDef)
        and n.name in {"enqueue_task", "api_enqueue_task"}
    ]
    assert len(routes) == 2
    app = FastAPI()
    neo = MagicMock()
    session = neo._session.return_value.__enter__.return_value
    session.run.return_value.single.return_value = (
        None if status == "ABSENT" else {"status": status}
    )
    queue = Mock()
    queue.enqueue.return_value.get_id.return_value = "synthetic-job"
    get_q = Mock(return_value=queue)
    job = Mock()
    auth = Mock()

    def synthetic_auth():
        auth()
        return "synthetic-operator"

    env = {
        "app": app,
        "Depends": Depends,
        "auth": synthetic_auth,
        "HTTPException": HTTPException,
        "_neo": lambda: neo,
        "get_q": get_q,
        "execute_task_job": job,
        "EXECUTIONS": Mock(),
    }
    # Compile only the trusted route definitions; no production imports or startup.
    exec(  # noqa: S102
        compile(ast.Module(body=routes, type_ignores=[]), "<enqueue-routes>", "exec"),
        env,
    )
    return app, neo, get_q, queue, job, auth


@pytest.mark.parametrize(
    "path", ["/tasks/synthetic-task/enqueue", "/api/tasks/synthetic-task/enqueue"]
)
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
        "DONE",
        "SUCCESS",
        "FAILURE",
        None,
    ],
)
def test_nonready_transport(path, status):
    app, neo, get_q, queue, _, auth = fixture_app(status)
    with TestClient(app) as client:
        response = client.post(path)
    assert response.status_code == 409
    assert response.json() == {"detail": "Task is not READY"}
    auth.assert_called_once()
    neo.close.assert_called_once()
    get_q.assert_not_called()
    queue.enqueue.assert_not_called()


@pytest.mark.parametrize(
    "path", ["/tasks/synthetic-task/enqueue", "/api/tasks/synthetic-task/enqueue"]
)
def test_missing_transport(path):
    app, neo, get_q, queue, _, auth = fixture_app("ABSENT")
    with TestClient(app) as client:
        response = client.post(path)
    assert response.status_code == 404
    auth.assert_called_once()
    neo.close.assert_called_once()
    get_q.assert_not_called()
    queue.enqueue.assert_not_called()


@pytest.mark.parametrize(
    "path", ["/tasks/synthetic-task/enqueue", "/api/tasks/synthetic-task/enqueue"]
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_ready_transport(path, dry_run):
    app, neo, get_q, queue, job, auth = fixture_app("READY")
    with TestClient(app) as client:
        response = client.post(path, params={"dry_run": str(dry_run).lower()})
    assert response.status_code == 200
    assert response.json() == {
        "enqueued": True,
        "job_id": "synthetic-job",
        "task_id": "synthetic-task",
    }
    auth.assert_called_once()
    neo.close.assert_called_once()
    get_q.assert_called_once()
    queue.enqueue.assert_called_once_with(job, "synthetic-task", dry_run)
