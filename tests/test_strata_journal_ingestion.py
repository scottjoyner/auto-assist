import base64
import hashlib
import json
from pathlib import Path

import pytest
from test_mobile_harness_delivery_neo4j import real_graph

from assistx import strata_journal_ingestion as ingestion

ARCHIVE_KEY = b"test-only-strata-archive-key-32-bytes"
INITIAL_BINDING = "e" * 64


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def capsule(generation, plan_id, identity=INITIAL_BINDING, wide=False):
    if wide:
        header = (
            b"STRCAP04"
            + b"\x03"
            + generation.to_bytes(8, "little")
            + bytes.fromhex(identity)
            + (2048).to_bytes(2, "little")
        )
    else:
        header = (
            b"STRCAP03"
            + generation.to_bytes(8, "little")
            + bytes.fromhex(identity)
            + bytes([3])
        )
    payload = (
        header
        + b"fixture-prefi"
        + bytes.fromhex(plan_id)
        + b"p" * 32
        + b"i" * 32
        + b"o" * 32
    )
    return payload + hashlib.sha256(payload).digest()


def record(sequence, previous, generation, wide=False):
    plan_id = "a" * 64
    raw = capsule(generation, plan_id, wide=wide)
    receipt_id = sha(raw)
    chain = hashlib.sha256(
        ingestion.FRAME_DOMAIN
        + bytes.fromhex(previous)
        + len(raw).to_bytes(4, "little")
        + bytes.fromhex(receipt_id)
        + raw
    ).hexdigest()
    session_id = hashlib.sha256(
        ingestion.SESSION_DOMAIN + bytes.fromhex(plan_id) + bytes.fromhex(INITIAL_BINDING)
    ).hexdigest()
    return {
        "sequence": sequence,
        "receipt_id": receipt_id,
        "previous_hash": previous,
        "chain_hash": chain,
        "plan_id": plan_id,
        "session_id": session_id,
        "identity_provenance_sha256": INITIAL_BINDING,
        "generation": generation,
        "instruction_count": 2048 if wide else 3,
        "output_count": 1,
        "sources": [
            {
                "source_id": 1,
                "version": generation + 1,
                "query_identity_sha256": "b" * 64,
                "snapshot_id_sha256": "c" * 64,
                "evidence_receipt_sha256": "d" * 64,
            }
        ],
        "capsule_sha256": receipt_id,
        "capsule_base64": base64.b64encode(raw).decode(),
    }


def page(after, anchor, rows, head, complete):
    batch_head = rows[-1]["chain_hash"] if rows else anchor
    return {
        "schema": ingestion.PAGE_SCHEMA,
        "after_sequence": after,
        "first_sequence": after + 1,
        "next_sequence": after + len(rows),
        "complete": complete,
        "anchor_hash": anchor,
        "batch_head": batch_head,
        "journal_head": head,
        "read_only": True,
        "task_binding_required": True,
        "production_admission": False,
        "hardware_execution_authenticated": False,
        "records": rows,
    }


class Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, limit):
        return self.value[:limit]


def two_page_opener():
    first = record(1, "0" * 64, 0)
    second = record(2, first["chain_hash"], 1)
    head = second["chain_hash"]
    pages = [
        page(0, "0" * 64, [first], head, False),
        page(1, first["chain_hash"], [second], head, True),
    ]
    calls = []

    def opener(request, timeout):
        calls.append((request.full_url, request.get_header("Authorization"), timeout))
        return Response(json.dumps(pages[len(calls) - 1]).encode())

    return opener, pages, calls


