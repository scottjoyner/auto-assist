"""Hermetic offline tests for the ``run_acceptance`` dispatcher in
``src/scripts/approve_and_execute.py``.

This dispatcher is a distinct code path from ``assistx.acceptance``: it owns its
own ``ACCEPTANCE_FUNCS`` registry and emits result dicts with ``index``/``type``/
``passed``/``detail``. No existing test in this repo's refs covers it. The tests
below stub the registry with in-memory callables, so no Neo4j connection, HTTP
request, artifact directory or network mount is touched. The module is loaded by
exact file path with only stdlib (plus its already-installed ``requests`` and
``neo4j`` imports); no conftest, live state or credential is needed.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "scripts" / "approve_and_execute.py"
)


def _load_module():
    spec = importlib.util.spec_from_file_location("approve_and_execute_r52", _MODULE_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def mod():
    return _load_module()


def test_acceptance_funcs_registry_has_exactly_four_dispatch_keys(mod):
    assert set(mod.ACCEPTANCE_FUNCS) == {"file_exists", "contains", "regex", "http_ok"}
    assert mod.ACCEPTANCE_FUNCS["file_exists"].__name__ == "acc_file_exists"
    assert mod.ACCEPTANCE_FUNCS["contains"].__name__ == "acc_contains"
    assert mod.ACCEPTANCE_FUNCS["regex"].__name__ == "acc_regex"
    assert mod.ACCEPTANCE_FUNCS["http_ok"].__name__ == "acc_http_ok"


def test_run_acceptance_returns_empty_for_missing_none_or_empty(mod):
    assert mod.run_acceptance({}, "t1") == []
    assert mod.run_acceptance({"acceptance": None}, "t1") == []
    assert mod.run_acceptance({"acceptance": []}, "t1") == []


def test_run_acceptance_dispatches_known_type_with_args_and_task_id(mod):
    calls = []

    def stub(args, task_id):
        calls.append((args, task_id))
        return True, "stub detail"

    mod.ACCEPTANCE_FUNCS = {"file_exists": stub}
    task = {"acceptance": [{"type": "file_exists", "args": {"path": "p"}}]}
    assert mod.run_acceptance(task, "task-42") == [
        {"index": 0, "type": "file_exists", "passed": True, "detail": "stub detail"}
    ]
    assert calls == [({"path": "p"}, "task-42")]


def test_run_acceptance_trims_type_and_preserves_order_and_indices(mod):
    seen = []

    def make(name):
        def stub(args, task_id):
            seen.append(name)
            return False, name

        return stub

    mod.ACCEPTANCE_FUNCS = {
        "file_exists": make("f"),
        "contains": make("c"),
        "regex": make("r"),
        "http_ok": make("h"),
    }
    task = {
        "acceptance": [
            {"type": "  regex  ", "args": {}},
            {"type": "file_exists"},
            {"type": "http_ok", "args": {"url": "u"}},
        ]
    }
    res = mod.run_acceptance(task, "t")
    assert [(r["index"], r["type"], r["passed"], r["detail"]) for r in res] == [
        (0, "regex", False, "r"),
        (1, "file_exists", False, "f"),
        (2, "http_ok", False, "h"),
    ]
    assert seen == ["r", "f", "h"]


def test_run_acceptance_unknown_or_blank_type_fails_closed(mod):
    called = []

    def stub(args, task_id):
        called.append((args, task_id))
        return True, "should not happen"

    mod.ACCEPTANCE_FUNCS = {"file_exists": stub}
    task = {
        "acceptance": [
            {"type": "made_up", "args": {}},
            {"type": "   "},
            {},
            {"type": None},
        ]
    }
    res = mod.run_acceptance(task, "t")
    assert [r["index"] for r in res] == [0, 1, 2, 3]
    assert [r["type"] for r in res] == ["made_up", "", "", ""]
    assert [r["passed"] for r in res] == [False, False, False, False]
    assert all(r["detail"] == "unknown acceptance type" for r in res)
    assert called == []


def test_run_acceptance_coerces_truthy_result_to_bool(mod):
    mod.ACCEPTANCE_FUNCS = {"file_exists": lambda args, tid: (1, "x")}
    res = mod.run_acceptance({"acceptance": [{"type": "file_exists"}]}, "t")
    assert res[0]["passed"] is True

    mod.ACCEPTANCE_FUNCS = {"file_exists": lambda args, tid: (0, "x")}
    res = mod.run_acceptance({"acceptance": [{"type": "file_exists"}]}, "t")
    assert res[0]["passed"] is False
