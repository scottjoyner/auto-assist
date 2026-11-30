"""Direct, hermetic unit tests for the machine-scope policy validator.

No HTTP app, token registry, Neo4j, env toggle, or filesystem access is used:
every fixture is an in-memory dict. This pins the pure predicate in
``assistx.scoped_machine_poll._node_policy`` independently of the router-level
tests, which only exercise it indirectly through a FastAPI request.
"""
from __future__ import annotations

import copy

import pytest

from assistx import scoped_machine_poll as scoped


VALID = {
    'enabled': True,
    'audience': 'targeted-llm-observer',
    'allowed_capabilities': ['llm'],
    'projection_generation': 17,
    'artifact_fingerprint': 'a' * 64,
}


def _registry(**overrides):
    entry = dict(VALID)
    entry.update(overrides)
    return {'xwing': entry}


def test_valid_policy_is_returned_by_identity_without_mutation():
    registry = _registry(unrelated_extra_field='preserved')
    before = copy.deepcopy(registry)
    result = scoped._node_policy(registry, 'xwing')
    assert result is registry['xwing']  # the entry itself, not a copy
    assert result['unrelated_extra_field'] == 'preserved'
    assert registry == before  # neither registry nor entry was modified


@pytest.mark.parametrize('node_id', ['missing', '', 'XWING', 'xwing!', None])
def test_unknown_or_malformed_node_is_denied(node_id):
    assert scoped._node_policy({'xwing': dict(VALID)}, node_id) is None


@pytest.mark.parametrize('entry', [None, 'policy', 17, ['llm'], (), object()])
def test_non_dict_entry_is_denied(entry):
    assert scoped._node_policy({'xwing': entry}, 'xwing') is None


@pytest.mark.parametrize('missing', [
    'enabled', 'audience', 'allowed_capabilities',
    'projection_generation', 'artifact_fingerprint',
])
def test_missing_required_field_is_denied(missing):
    entry = dict(VALID)
    entry.pop(missing)
    assert scoped._node_policy({'xwing': entry}, 'xwing') is None


@pytest.mark.parametrize('enabled', [False, 1, 0, 'yes', 'true', None, []])
def test_enabled_must_be_literal_true(enabled):
    assert scoped._node_policy(_registry(enabled=enabled), 'xwing') is None


@pytest.mark.parametrize('audience', [
    None, '', 'targeted-llm-observer ', 'TARGETED-LLM-OBSERVER',
    'targeted-llm', 17,
])
def test_audience_must_match_exactly(audience):
    assert scoped._node_policy(_registry(audience=audience), 'xwing') is None


@pytest.mark.parametrize('caps', [
    None, [], ['chat'], 'llm', ['llm', 'chat'], ['LLM'], ['llm', 'llm'], {},
])
def test_capabilities_must_be_exactly_llm(caps):
    assert scoped._node_policy(_registry(allowed_capabilities=caps), 'xwing') is None


@pytest.mark.parametrize('generation', [
    True, False, '17', 17.0, None, 0, -1, [17],
])
def test_generation_must_be_positive_plain_int(generation):
    assert scoped._node_policy(_registry(projection_generation=generation),
                               'xwing') is None


def test_generation_one_is_accepted():
    assert scoped._node_policy(_registry(projection_generation=1), 'xwing') is not None


@pytest.mark.parametrize('fingerprint', [
    None, 123, b'a' * 64, '', 'a' * 63, 'a' * 65,
    'A' * 64, 'g' * 64, 'a' * 63 + 'A', 'a' * 32 + '-' + 'a' * 31,
])
def test_fingerprint_must_be_lowercase_64_hex(fingerprint):
    assert scoped._node_policy(_registry(artifact_fingerprint=fingerprint),
                               'xwing') is None


def test_lowercase_hex_fingerprint_is_accepted():
    fingerprint = '0123456789abcdef' * 4  # exactly 64 lowercase hex chars
    assert scoped._node_policy(_registry(artifact_fingerprint=fingerprint),
                               'xwing') is not None
