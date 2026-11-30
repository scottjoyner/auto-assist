"""Hermetic stdlib test for the source-receipt commit fail-closed invariant.

No Neo4j, sockets, pytest, services, credentials or live systems. A tiny
in-memory fake session injects the exact in-transaction readback state. It
proves a receipt is created only when the owner-authorized Task mutation is
verified in-transaction, never for a stale/rejected Task, and that the
receipt's source generation tracks the advanced ledger generation (lineage
continuity).
"""
from __future__ import annotations

import unittest

from assistx import hermes_source_receipt_research as sr
from assistx.hermes_source_generation_research import (
    OWNER, CONSTRAINT_NAME, GenerationProtocolError,
)

KEY = "4f36489f-3b2c-4410-a22f-acf5467528a1"  # canonical lowercase v4 UUID


class _Result:
    def __init__(self, row):
        self._row = row

    def single(self):
        return self._row


class _Tx:
    def __init__(self, session, task_row):
        self.session = session
        self.task_row = task_row

    def run(self, query, args):
        self.session.queries.append((query, args))
        if "name" in args:
            if args["name"] == CONSTRAINT_NAME:
                row = {"type": "UNIQUENESS",
                       "labelsOrTypes": ["HermesSourceGeneration"],
                       "properties": ["owner"]}
            else:
                row = {"type": "UNIQUENESS",
                       "labelsOrTypes": ["HermesSourceReceipt"],
                       "properties": ["key"]}
        elif "task_id" in args:
            row = self.task_row  # injected Task readback
        elif "key" in args:
            row = {"key": args["key"], "generation": args["generation"],
                   "digest": args["digest"]}
        elif "next" in args:
            row = {"generation": args["next"]}
        else:
            row = {"generation": self.session.current, "owner": OWNER}
        return _Result(row)


class _Session:
    def __init__(self, task_row, current=2):
        self.task_row = task_row
        self.current = current
        self.queries = []

    def run(self, query, args):
        return _Tx(self, self.task_row).run(query, args)

    def execute_write(self, fn):
        return fn(_Tx(self, self.task_row))


def _heartbeat_row(**overrides):
    row = {
        "task_id": "synthetic-task",
        "claim_id": "synthetic-claim",
        "session_id": "synthetic-session",
        "attempt": 1,
        "status": "CLAIMED",
        "heartbeat_by": OWNER,
        "db_now": 1000,
        "heartbeat_at_ts": 1000,
        "lease_expiry": 1000 + 15000,
    }
    row.update(overrides)
    return row


def _args(**overrides):
    params = dict(
        operation="heartbeat", receipt_key=KEY, expected_generation=2,
        task_id="synthetic-task", claim_id="synthetic-claim",
        session_id="synthetic-session", attempt=1, ttl_ms=15000,
    )
    params.update(overrides)
    return params


class CommitFailClosedTests(unittest.TestCase):
    @staticmethod
    def _creates(session):
        return [(q, a) for q, a in session.queries
                if "CREATE(r:HermesSourceReceipt" in q]

    @staticmethod
    def _generation_sets(session):
        return [q for q, _ in session.queries if "g.generation=$next" in q]

    def test_verified_task_creates_receipt_bound_to_next_generation(self):
        session = _Session(_heartbeat_row())
        out = sr.commit_source_receipt(session, **_args())
        self.assertTrue(out["source_receipt_committed"])
        self.assertFalse(out["source_receipt_reconciled"])
        self.assertEqual(out["candidate_generation"], 3)
        self.assertEqual(out["decision"], "HOLD")

        creates = self._creates(session)
        self.assertEqual(len(creates), 1)
        _, create_args = creates[0]
        self.assertEqual(create_args["owner"], OWNER)
        self.assertEqual(create_args["operation"], "heartbeat")
        self.assertEqual(create_args["generation"], 3)  # expected + 1
        self.assertRegex(create_args["digest"], r"^[0-9a-f]{64}$")
        self.assertEqual(len(self._generation_sets(session)), 1)

    def test_stale_task_row_fails_closed_without_receipt_or_generation(self):
        # Stale/injected readbacks: DB-clock drift, claim drift, owner drift,
        # or a non-eligible status must all deny the receipt and the increment.
        for override in (
            {"heartbeat_at_ts": 999},
            {"claim_id": "stale-claim"},
            {"heartbeat_by": "other-writer"},
            {"status": "READY"},
        ):
            with self.subTest(override=override):
                session = _Session(_heartbeat_row(**override))
                with self.assertRaises(GenerationProtocolError):
                    sr.commit_source_receipt(session, **_args())
                self.assertEqual(self._creates(session), [])
                self.assertEqual(self._generation_sets(session), [])

    def test_missing_task_readback_fails_closed(self):
        session = _Session(None)
        with self.assertRaises(GenerationProtocolError):
            sr.commit_source_receipt(session, **_args())
        self.assertEqual(self._creates(session), [])
        self.assertEqual(self._generation_sets(session), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