def test_collects_stable_paginated_export_and_revalidates_archive(tmp_path):
    opener, pages, calls = two_page_opener()
    destination = tmp_path / "archive"
    manifest = ingestion.collect_export(
        "http://127.0.0.1:19181",
        "owner-secret",
        "x1-370-strata",
        destination,
        page_limit=1,
        archive_key=ARCHIVE_KEY,
        opener=opener,
    )
    rows, loaded = ingestion.load_export(destination, "x1-370-strata", ARCHIVE_KEY)
    assert manifest == loaded
    assert len(rows) == 2
    assert rows[0]["sequence"] == 1 and rows[1]["sequence"] == 2
    assert rows[1]["generation"] == 1
    assert rows[0]["session_id"] == rows[1]["session_id"]
    assert rows[0]["identity_provenance_sha256"] == INITIAL_BINDING
    assert manifest["schema"] == ingestion.ARCHIVE_SCHEMA_V2
    assert manifest["journal_head"] == pages[-1]["journal_head"]
    assert manifest["source_reported_replay_verified"] is True
    assert manifest["independent_replay_verified"] is False
    assert manifest["production_admission"] is False
    assert len(calls) == 2
    assert all(call[1] == "Bearer owner-secret" for call in calls)
    assert "after_sequence=1" in calls[1][0]


@pytest.mark.parametrize(
    "mutation",
    [
        "wrong_anchor",
        "wrong_frame",
        "production_true",
        "head_changes",
        "sequence_boolean",
        "wrong_generation",
        "wrong_session_id",
        "wrong_identity_provenance",
    ],
)
def test_collector_rejects_untrusted_pages_before_writing(tmp_path, mutation):
    opener, pages, _ = two_page_opener()
    if mutation == "wrong_anchor":
        pages[1]["anchor_hash"] = "f" * 64
    elif mutation == "wrong_frame":
        pages[0]["records"][0]["chain_hash"] = "e" * 64
        pages[0]["batch_head"] = "e" * 64
    elif mutation == "production_true":
        pages[0]["production_admission"] = True
    elif mutation == "head_changes":
        pages[1]["journal_head"] = "f" * 64
    elif mutation == "sequence_boolean":
        pages[0]["first_sequence"] = True
    elif mutation == "wrong_generation":
        pages[0]["records"][0]["generation"] = 9
    elif mutation == "wrong_session_id":
        pages[0]["records"][0]["session_id"] = "f" * 64
    elif mutation == "wrong_identity_provenance":
        pages[0]["records"][0]["identity_provenance_sha256"] = "f" * 64

    destination = tmp_path / "must-not-exist"
    with pytest.raises(ValueError):
        ingestion.collect_export(
            "http://127.0.0.1:19181",
            "secret",
            "fixture",
            destination,
            page_limit=1,
            archive_key=ARCHIVE_KEY,
            opener=opener,
        )
    assert not destination.exists()


def test_archive_tampering_and_duplicate_json_fields_are_rejected(tmp_path):
    opener, _, _ = two_page_opener()
    destination = tmp_path / "archive"
    ingestion.collect_export(
        "http://127.0.0.1:19181",
        "secret",
        "fixture",
        destination,
        page_limit=2,
        archive_key=ARCHIVE_KEY,
        opener=opener,
    )
    with (destination / "records.jsonl").open("ab") as stream:
        stream.write(b" ")
    with pytest.raises(ValueError, match="integrity"):
        ingestion.load_export(destination, archive_key=ARCHIVE_KEY)

    with pytest.raises(ValueError, match="duplicate JSON field"):
        ingestion._json(b'{"schema":"x","schema":"y"}')


class FakeGraph:
    def __init__(self, constraints=True):
        self.constraints = constraints
        self.nodes = {}

    def execute_write(self, function):
        return function(self)

    def run(self, query, **kwargs):
        if query.startswith("SHOW CONSTRAINTS"):
            if not self.constraints:
                return []
            return [
                {"labelsOrTypes": [ingestion.LABEL], "properties": ["journal_id", "sequence"]},
                {"labelsOrTypes": [ingestion.LABEL], "properties": ["journal_id", "receipt_id"]},
            ]
        if query.startswith("UNWIND"):
            result = []
            for row in kwargs["rows"]:
                key = (row["journal_id"], row["sequence"])
                if key not in self.nodes:
                    self.nodes[key] = {**row, "imported_at_ms": 123}
                result.append(
                    {
                        "sequence": row["sequence"],
                        "props": self.nodes[key],
                    }
                )
            return result
        raise AssertionError(query)


