"""Isolated HTTP containment regression for the unfenced legacy route."""

import ast
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient


@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize(
    "task_id", ["synthetic-ready", "synthetic-claimed", "synthetic-unknown"]
)
def test_direct_execution_is_held_without_graph_or_effects(task_id, dry_run):
    source = (Path(__file__).resolve().parents[1] / "src/assistx/api.py").read_text()
    node = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.FunctionDef) and n.name == "execute_task"
    )
    app = FastAPI()
    neo, run, queue, authenticated = Mock(), Mock(), Mock(), Mock()

    def auth():
        authenticated()
        return "synthetic-operator"

    env = {
        "app": app,
        "Depends": Depends,
        "auth": auth,
        "HTTPException": HTTPException,
        "_neo": neo,
        "run_task": run,
        "get_q": queue,
    }
    # Compile trusted repository route only; do not import or start the full app.
    exec(  # noqa: S102
        compile(ast.Module(body=[node], type_ignores=[]), "<direct-execution>", "exec"),
        env,
    )
    with TestClient(app) as client:
        response = client.post(f"/tasks/{task_id}/execute", params={"dry_run": dry_run})
    assert response.status_code == 503
    assert (
        response.json()["detail"]
        == "Direct task execution is held pending canonical ownership fencing"
    )
    authenticated.assert_called_once()
    neo.assert_not_called()
    run.assert_not_called()
    queue.assert_not_called()
