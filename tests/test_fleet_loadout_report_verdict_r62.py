"""Hermetic fail-closed contract for the router fleet-loadout report verdict.

No socket is opened and no live router, database, credential or service state
is read: the privileged summary helper is replaced with a dict fixture.
"""
from __future__ import annotations

import pytest

from assistx import api


@pytest.fixture(autouse=True)
def _router_config(monkeypatch):
    monkeypatch.setenv("AUTO_ROUTER_BASE_URL", "http://router.lan:8088")
    monkeypatch.setenv("AUTO_ROUTER_ADMIN_TOKEN", "synthetic-only-in-tests")


def _fetch(monkeypatch, report):
    summary = {
        "fleet_dispatcher_stats": {"success": 1},
        "fleet_loadout_report": report,
    }
    monkeypatch.setattr(
        api,
        "fetch_router_admin_ops_summary",
        lambda base_url, admin_token: summary,
    )
    return api._fetch_auto_router_fleet_report()


def test_explicit_failed_router_report_is_not_green(monkeypatch):
    result = _fetch(
        monkeypatch,
        {"ok": False, "error": "router_admin_read_unavailable"},
    )

    assert result["ok"] is False
    assert result["report"]["ok"] is False


@pytest.mark.parametrize("verdict", ["false", "0", 1, None, [], {}])
def test_non_boolean_router_verdict_is_not_green(monkeypatch, verdict):
    result = _fetch(monkeypatch, {"ok": verdict, "loadouts": []})

    assert result["ok"] is False


def test_affirmative_router_verdict_remains_green(monkeypatch):
    result = _fetch(monkeypatch, {"ok": True, "loadouts": []})

    assert result["ok"] is True
    assert result["report"]["ok"] is True


def test_report_without_verdict_keeps_legacy_behavior(monkeypatch):
    result = _fetch(
        monkeypatch,
        {"captured_at": "2026-11-27T18:00:00Z", "loadouts": []},
    )

    assert result["ok"] is True
    assert result["report"]["loadouts"] == []


def test_absent_report_stays_unavailable(monkeypatch):
    result = _fetch(monkeypatch, {})

    assert result["ok"] is False
    assert result["report"] == {}


@pytest.mark.parametrize("report", ["invalid", 1, [1], True])
def test_malformed_report_is_not_green(monkeypatch, report):
    result = _fetch(monkeypatch, report)
    assert result["ok"] is False
    assert result["report"] == {}


@pytest.mark.parametrize("summary", [None, "invalid", [1], True])
def test_malformed_summary_is_not_green(monkeypatch, summary):
    monkeypatch.setattr(api, "fetch_router_admin_ops_summary", lambda *a: summary)
    result = api._fetch_auto_router_fleet_report()
    assert result["ok"] is False
    assert result["report"] == {}
