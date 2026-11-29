"""Hermetic coverage for feed status normalization and health aggregation.

``_parse_registry_env`` and ``feed_health_summary`` in ``assistx.feed_registry``
normalize connector health/enabled flags and aggregate them into the doctor /
dashboard health surface. The parser is a pure string helper and the aggregate
only depends on ``get_feed_connectors`` plus a clock, so both are exercised here
with in-memory fixtures — no network, database, or LLM is involved.
"""
from __future__ import annotations

import types

from assistx import feed_registry
from assistx.feed_registry import (
    FeedConnector,
    _parse_registry_env,
    feed_health_summary,
    get_feed_connectors,
)


def test_parse_registry_env_normalizes_enabled_aliases_and_health_statuses() -> None:
    raw = (
        "a|Alpha|market|YES|HEALTHY|local://a;"
        "b|Beta|macro|On|DOWN|local://b;"
        "c|Gamma||1|Up|local://c;"
        "d|Delta|events|off|Degraded|local://d"
    )

    parsed = _parse_registry_env(raw)

    assert [feed.id for feed in parsed] == ["a", "b", "c", "d"]
    assert [feed.enabled for feed in parsed] == [True, True, True, False]
    assert [feed.health_status for feed in parsed] == [
        "healthy", "down", "degraded", "degraded",
    ]
    # Blank category falls back to the canonical default.
    assert parsed[2].category == "general"
    assert [feed.endpoint for feed in parsed] == [
        "local://a", "local://b", "local://c", "local://d",
    ]


def test_parse_registry_env_skips_blank_and_short_rows_and_fills_blank_ids() -> None:
    # The blank and malformed entries still occupy an enumerate slot, so the
    # fallback identifier for the valid row is ``feed-1`` rather than ``feed-0``.
    raw = "   ; only|three|fields ; || |true|healthy|  local://x  "

    parsed = _parse_registry_env(raw)

    assert len(parsed) == 1
    assert parsed[0].id == "feed-1"
    assert parsed[0].name == "feed-1"
    assert parsed[0].category == "general"
    assert parsed[0].enabled is True
    assert parsed[0].health_status == "healthy"
    assert parsed[0].endpoint == "local://x"


def test_parse_registry_env_accepts_all_enabled_aliases_and_rejects_unknown() -> None:
    raw = ";".join(
        f"f{idx}|Name|cat|{flag}|healthy|local://f{idx}"
        for idx, flag in enumerate(["1", "TRUE", "yes", "ON", "0", "false", "maybe", ""])
    )

    parsed = _parse_registry_env(raw)

    assert [feed.enabled for feed in parsed] == [
        True, True, True, True, False, False, False, False,
    ]


def test_feed_health_summary_aggregates_statuses_and_counts(monkeypatch) -> None:
    connectors = [
        FeedConnector("a", "Alpha", "market", True, "healthy", "local://a"),
        FeedConnector("b", "Beta", "macro", False, "degraded", "local://b"),
        FeedConnector("c", "Gamma", "events", True, "down", "local://c"),
        FeedConnector("d", "Delta", "voice", True, "healthy", "local://d"),
    ]
    monkeypatch.setattr(feed_registry, "get_feed_connectors", lambda: connectors)
    monkeypatch.setattr(
        feed_registry,
        "time",
        types.SimpleNamespace(time=lambda: 1_700_000_000.25),
    )

    summary = feed_health_summary()

    assert summary["total"] == 4
    assert summary["enabled"] == 3
    assert summary["by_status"] == {"healthy": 2, "degraded": 1, "down": 1}
    assert [row["id"] for row in summary["connectors"]] == ["a", "b", "c", "d"]
    assert {row["updated_at_ts"] for row in summary["connectors"]} == {1_700_000_000_250}
    assert summary["connectors"][0] == {
        "id": "a",
        "name": "Alpha",
        "category": "market",
        "enabled": True,
        "health_status": "healthy",
        "endpoint": "local://a",
        "updated_at_ts": 1_700_000_000_250,
    }


def test_feed_health_summary_handles_empty_registry(monkeypatch) -> None:
    monkeypatch.setattr(feed_registry, "get_feed_connectors", lambda: [])
    monkeypatch.setattr(
        feed_registry,
        "time",
        types.SimpleNamespace(time=lambda: 0.0),
    )

    assert feed_health_summary() == {
        "total": 0,
        "enabled": 0,
        "by_status": {"healthy": 0, "degraded": 0, "down": 0},
        "connectors": [],
    }


def test_get_feed_connectors_prefers_parsed_env_and_falls_back(monkeypatch) -> None:
    monkeypatch.setenv(
        "ASSISTX_FEED_CONNECTORS",
        "x|Custom|cat|true|healthy|local://x;y|Other|cat|no|BROKEN|local://y",
    )

    feeds = get_feed_connectors()

    assert [(feed.id, feed.enabled, feed.health_status) for feed in feeds] == [
        ("x", True, "healthy"),
        ("y", False, "degraded"),
    ]

    # An env value with no parseable rows must fall back to canonical defaults.
    monkeypatch.setenv("ASSISTX_FEED_CONNECTORS", "not-a-connector")
    fallback = get_feed_connectors()
    assert fallback
    assert fallback[0].id == "market-prices"
    assert {feed.health_status for feed in fallback} <= {"healthy", "degraded", "down"}