def make_archive(path, count=2):
    rows = []
    previous = "0" * 64
    for sequence in range(1, count + 1):
        row = record(sequence, previous, sequence - 1)
        rows.append(row)
        previous = row["chain_hash"]
    head = previous
    pages = []
    after = 0
    anchor = "0" * 64
    for start in range(0, count, 2):
        batch = rows[start : start + 2]
        after = start
        pages.append(page(after, anchor, batch, head, start + len(batch) == count))
        anchor = batch[-1]["chain_hash"]
    if count == 0:
        pages.append(page(0, "0" * 64, [], "0" * 64, True))
    calls = []

    def opener(request, timeout):
        result = pages[len(calls)]
        calls.append(request.full_url)
        return Response(json.dumps(result).encode())

    return ingestion.collect_export(
        "http://127.0.0.1:19181",
        "secret",
        "fixture",
        path,
        page_limit=2,
        archive_key=ARCHIVE_KEY,
        opener=opener,
    )


def test_graph_import_is_idempotent_and_non_admitting(tmp_path):
    archive = tmp_path / "archive"
    make_archive(archive)
    graph = FakeGraph()
    first = ingestion.import_export(graph, archive, archive_key=ARCHIVE_KEY)
    second = ingestion.import_export(graph, archive, archive_key=ARCHIVE_KEY)
    assert first == second
    assert first["receipts"] == 2
    assert first["production_admission"] is False
    assert first["hardware_execution_authenticated"] is False
    assert first["independent_replay_verified"] is False
    assert len(graph.nodes) == 2
    assert all(node["task_binding_required"] is True for node in graph.nodes.values())
    assert all(node["verification_scope"] == "magnitude-server-replay" for node in graph.nodes.values())
    assert all(node["production_admission"] is False for node in graph.nodes.values())
    assert all(node["session_id"] for node in graph.nodes.values())
    assert all(node["identity_provenance_sha256"] == INITIAL_BINDING for node in graph.nodes.values())


def test_graph_import_requires_constraints_and_rejects_immutable_conflicts(tmp_path):
    archive = tmp_path / "archive"
    make_archive(archive)
    with pytest.raises(ValueError, match="constraints missing"):
        ingestion.import_export(FakeGraph(constraints=False), archive, archive_key=ARCHIVE_KEY)

    graph = FakeGraph()
    ingestion.import_export(graph, archive, archive_key=ARCHIVE_KEY)
    graph.nodes[("fixture", 1)]["plan_id"] = "f" * 64
    with pytest.raises(ValueError, match="conflicting immutable"):
        ingestion.import_export(graph, archive, archive_key=ARCHIVE_KEY)


def test_summary_is_explicitly_historical_and_non_admitting():
    class Result(list):
        pass

    class Session:
        def run(self, query, **kwargs):
            assert "production_admission=false" in query
            assert set(kwargs["schemas"]) == {ingestion.NODE_SCHEMA_V1, ingestion.NODE_SCHEMA}
            return Result(
                [
                    {
                        "journal_id": "fixture",
                        "receipts": 2,
                        "first_sequence": 1,
                        "last_sequence": 2,
                        "plans": 1,
                    }
                ]
            )

    result = ingestion.summarize(Session(), "fixture")
    assert result["status"] == "recorded"
    assert result["receipts"] == 2
    assert result["historical_only"] is True
    assert result["production_admission"] is False
    assert result["independent_replay_verified"] is False


def test_invalid_collector_configuration_is_rejected(tmp_path):
    with pytest.raises(ValueError, match="bearer token"):
        ingestion.collect_export("http://127.0.0.1:19181", "", "fixture", tmp_path / "a")
    with pytest.raises(ValueError, match="service URL"):
        ingestion.collect_export("file:///etc/passwd", "secret", "fixture", tmp_path / "b", archive_key=ARCHIVE_KEY)
    with pytest.raises(ValueError, match="page limit"):
        ingestion.collect_export(
            "http://127.0.0.1:19181", "secret", "fixture", tmp_path / "c", page_limit=0, archive_key=ARCHIVE_KEY
        )
    with pytest.raises(ValueError, match="HTTPS"):
        ingestion.collect_export("http://example.com", "secret", "fixture", tmp_path / "d", archive_key=ARCHIVE_KEY)
    with pytest.raises(ValueError, match="HMAC key"):
        ingestion.collect_export("http://127.0.0.1:19181", "secret", "fixture", tmp_path / "e")


