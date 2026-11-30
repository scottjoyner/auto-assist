"""Offline contract tests for the deployment canary's stage-string normalizer.

``_parse_stages`` is a pure helper (string -> validated set) that decides which
safety stages the canary runs. It currently has no direct coverage: the existing
canary tests exercise ``validate_environment`` / ``readiness_failures`` but never
the CLI/env stage parser. These tests use in-memory strings only — no env file,
network, container or database.
"""

import argparse

import pytest

from assistx.deployment_canary import _parse_stages

KNOWN_STAGES = {"observe", "cache", "migration", "improvement", "recovery"}


def test_parse_stages_splits_trims_and_lowercases():
    assert _parse_stages("  CACHE , observe ") == {"cache", "observe"}


def test_parse_stages_skips_empty_items_and_deduplicates_case_variants():
    assert _parse_stages("observe,,cache,CACHE,") == {"observe", "cache"}


def test_parse_stages_defaults_to_observe_when_no_stages_given():
    assert _parse_stages("") == {"observe"}
    assert _parse_stages(" , , ") == {"observe"}


def test_parse_stages_accepts_every_known_stage():
    assert _parse_stages(",".join(sorted(KNOWN_STAGES))) == KNOWN_STAGES


def test_parse_stages_rejects_unknown_stage_with_argument_type_error():
    with pytest.raises(argparse.ArgumentTypeError, match="unsupported stages: bogus"):
        _parse_stages("bogus")


def test_parse_stages_lists_only_unknown_stages_in_sorted_order():
    with pytest.raises(argparse.ArgumentTypeError) as exc:
        _parse_stages("cache, Zeta, alpha, observe")
    assert str(exc.value) == "unsupported stages: alpha, zeta"
