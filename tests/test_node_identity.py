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