def test_archive_hmac_prevents_offline_manifest_forgery(tmp_path):
    archive = tmp_path / "archive"
    make_archive(archive)
    manifest_path = archive / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["source_reported_replay_verified"] = False
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="HMAC"):
        ingestion.load_export(archive, archive_key=ARCHIVE_KEY)


def test_real_graph_import_is_idempotent_and_never_creates_runtime_authority(real_graph, tmp_path):  # noqa: F811
    archive = tmp_path / "archive"
    make_archive(archive)
    migration = (
        Path(__file__).resolve().parents[1] / "migrations/20261210_strata_execution_receipt_unique.cypher"
    ).read_text()
    with real_graph._session() as session:
        for statement in migration.split(";"):
            if "CREATE CONSTRAINT" in statement:
                session.run(statement).consume()
        try:
            first = ingestion.import_export(session, archive, "fixture", ARCHIVE_KEY)
            second = ingestion.import_export(session, archive, "fixture", ARCHIVE_KEY)
            assert first == second
            assert first["receipts"] == 2
            assert first["production_admission"] is False
            assert first["hardware_execution_authenticated"] is False
            assert first["independent_replay_verified"] is False
            summary = ingestion.summarize(session, "fixture")
            assert summary["historical_only"] is True
            assert summary["receipts"] == 2
            assert summary["production_admission"] is False
            assert (
                session.run("MATCH (n) WHERE n:Task OR n:AgentRun OR n:TraceEvent RETURN count(n) AS n").single()["n"]
                == 0
            )
            session.run("MATCH (r:StrataExecutionReceipt) SET r.plan_id='f'+'f'+'f'+'f'").consume()
            with pytest.raises(ValueError, match="conflicting immutable"):
                ingestion.import_export(session, archive, "fixture", ARCHIVE_KEY)
        finally:
            session.run("DROP CONSTRAINT strata_execution_receipt_sequence_unique IF EXISTS").consume()
            session.run("DROP CONSTRAINT strata_execution_receipt_id_unique IF EXISTS").consume()


def test_strcap04_wide_capsule_preserves_session_identity():
    row = record(1, "0" * 64, 4, wide=True)
    verified = ingestion._validate_record(row, "fixture", 1, "0" * 64, ingestion.PAGE_SCHEMA_V2)
    assert verified["generation"] == 4
    assert verified["session_id"] == row["session_id"]
    assert verified["identity_provenance_sha256"] == INITIAL_BINDING



def test_strcap04_accepts_the_canonical_2048_instruction_limit():
    row = record(1, "0" * 64, 4, wide=True)
    assert row["instruction_count"] == ingestion.MAX_INSTRUCTIONS
    verified = ingestion._validate_record(row, "fixture", 1, "0" * 64, ingestion.PAGE_SCHEMA_V2)
    assert verified["instruction_count"] == 2048


def test_capsule_instruction_count_must_match_export_metadata():
    row = record(1, "0" * 64, 4, wide=True)
    row["instruction_count"] = 2047
    with pytest.raises(ValueError, match="capsule instruction count mismatch"):
        ingestion._validate_record(row, "fixture", 1, "0" * 64, ingestion.PAGE_SCHEMA_V2)


def test_instruction_count_above_strata_limit_is_rejected():
    row = record(1, "0" * 64, 4, wide=True)
    row["instruction_count"] = ingestion.MAX_INSTRUCTIONS + 1
    with pytest.raises(ValueError, match="invalid instruction count"):
        ingestion._validate_record(row, "fixture", 1, "0" * 64, ingestion.PAGE_SCHEMA_V2)


