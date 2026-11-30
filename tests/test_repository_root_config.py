"""Hermetic, fail-closed tests for the repository-root alias config parser.

These exercise ``configured_repository_roots`` directly: a pure helper that
turns operator-controlled JSON into an alias -> Path map. It performs no git,
network, or filesystem work, so the whole module runs without services.

The contract under test: an alias has identity only if it is explicitly and
validly configured. Everything else (missing, malformed, empty, or a ``~``
home-relative path) must yield no authority rather than raising or guessing.
"""

from __future__ import annotations

from pathlib import Path

from assistx.repository_source_verifier import (
    REPOSITORY_ROOTS_ENV,
    configured_repository_roots,
)


def _env(value: str | None) -> dict[str, str]:
    if value is None:
        return {}
    return {REPOSITORY_ROOTS_ENV: value}


def test_missing_config_yields_no_roots():
    assert configured_repository_roots(_env(None)) == {}


def test_blank_config_yields_no_roots():
    assert configured_repository_roots(_env("   \n\t")) == {}


def test_malformed_json_fails_closed():
    assert configured_repository_roots(_env("{not valid json")) == {}


def test_non_object_json_fails_closed():
    for raw in ('["/srv/auto-assist"]', '"alias"', "42", "null", "true"):
        assert configured_repository_roots(_env(raw)) == {}, raw


def test_home_relative_alias_is_ignored():
    """No $HOME guess: a tilde path must never become an alias root."""
    roots = configured_repository_roots(_env('{"auto-assist": "~/auto-assist"}'))
    assert roots == {}


def test_blank_alias_or_path_is_ignored():
    raw = '{"": "/srv/auto-assist", "auto-assist": "", "spaced": "   "}'
    assert configured_repository_roots(_env(raw)) == {}


def test_plain_string_alias_paths_are_resolved():
    roots = configured_repository_roots(
        _env('{"auto-assist": "/srv/repos/auto-assist"}')
    )
    assert roots == {"auto-assist": Path("/srv/repos/auto-assist")}
    assert roots["auto-assist"].is_absolute()


def test_object_alias_paths_use_path_or_root_key():
    raw = (
        '{"a": {"path": "/srv/a"}, "b": {"root": "/srv/b"}, '
        '"c": {"path": null, "root": "/srv/c"}}'
    )
    roots = configured_repository_roots(_env(raw))
    assert roots == {
        "a": Path("/srv/a"),
        "b": Path("/srv/b"),
        "c": Path("/srv/c"),
    }


def test_object_alias_without_a_path_is_ignored():
    roots = configured_repository_roots(_env('{"a": {"note": "no path here"}}'))
    assert roots == {}


def test_explicit_mapping_does_not_consult_process_environment():
    """A supplied mapping is authoritative; ambient env vars are ignored."""
    import os

    os.environ[REPOSITORY_ROOTS_ENV] = '{"ambient": "/srv/ambient"}'
    try:
        assert configured_repository_roots({}) == {}
    finally:
        os.environ.pop(REPOSITORY_ROOTS_ENV, None)
