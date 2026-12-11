import hashlib
import json
from pathlib import Path

import pytest

from assistx.magnitude_observations import (
    canonical,
    digest,
    import_observations,
    import_receipt,
    load_export,
    summarize_observations,
    validate_receipt,
)

pytest_plugins = ("test_mobile_harness_delivery_neo4j",)


def sample():
    row = dict(
        schema="strata.magnitude-client-receipt.v2",
        task_id="fixture-task",
        attempt_id="fixture-attempt",
        node_label="x1-370-cpu",
        model="local:fixture-q4",
        runtime_instance="fixture-runtime",
        provider_response_id_sha256=hashlib.sha256(b"provider").hexdigest(),
        request_sha256=hashlib.sha256(b"request").hexdigest(),
        stream_prefix_sha256=hashlib.sha256(b"stream-prefix").hexdigest(),
        finish_reason="stop",
        duration_seconds=1.25,
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
        provenance="client_observed_stream",
        content_exported=False,
        production_admission=False,
        hardware_execution_authenticated=False,
        engineering_acceptance_verified=False,
    )
    row["receipt_id"] = digest(
        [
            row["schema"],
            row["task_id"],
            row["attempt_id"],
            row["node_label"],
            row["provider_response_id_sha256"],
            row["runtime_instance"],
        ]
    )
    return row


def write_export(path, rows):
    raw = canonical(rows)
    path.write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


class Tx:
    def __init__(self, mode="ok"):
        self.mode = mode
        self.rows = {}

    def run(self, query, **kwargs):
        if query.startswith("SHOW CONSTRAINTS"):
            if self.mode == "missing":
                return []
            return [{"properties": ["observation_id"]}, {"properties": ["provider_receipt_key"]}]
        result = []
        for row in kwargs["rows"]:
            old = self.rows.get(row["provider_receipt_key"])
            if old is None:
                self.rows[row["provider_receipt_key"]] = {**row, "imported_at_ms": 1}
                old = self.rows[row["provider_receipt_key"]]
            result.append({"id": old["observation_id"], "props": old})
        if self.mode == "conflict":
            result[0]["props"]["total_tokens"] = 999
        return result


class Session:
    def __init__(self, mode="ok"):
        self.tx = Tx(mode)

    def execute_write(self, fn):
        return fn(self.tx)

    def run(self, query, **kwargs):
        if query.startswith("MATCH"):
            return [
                {
                    "host": "x1-370-cpu",
                    "model": "local:fixture-q4",
                    "responses": 1,
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                    "total_tokens": 15,
                }
            ]
        return []


def test_real_receipt_projection_and_export(tmp_path):
    p = tmp_path / "receipts.json"
    pin = write_export(p, [sample()])
    rows = load_export(p, pin)
    assert len(rows) == 1 and rows[0]["total_tokens"] == 15
    assert rows[0]["production_admission"] is False and rows[0]["hardware_execution_authenticated"] is False


def test_bad_source_pin_and_tampering_rejected(tmp_path):
    p = tmp_path / "receipts.json"
    pin = write_export(p, [sample()])
    with pytest.raises(ValueError, match="integrity"):
        load_export(p, "0" * 64)
    p.write_bytes(p.read_bytes() + b" ")
    with pytest.raises(ValueError, match="integrity"):
        load_export(p, pin)


def test_authority_and_token_arithmetic_rejected():
    r = sample()
    r["production_admission"] = True
    with pytest.raises(ValueError, match="authority"):
        validate_receipt(r)
    r = sample()
    r["total_tokens"] = 99
    with pytest.raises(ValueError, match="accounting"):
        validate_receipt(r)


def test_receipt_identity_and_exact_shape_rejected():
    r = sample()
    r["receipt_id"] = "f" * 64
    with pytest.raises(ValueError, match="identity"):
        validate_receipt(r)
    r = sample()
    r["extra"] = 1
    with pytest.raises(ValueError, match="fields"):
        validate_receipt(r)


def test_duplicate_receipts_and_attempts_rejected(tmp_path):
    r = sample()
    p = tmp_path / "receipts.json"
    pin = write_export(p, [r, r])
    with pytest.raises(ValueError, match="duplicate observation"):
        load_export(p, pin)
    second = sample()
    second["provider_response_id_sha256"] = hashlib.sha256(b"other").hexdigest()
    second["receipt_id"] = digest(
        [
            second["schema"],
            second["task_id"],
            second["attempt_id"],
            second["node_label"],
            second["provider_response_id_sha256"],
            second["runtime_instance"],
        ]
    )
    pin = write_export(p, [r, second])
    with pytest.raises(ValueError, match="conflicting task attempt"):
        load_export(p, pin)