def test_strcap04_generation_only_checkpoint_remains_identityless():
    plan_id = "a" * 64
    payload = (
        b"STRCAP04"
        + b"\x01"
        + (9).to_bytes(8, "little")
        + (1).to_bytes(2, "little")
        + b"fixture-prefix"
        + bytes.fromhex(plan_id)
        + b"p" * 32
        + b"i" * 32
        + b"o" * 32
    )
    raw = payload + hashlib.sha256(payload).digest()
    receipt_id = sha(raw)
    previous = "0" * 64
    chain = hashlib.sha256(
        ingestion.FRAME_DOMAIN
        + bytes.fromhex(previous)
        + len(raw).to_bytes(4, "little")
        + bytes.fromhex(receipt_id)
        + raw
    ).hexdigest()
    row = {
        "sequence": 1,
        "receipt_id": receipt_id,
        "previous_hash": previous,
        "chain_hash": chain,
        "plan_id": plan_id,
        "session_id": None,
        "identity_provenance_sha256": None,
        "generation": 9,
        "instruction_count": 1,
        "output_count": 1,
        "sources": [],
        "capsule_sha256": receipt_id,
        "capsule_base64": base64.b64encode(raw).decode(),
    }
    verified = ingestion._validate_record(row, "fixture", 1, previous, ingestion.PAGE_SCHEMA_V2)
    assert verified["generation"] == 9
    assert verified["session_id"] is None
    assert verified["identity_provenance_sha256"] is None


def test_legacy_strcap01_capsule_remains_ingestable():
    plan_id = "a" * 64
    payload = b"STRCAP01" + b"\x01legacy" + bytes.fromhex(plan_id) + b"p" * 32 + b"i" * 32 + b"o" * 32
    raw = payload + hashlib.sha256(payload).digest()
    receipt_id = sha(raw)
    previous = "0" * 64
    chain = hashlib.sha256(
        ingestion.FRAME_DOMAIN
        + bytes.fromhex(previous)
        + len(raw).to_bytes(4, "little")
        + bytes.fromhex(receipt_id)
        + raw
    ).hexdigest()
    row = {
        "sequence": 1,
        "receipt_id": receipt_id,
        "previous_hash": previous,
        "chain_hash": chain,
        "plan_id": plan_id,
        "generation": None,
        "instruction_count": 1,
        "output_count": 1,
        "sources": [],
        "capsule_sha256": receipt_id,
        "capsule_base64": base64.b64encode(raw).decode(),
    }
    verified = ingestion._validate_record(row, "fixture", 1, previous)
    assert verified["generation"] is None
    assert verified["capsule_bytes"] == len(raw)


def test_legacy_strcap02_capsule_remains_ingestable_without_session_identity():
    plan_id = "a" * 64
    payload = (
        b"STRCAP02"
        + (3).to_bytes(8, "little")
        + b"\x01legacy"
        + bytes.fromhex(plan_id)
        + b"p" * 32
        + b"i" * 32
        + b"o" * 32
    )
    raw = payload + hashlib.sha256(payload).digest()
    receipt_id = sha(raw)
    previous = "0" * 64
    chain = hashlib.sha256(
        ingestion.FRAME_DOMAIN
        + bytes.fromhex(previous)
        + len(raw).to_bytes(4, "little")
        + bytes.fromhex(receipt_id)
        + raw
    ).hexdigest()
    row = {
        "sequence": 1,
        "receipt_id": receipt_id,
        "previous_hash": previous,
        "chain_hash": chain,
        "plan_id": plan_id,
        "generation": 3,
        "instruction_count": 1,
        "output_count": 1,
        "sources": [],
        "capsule_sha256": receipt_id,
        "capsule_base64": base64.b64encode(raw).decode(),
    }
    verified = ingestion._validate_record(row, "fixture", 1, previous)
    assert verified["generation"] == 3
    assert verified["capsule_bytes"] == len(raw)


