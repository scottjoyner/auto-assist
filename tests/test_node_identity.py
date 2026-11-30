from assistx.node_identity import verify_node_token


def test_node_identity_is_bound_to_agent_id():
    tokens = {"node-a": "secret-a", "node-b": "secret-b"}

    assert verify_node_token(tokens, "node-a", "secret-a") is None
    assert verify_node_token(tokens, "node-a", "secret-b") == "node_identity_invalid"
    assert verify_node_token(tokens, "unknown", "secret-a") == "node_identity_not_registered"
    assert verify_node_token(tokens, "node-a", None) == "node_identity_invalid"


def test_node_identity_fails_closed_without_agent_id():
    tokens = {"node-a": "secret-a"}
    # A missing agent id resolves to an unregistered identity; it must not fall
    # back to any registered token or accept a caller that omits the id.
    assert verify_node_token(tokens, None, "secret-a") == "node_identity_not_registered"
    assert verify_node_token(tokens, "", "secret-a") == "node_identity_not_registered"
    assert verify_node_token(tokens, None, None) == "node_identity_not_registered"


def test_node_identity_empty_registry_token_is_not_registered():
    # An empty credential in the registry is not a usable identity.
    tokens = {"node-a": ""}
    assert verify_node_token(tokens, "node-a", "") == "node_identity_not_registered"
    assert verify_node_token(tokens, "node-a", "anything") == "node_identity_not_registered"


def test_node_identity_empty_supplied_token_is_invalid():
    tokens = {"node-a": "secret-a"}
    assert verify_node_token(tokens, "node-a", "") == "node_identity_invalid"


def test_node_identity_empty_registry_fails_closed():
    assert verify_node_token({}, "node-a", "secret-a") == "node_identity_not_registered"


def test_fleet_node_identity_never_falls_back_to_a_cached_identity(monkeypatch):
    """The token registry is re-read on every verification, so an identity
    that was valid on an earlier call (a "cached" identity) must not be
    silently accepted after the registry rotates or revokes it."""
    from fastapi import HTTPException

    from assistx import api

    env_key = "ASSISTX_FLEET_NODE_TOKENS"

    # First call: node-a holds a valid registered identity.
    monkeypatch.setenv(env_key, '{"node-a": "secret-a"}')
    api._verify_fleet_node_identity("node-a", "secret-a")

    # Rotate the credential. The previously valid (stale) token must fail
    # closed instead of being honoured from a cached copy.
    monkeypatch.setenv(env_key, '{"node-a": "secret-b"}')
    try:
        api._verify_fleet_node_identity("node-a", "secret-a")
    except HTTPException as exc:
        assert exc.status_code == 403
        assert exc.detail == "invalid fleet node identity"
    else:
        raise AssertionError("stale node identity was silently accepted")

    # Revoke the node entirely. No cached identity may keep it alive.
    monkeypatch.delenv(env_key, raising=False)
    try:
        api._verify_fleet_node_identity("node-a", "secret-b")
    except HTTPException as exc:
        assert exc.status_code == 403
        assert exc.detail == "node has no registered fleet identity"
    else:
        raise AssertionError("revoked node identity was silently accepted")