def test_missing_constraints_fail_closed(tmp_path):
    p = tmp_path / "receipts.json"
    pin = write_export(p, [sample()])
    with pytest.raises(ValueError, match="constraints missing"):
        import_observations(Session("missing"), p, pin)


def test_import_replay_and_conflict_detection(tmp_path):
    p = tmp_path / "receipts.json"
    pin = write_export(p, [sample()])
    s = Session()
    expected = {"observations": 1, "total_tokens": 15, "production_admission": False}
    assert import_observations(s, p, pin) == expected
    assert import_observations(s, p, pin) == expected
    s = Session("conflict")
    with pytest.raises(ValueError, match="conflicting immutable"):
        import_observations(s, p, pin)


def test_summary_is_explicitly_historical():
    result = summarize_observations(Session())
    assert result["status"] == "recorded" and result["historical_only"] is True
    assert result["totals"] == {"responses": 1, "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    assert result["production_admission"] is False and result["engineering_acceptance_verified"] is False


def test_real_graph_import_replay_summary_and_conflict(real_graph, tmp_path):
    receipt = sample()
    source = tmp_path / "receipts.json"
    pin = write_export(source, [receipt])
    migration = (
        Path(__file__).resolve().parents[1] / "migrations/20261210_magnitude_execution_observation_unique.cypher"
    ).read_text()
    with real_graph._session() as session:
        with pytest.raises(ValueError, match="constraints missing"):
            import_observations(session, source, pin)
        for statement in migration.split(";"):
            if "CREATE CONSTRAINT" in statement:
                session.run(statement).consume()
        try:
            expected = {
                "observations": 1,
                "total_tokens": 15,
                "production_admission": False,
            }
            assert import_observations(session, source, pin) == expected
            assert import_observations(session, source, pin) == expected
            summary = summarize_observations(session)
            assert summary["historical_only"] is True
            assert summary["totals"] == {
                "responses": 1,
                "prompt_tokens": 10,
                "completion_tokens": 5,
                "total_tokens": 15,
            }
            conflicting = {**receipt, "duration_seconds": 2.5}
            conflict_pin = write_export(source, [conflicting])
            with pytest.raises(ValueError, match="conflicting immutable"):
                import_observations(session, source, conflict_pin)
            assert session.run(
                "MATCH (o:MagnitudeExecutionObservation) RETURN count(o) AS n, sum(o.total_tokens) AS tokens"
            ).single().data() == {"n": 1, "tokens": 15}
            assert (
                session.run("MATCH (n) WHERE n:Task OR n:AgentRun OR n:TraceEvent RETURN count(n) AS n").single()["n"]
                == 0
            )
        finally:
            session.run("DROP CONSTRAINT magnitude_observation_id_unique IF EXISTS").consume()
            session.run("DROP CONSTRAINT magnitude_provider_receipt_unique IF EXISTS").consume()


class SingleReceiptTx:
    def __init__(self, conflict=False, missing_constraints=False):
        self.conflict = conflict
        self.missing_constraints = missing_constraints
        self.props = None

    def run(self, query, **kwargs):
        if query.startswith("SHOW CONSTRAINTS"):
            if self.missing_constraints:
                return []
            return [
                {"properties": ["observation_id"]},
                {"properties": ["provider_receipt_key"]},
            ]
        row = kwargs["row"]
        if self.props is None:
            self.props = {**row, "imported_at_ms": 123}
        props = dict(self.props)
        if self.conflict:
            props["total_tokens"] = 999
        return [{"id": props["observation_id"], "props": props}]


class SingleReceiptSession:
    def __init__(self, **kwargs):
        self.tx = SingleReceiptTx(**kwargs)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def execute_write(self, callback):
        return callback(self.tx)


def test_single_receipt_import_ack_matches_outbox_contract():
    from realtask.magnitude_receipt import digest as outbox_digest

    receipt = sample()
    session = SingleReceiptSession()
    assert import_receipt(session, receipt) == {
        "receipt_id": receipt["receipt_id"],
        "payload_sha256": outbox_digest(receipt),
    }
    assert session.tx.props["production_admission"] is False
    assert "source_sha256" not in session.tx.props
    assert session.tx.props["imported_at_ms"] == 123
    # Exact replay returns the same durable acknowledgement.
    assert import_receipt(session, receipt)["payload_sha256"] == outbox_digest(receipt)


def test_single_receipt_conflict_and_missing_constraints_fail_closed():
    receipt = sample()
    with pytest.raises(ValueError, match="conflicting immutable"):
        import_receipt(SingleReceiptSession(conflict=True), receipt)
    with pytest.raises(ValueError, match="uniqueness constraints missing"):
        import_receipt(SingleReceiptSession(missing_constraints=True), receipt)