def test_legacy_v1_page_is_archived_with_v1_schema(tmp_path):
    plan_id = "a" * 64
    payload = b"STRCAP01" + b"\x01fixture-prefix" + bytes.fromhex(plan_id) + b"p" * 32 + b"i" * 32 + b"o" * 32
    raw = payload + hashlib.sha256(payload).digest()
    receipt_id = sha(raw)
    previous = "0" * 64
    chain = hashlib.sha256(
        ingestion.FRAME_DOMAIN
        + bytes.fromhex(previous)
        + len(raw).to_bytes(4, "little")
        + bytes.fromhex(receipt_id)
        + raw
    ).hexdigest()
    row = {
        "sequence": 1,
        "receipt_id": receipt_id,
        "previous_hash": previous,
        "chain_hash": chain,
        "plan_id": plan_id,
        "generation": None,
        "instruction_count": 1,
        "output_count": 1,
        "sources": [],
        "capsule_sha256": receipt_id,
        "capsule_base64": base64.b64encode(raw).decode(),
    }
    legacy_page = page(0, previous, [row], chain, True)
    legacy_page["schema"] = ingestion.PAGE_SCHEMA_V1
    destination = tmp_path / "legacy-v1"

    def opener(request, timeout):
        return Response(json.dumps(legacy_page).encode())

    manifest = ingestion.collect_export(
        "http://127.0.0.1:19181",
        "secret",
        "fixture",
        destination,
        archive_key=ARCHIVE_KEY,
        opener=opener,
    )
    rows, _ = ingestion.load_export(destination, "fixture", ARCHIVE_KEY)
    assert manifest["schema"] == ingestion.ARCHIVE_SCHEMA_V1
    assert len(rows) == 1
    assert "session_id" not in rows[0]


def test_collector_continues_when_server_byte_budget_shortens_pages(tmp_path, monkeypatch):
    monkeypatch.setattr(ingestion, "MAX_CAPSULE_BYTES", 222)
    monkeypatch.setattr(ingestion, "MAX_EXPORT_CAPSULE_BYTES", 222)
    first = record(1, "0" * 64, 0)
    second = record(2, first["chain_hash"], 1)
    third = record(3, second["chain_hash"], 2)
    head = third["chain_hash"]
    pages = [
        page(0, "0" * 64, [first], head, False),
        page(1, first["chain_hash"], [second], head, False),
        page(2, second["chain_hash"], [third], head, True),
    ]
    calls = []

    def opener(request, timeout):
        calls.append(request.full_url)
        return Response(json.dumps(pages[len(calls) - 1]).encode())

    destination = tmp_path / "short-pages"
    ingestion.collect_export(
        "http://127.0.0.1:19181",
        "secret",
        "fixture",
        destination,
        page_limit=3,
        archive_key=ARCHIVE_KEY,
        opener=opener,
    )
    rows, _ = ingestion.load_export(destination, "fixture", ARCHIVE_KEY)
    assert len(rows) == 3
    assert len(calls) == 3


def test_importing_a_larger_later_snapshot_keeps_prior_receipts_idempotent(tmp_path):
    first_archive = tmp_path / "first"
    later_archive = tmp_path / "later"
    make_archive(first_archive, count=2)
    make_archive(later_archive, count=3)
    graph = FakeGraph()
    first = ingestion.import_export(graph, first_archive, archive_key=ARCHIVE_KEY)
    later = ingestion.import_export(graph, later_archive, archive_key=ARCHIVE_KEY)
    again = ingestion.import_export(graph, later_archive, archive_key=ARCHIVE_KEY)
    assert first["receipts"] == 2
    assert later["receipts"] == 3
    assert again == later
    assert len(graph.nodes) == 3


