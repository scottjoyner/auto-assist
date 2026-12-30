"""Direct offline contract for the pure authority-scope safety predicate.

`_authority_is_safe` is the fail-closed check used by the evidence boundary for
production-promotion / routing-authority training bundles. It is a pure dict
predicate; these cases pin its exact identity-based contract with in-memory
fixtures only (no Neo4j, files, env or network).
"""
from __future__ import annotations

import pytest

from assistx.inference_policy_experiment import (
    AUTHORITY_FIELDS,
    DEFAULT_AUTHORITY,
)
from assistx.inference_policy_training_dataset import _authority_is_safe


def test_default_authority_is_safe():
    assert _authority_is_safe(dict(DEFAULT_AUTHORITY)) is True


def test_empty_and_extra_keys_are_safe():
    assert _authority_is_safe({}) is True
    assert _authority_is_safe({**DEFAULT_AUTHORITY, "unrelated": "x"}) is True


@pytest.mark.parametrize("field", AUTHORITY_FIELDS)
def test_any_truthy_authority_field_is_unsafe(field):
    assert _authority_is_safe({**DEFAULT_AUTHORITY, field: True}) is False


@pytest.mark.parametrize("value", [0, None, "", [], "false"])
def test_only_literal_false_admits(value):
    # Identity check (`is False`), not truthiness: only literal False admits.
    assert _authority_is_safe({**DEFAULT_AUTHORITY, "mutation_allowed": value}) is False


@pytest.mark.parametrize("value", [None, "all-false", 0, [], True])
def test_non_mapping_input_is_unsafe(value):
    assert _authority_is_safe(value) is False
