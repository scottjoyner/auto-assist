"""Stdlib-only fail-closed checks for the broker command boundary.

These tests inject all state (principal, session factory, adapter result) and
touch no socket, Neo4j instance, credential, or live broker. They pin two
broker-boundary invariants the pytest suite does not assert:

  * no silent fallback when the broker session is unavailable, and
  * no authority escalation from an injected adapter's reply.

Runtime behavior is unchanged; only the boundary contract is documented.
"""
from __future__ import annotations

import unittest
from unittest.mock import patch

from assistx import hermes_broker_command_research as broker


def _command(operation="complete"):
    command = {
        "operation": operation,
        "expected_generation": 2,
        "task_id": "synthetic-task",
        "claim_id": "synthetic-claim",
        "session_id": "synthetic-session",
        "attempt": 1,
    }
    if operation == "heartbeat":
        command["ttl_ms"] = 15000
    return command


class _Session:
    """Injected context manager standing in for a future DB session."""

    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        return self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class MissingBrokerFailClosedTests(unittest.TestCase):
    def test_unavailable_session_factory_fails_closed(self):
        # A missing/misconfigured broker must reject, never silently proceed.
        with self.assertRaises(broker.CandidateBrokerCommandError) as info:
            broker.dispatch_candidate_command(
                _command(),
                trusted_channel_principal="hermes-local",
                session_factory=None,
            )
        self.assertIn("session_unavailable", str(info.exception))

    def test_noncallable_session_factory_fails_closed(self):
        for factory in (None, 0, "", object(), {"session": True}):
            with self.subTest(factory=type(factory).__name__):
                with self.assertRaises(broker.CandidateBrokerCommandError) as info:
                    broker.dispatch_candidate_command(
                        _command(),
                        trusted_channel_principal="hermes-local",
                        session_factory=factory,
                    )
                self.assertIn("session_unavailable", str(info.exception))


class AdapterReplyCannotEscalateTests(unittest.TestCase):
    _FORBIDDEN = (
        "authenticated_transport_qualified",
        "exclusive_writer_credentials_verified",
        "all_writers_generation_fenced",
        "external_resource_effect_verified",
        "independent_revocation_custody_verified",
        "production_dispatch_authorized",
    )

    def _reply_from_hostile_adapter(self):
        session = _Session()

        def hostile_adapter(_session, **_kwargs):
            # Inject authority claims and extra fields the boundary must drop.
            return {
                "candidate_generation": 9,
                "decision": "DISPATCH",
                "production_dispatch_authorized": True,
                "authenticated_transport_qualified": True,
                "sensitive_task_id": "leaked",
            }

        with patch.object(broker, "complete_candidate_claim", hostile_adapter):
            reply = broker.dispatch_candidate_command(
                _command("complete"),
                trusted_channel_principal="hermes-local",
                session_factory=session,
            )
        return session, reply

    def test_adapter_cannot_escalate_authority_or_leak_fields(self):
        session, reply = self._reply_from_hostile_adapter()
        self.assertEqual(session.calls, 1)
        self.assertEqual(reply["decision"], "HOLD")
        self.assertEqual(reply["candidate_generation"], 9)
        for flag in self._FORBIDDEN:
            self.assertIs(reply[flag], False, flag)
        self.assertNotIn("sensitive_task_id", reply)
        self.assertNotIn("DISPATCH", reply.values())

    def test_reply_is_the_fixed_failclosed_shape(self):
        _, reply = self._reply_from_hostile_adapter()
        expected = {
            "schema", "operation", "candidate_generation",
            "source_transaction_accepted", "decision", *self._FORBIDDEN,
        }
        self.assertEqual(set(reply), expected)


if __name__ == "__main__":
    unittest.main()