def test_phase104_rust_2048_export_imports_idempotently_into_disposable_graph(real_graph, tmp_path):  # noqa: F811
    fixture = Path(__file__).parent / "fixtures" / "phase104_strata_journal_export_2048.json"
    page_bytes = fixture.read_bytes()
    page_data = ingestion._json(page_bytes)
    assert page_data["schema"] == ingestion.PAGE_SCHEMA_V2
    assert len(page_data["records"]) == 2

    token = "phase104-fixture-token"

    def opener(request, timeout):
        assert request.get_header("Authorization") == "Bearer " + token
        return Response(page_bytes)

    archive = tmp_path / "phase104-wide-archive"
    manifest = ingestion.collect_export(
        "http://127.0.0.1:19181",
        token,
        "phase104-wide-fixture",
        archive,
        page_limit=32,
        archive_key=ARCHIVE_KEY,
        opener=opener,
    )
    rows, loaded_manifest = ingestion.load_export(
        archive, "phase104-wide-fixture", ARCHIVE_KEY
    )
    assert manifest == loaded_manifest
    assert [row["generation"] for row in rows] == [0, 1]
    assert all(row["instruction_count"] == 2048 for row in rows)
    assert all(len(row["sources"]) == 8 for row in rows)
    assert rows[0]["sources"][0]["version"] == 1
    assert rows[1]["sources"][0]["version"] == 2
    sensorgraph_source = next(source for source in rows[0]["sources"] if source["source_id"] == 101)
    assert sensorgraph_source["version"] == 41
    assert sensorgraph_source["query_identity_sha256"] == (
        "9008f26903012c6e7b41037599ecaad7e2b8681de58b0484e09d5508049ef1eb"
    )
    assert sensorgraph_source["snapshot_id_sha256"] == (
        "ed568583d7f895ff56cc3d9aa1a5908f603c0dc9eafd74da3410473ded12510c"
    )
    assert sensorgraph_source["evidence_receipt_sha256"] == (
        "ce5256dac7d4a494fe432825f4c220ed4010bd0c765ffddd04c711141dc5a89f"
    )
    assert next(source for source in rows[1]["sources"] if source["source_id"] == 101) == sensorgraph_source
    assert rows[0]["session_id"] == rows[1]["session_id"]
    assert rows[0]["identity_provenance_sha256"] == rows[1]["identity_provenance_sha256"]
    assert manifest["source_reported_replay_verified"] is True
    assert manifest["independent_replay_verified"] is False

    migration = (
        Path(__file__).resolve().parents[1]
        / "migrations/20261210_strata_execution_receipt_unique.cypher"
    ).read_text()
    constraints = []
    with real_graph._session() as session:
        for statement in migration.split(";"):
            if "CREATE CONSTRAINT" in statement:
                session.run(statement).consume()
                constraints.append(
                    "strata_execution_receipt_sequence_unique"
                    if "sequence" in statement
                    else "strata_execution_receipt_id_unique"
                )
        try:
            first = ingestion.import_export(session, archive, "phase104-wide-fixture", ARCHIVE_KEY)
            second = ingestion.import_export(session, archive, "phase104-wide-fixture", ARCHIVE_KEY)
            assert first == second
            assert first["receipts"] == 2
            assert first["production_admission"] is False
            assert first["hardware_execution_authenticated"] is False
            assert first["independent_replay_verified"] is False

            summary = ingestion.summarize(session, "phase104-wide-fixture")
            assert summary["historical_only"] is True
            assert summary["receipts"] == 2
            stored = list(
                session.run(
                    "MATCH (r:StrataExecutionReceipt {journal_id:$journal_id}) "
                    "RETURN r.sequence AS sequence, r.session_id AS session_id, "
                    "r.identity_provenance_sha256 AS identity, r.generation AS generation, "
                    "r.instruction_count AS instruction_count, r.sources_json AS sources_json "
                    "ORDER BY r.sequence",
                    journal_id="phase104-wide-fixture",
                )
            )
            assert [row["sequence"] for row in stored] == [1, 2]
            assert [row["generation"] for row in stored] == [0, 1]
            assert all(row["session_id"] == rows[0]["session_id"] for row in stored)
            assert all(row["identity"] == rows[0]["identity_provenance_sha256"] for row in stored)
            assert all(row["instruction_count"] == 2048 for row in stored)
            stored_sources = json.loads(stored[0]["sources_json"])
            assert len(stored_sources) == 8
            assert next(source for source in stored_sources if source["source_id"] == 101) == sensorgraph_source
            authority_nodes = session.run(
                "MATCH (n) WHERE n:Task OR n:AgentRun OR n:TraceEvent RETURN count(n) AS n"
            ).single()["n"]
            assert authority_nodes == 0
        finally:
            for constraint in constraints:
                session.run(f"DROP CONSTRAINT {constraint} IF EXISTS").consume()
