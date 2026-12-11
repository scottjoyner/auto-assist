"""Bounded, replay-aware ingestion of Magnitude Strata receipt-journal exports.

The collector verifies the transport hash chain and capsule integrity. It does
not independently execute the Rust plan or authenticate hardware execution.
Imported graph records are historical evidence only and never grant admission.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

PAGE_SCHEMA_V1 = "magnitude.strata.journal-export.v1"
PAGE_SCHEMA_V2 = "magnitude.strata.journal-export.v2"
PAGE_SCHEMA = PAGE_SCHEMA_V2
ARCHIVE_SCHEMA_V1 = "assistx.strata-journal-archive.v1"
ARCHIVE_SCHEMA_V2 = "assistx.strata-journal-archive.v2"
ARCHIVE_SCHEMA = ARCHIVE_SCHEMA_V2
NODE_SCHEMA_V1 = "assistx.strata-execution-receipt.v1"
NODE_SCHEMA = "assistx.strata-execution-receipt.v2"
LABEL = "StrataExecutionReceipt"
HEX = re.compile(r"[0-9a-f]{64}")
MAX_PAGE_BYTES = 16_000_000
MAX_ARCHIVE_BYTES = 64_000_000
MAX_CAPSULE_BYTES = 256 * 1024
MAX_EXPORT_CAPSULE_BYTES = 4 * 1024 * 1024
MAX_RECORDS = 65_536
# Keep in lockstep with Strata MAX_NODES / LEGACY_MAX_NODES.
MAX_INSTRUCTIONS = 2_048
MAX_LEGACY_INSTRUCTIONS = 32
FRAME_DOMAIN = b"magnitude.strata.receipt-journal.frame.v1\0"
SESSION_DOMAIN = b"magnitude.strata.reasoning-session.v1\0"
PAGE_FIELDS = frozenset(
    {
        "schema",
        "after_sequence",
        "first_sequence",
        "next_sequence",
        "complete",
        "anchor_hash",
        "batch_head",
        "journal_head",
        "read_only",
        "task_binding_required",
        "production_admission",
        "hardware_execution_authenticated",
        "records",
    }
)
RECORD_FIELDS_V1 = frozenset(
    {
        "sequence",
        "receipt_id",
        "previous_hash",
        "chain_hash",
        "plan_id",
        "generation",
        "instruction_count",
        "output_count",
        "sources",
        "capsule_sha256",
        "capsule_base64",
    }
)
RECORD_FIELDS_V2 = RECORD_FIELDS_V1 | frozenset(
    {"session_id", "identity_provenance_sha256"}
)
SOURCE_FIELDS = frozenset(
    {
        "source_id",
        "version",
        "query_identity_sha256",
        "snapshot_id_sha256",
        "evidence_receipt_sha256",
    }
)
MANIFEST_FIELDS = frozenset(
    {
        "schema",
        "journal_id",
        "source_origin",
        "journal_head",
        "records",
        "first_sequence",
        "last_sequence",
        "records_sha256",
        "source_reported_replay_verified",
        "independent_replay_verified",
        "production_admission",
        "hardware_execution_authenticated",
        "task_binding_required",
        "archive_key_id",
        "archive_hmac_sha256",
    }
)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _json(raw: bytes):
    return json.loads(
        raw,
        object_pairs_hook=_unique,
        parse_constant=lambda _: (_ for _ in ()).throw(ValueError("non-finite JSON number")),
    )


def _integer(value, low=0, high=2**63 - 1) -> bool:
    return type(value) is int and low <= value <= high


def _digest(value) -> bool:
    return isinstance(value, str) and HEX.fullmatch(value) is not None


def _archive_key(value) -> bytes:
    key = value.encode() if isinstance(value, str) else value
    if not isinstance(key, bytes) or len(key) < 32:
        raise ValueError("archive HMAC key must contain at least 32 bytes")
    return key


def _capsule_metadata(capsule: bytes):
    if not 160 <= len(capsule) <= MAX_CAPSULE_BYTES:
        raise ValueError("capsule size outside bounds")
    payload, trailer = capsule[:-32], capsule[-32:]
    if hashlib.sha256(payload).digest() != trailer:
        raise ValueError("capsule trailer integrity mismatch")
    magic = capsule[:8]
    if magic == b"STRCAP01":
        generation = None
        identity_provenance_sha256 = None
        offset = 8
        count_width = 1
        max_instructions = MAX_LEGACY_INSTRUCTIONS
    elif magic == b"STRCAP02":
        if len(capsule) < 168:
            raise ValueError("truncated versioned capsule")
        generation = int.from_bytes(capsule[8:16], "little")
        identity_provenance_sha256 = None
        offset = 16
        count_width = 1
        max_instructions = MAX_LEGACY_INSTRUCTIONS
    elif magic == b"STRCAP03":
        if len(capsule) < 8 + 8 + 32 + 160:
            raise ValueError("truncated source-bound capsule")
        generation = int.from_bytes(capsule[8:16], "little")
        identity_provenance_sha256 = capsule[16:48].hex()
        offset = 48
        count_width = 1
        max_instructions = MAX_LEGACY_INSTRUCTIONS
    elif magic == b"STRCAP04":
        if len(capsule) < 8 + 1 + 160:
            raise ValueError("truncated wide capsule")
        flags = capsule[8]
        if flags & ~3 or (flags & 2 and not flags & 1):
            raise ValueError("invalid wide capsule flags")
        offset = 9
        generation = None
        identity_provenance_sha256 = None
        if flags & 1:
            if len(capsule) < offset + 8 + 2 + 160:
                raise ValueError("truncated wide capsule generation")
            generation = int.from_bytes(capsule[offset : offset + 8], "little")
            offset += 8
        if flags & 2:
            if len(capsule) < offset + 32 + 2 + 160:
                raise ValueError("truncated wide capsule session identity")
            identity_provenance_sha256 = capsule[offset : offset + 32].hex()
            offset += 32
        count_width = 2
        max_instructions = MAX_INSTRUCTIONS
    else:
        raise ValueError("unsupported capsule format")
    metadata_start = len(capsule) - 160
    if offset + count_width > metadata_start:
        raise ValueError("truncated capsule instruction count")
    instruction_count = int.from_bytes(capsule[offset : offset + count_width], "little")
    if not 1 <= instruction_count <= max_instructions:
        raise ValueError("invalid capsule instruction count")
    plan_id = capsule[-160:-128].hex()
    session_id = None
    if identity_provenance_sha256 is not None:
        session_id = hashlib.sha256(
            SESSION_DOMAIN
            + bytes.fromhex(plan_id)
            + bytes.fromhex(identity_provenance_sha256)
        ).hexdigest()
    return plan_id, generation, session_id, identity_provenance_sha256, instruction_count

def _validate_source(source):
    if not isinstance(source, dict) or set(source) != SOURCE_FIELDS:
        raise ValueError("unexpected source-version fields")
    if not _integer(source["source_id"], 0, 2**32 - 1):
        raise ValueError("invalid source id")
    if not _integer(source["version"], 0, 2**64 - 1):
        raise ValueError("invalid source version")
    for key in ("query_identity_sha256", "snapshot_id_sha256", "evidence_receipt_sha256"):
        if not _digest(source[key]):
            raise ValueError("invalid source fingerprint")


def _validate_record(record, journal_id, sequence, previous_hash, schema=PAGE_SCHEMA_V1):
    if schema == PAGE_SCHEMA_V1:
        expected_fields = RECORD_FIELDS_V1
    elif schema == PAGE_SCHEMA_V2:
        expected_fields = RECORD_FIELDS_V2
    else:
        raise ValueError("unsupported journal record schema")
    if not isinstance(record, dict) or set(record) != expected_fields:
        raise ValueError("unexpected receipt fields")
    if not _integer(record["sequence"], 1, MAX_RECORDS) or record["sequence"] != sequence:
        raise ValueError("receipt sequence discontinuity")
    for key in ("receipt_id", "previous_hash", "chain_hash", "plan_id", "capsule_sha256"):
        if not _digest(record[key]):
            raise ValueError("invalid receipt digest")
    if record["previous_hash"] != previous_hash:
        raise ValueError("receipt previous-hash discontinuity")
    if record["capsule_sha256"] != record["receipt_id"]:
        raise ValueError("receipt/capsule digest mismatch")
    if record["generation"] is not None and not _integer(record["generation"], 0, 2**64 - 1):
        raise ValueError("invalid session generation")
    if not _integer(record["instruction_count"], 1, MAX_INSTRUCTIONS):
        raise ValueError("invalid instruction count")
    if not _integer(record["output_count"], 1, 8):
        raise ValueError("invalid output count")
    if not isinstance(record["sources"], list) or len(record["sources"]) > 1024:
        raise ValueError("invalid source-version list")
    for source in record["sources"]:
        _validate_source(source)
    if schema == PAGE_SCHEMA_V2:
        session_id = record["session_id"]
        identity = record["identity_provenance_sha256"]
        if session_id is not None and not _digest(session_id):
            raise ValueError("invalid session identity")
        if identity is not None and not _digest(identity):
            raise ValueError("invalid initial source-binding fingerprint")
        if (session_id is None) != (identity is None):
            raise ValueError("incomplete session identity")
    encoded = record["capsule_base64"]
    if not isinstance(encoded, str) or len(encoded) > (MAX_CAPSULE_BYTES * 4 // 3 + 8):
        raise ValueError("invalid capsule encoding")
    try:
        capsule = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("invalid capsule base64") from exc
    receipt_id = _sha(capsule)
    if receipt_id != record["receipt_id"]:
        raise ValueError("capsule receipt hash mismatch")
    plan_id, generation, session_id, identity, capsule_instruction_count = _capsule_metadata(capsule)
    if capsule_instruction_count != record["instruction_count"]:
        raise ValueError("capsule instruction count mismatch")
    if plan_id != record["plan_id"] or generation != record["generation"]:
        raise ValueError("capsule metadata mismatch")
    if schema == PAGE_SCHEMA_V1:
        if session_id is not None or identity is not None:
            raise ValueError("source-bound capsule requires journal export v2")
    elif session_id != record["session_id"] or identity != record["identity_provenance_sha256"]:
        raise ValueError("capsule session identity mismatch")
    length = len(capsule).to_bytes(4, "little")
    frame = hashlib.sha256(
        FRAME_DOMAIN + bytes.fromhex(previous_hash) + length + bytes.fromhex(receipt_id) + capsule
    ).hexdigest()
    if frame != record["chain_hash"]:
        raise ValueError("receipt frame hash mismatch")
    return {**record, "capsule_bytes": len(capsule)}

def _validate_page(page, journal_id, expected_after, expected_anchor, expected_head):
    if not isinstance(page, dict) or set(page) != PAGE_FIELDS:
        raise ValueError("unexpected journal page fields")
    if page["schema"] not in (PAGE_SCHEMA_V1, PAGE_SCHEMA_V2):
        raise ValueError("unsupported journal export schema")
    if type(page["after_sequence"]) is not int or page["after_sequence"] != expected_after:
        raise ValueError("journal cursor discontinuity")
    if type(page["first_sequence"]) is not int or page["first_sequence"] != expected_after + 1:
        raise ValueError("journal first-sequence mismatch")
    if not _integer(page["next_sequence"], expected_after, MAX_RECORDS):
        raise ValueError("invalid journal next sequence")
    if type(page["complete"]) is not bool:
        raise ValueError("invalid journal completion flag")
    if any(page[key] is not True for key in ("read_only", "task_binding_required")):
        raise ValueError("journal export trust flags missing")
    if any(page[key] is not False for key in ("production_admission", "hardware_execution_authenticated")):
        raise ValueError("journal export must not assert production authority")
    for key in ("anchor_hash", "batch_head", "journal_head"):
        if not _digest(page[key]):
            raise ValueError("invalid journal page hash")
    if page["anchor_hash"] != expected_anchor:
        raise ValueError("journal page anchor mismatch")
    if expected_head is not None and page["journal_head"] != expected_head:
        raise ValueError("journal changed during paginated export")
    records = page["records"]
    if not isinstance(records, list) or len(records) > 256:
        raise ValueError("invalid journal page records")
    if page["next_sequence"] != expected_after + len(records):
        raise ValueError("journal page cursor does not match record count")
    if not records and not page["complete"]:
        raise ValueError("journal export made no pagination progress")
    previous = expected_anchor
    validated = []
    for index, record in enumerate(records, 1):
        row = _validate_record(record, journal_id, expected_after + index, previous, page["schema"])
        validated.append(row)
        previous = record["chain_hash"]
    if page["batch_head"] != previous:
        raise ValueError("journal page head mismatch")
    if page["complete"] and page["batch_head"] != page["journal_head"]:
        raise ValueError("completed export does not reach journal head")
    return validated


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, new_url):
        return None


def _open_no_redirect(request, timeout):
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)


def collect_export(
    base_url: str,
    token: str,
    journal_id: str,
    destination: Path,
    *,
    page_limit: int = 32,
    timeout: float = 15.0,
    archive_key: bytes | str | None = None,
    opener=None,
):
    """Fetch a stable complete journal snapshot and atomically write an archive."""
    if (
        not isinstance(journal_id, str)
        or not journal_id.strip()
        or len(journal_id) > 128
        or any(ord(char) < 32 for char in journal_id)
    ):
        raise ValueError("invalid journal id")
    if not isinstance(token, str) or not token.strip() or len(token) > 8192 or any(ord(char) < 32 for char in token):
        raise ValueError("non-empty valid bearer token required")
    if type(timeout) not in (int, float) or not 0 < timeout <= 300:
        raise ValueError("invalid HTTP timeout")
    key = _archive_key(archive_key)
    if not _integer(page_limit, 1, 32):
        raise ValueError("page limit must be between 1 and 32")
    parsed = urllib.parse.urlsplit(base_url)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid journal service URL")
    if parsed.scheme == "http":
        host = parsed.hostname or ""
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = host.lower() == "localhost"
        if not loopback:
            raise ValueError("bearer-token export requires HTTPS except on loopback")
    endpoint = base_url.rstrip("/") + "/api/v1/strata/journal/export"
    opener = _open_no_redirect if opener is None else opener
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    rows = []
    total_bytes = 0
    after = 0
    anchor = "0" * 64
    journal_head = None
    page_schema = None
    guaranteed_page_records = min(page_limit, max(1, MAX_EXPORT_CAPSULE_BYTES // MAX_CAPSULE_BYTES))
    max_pages = (MAX_RECORDS + guaranteed_page_records - 1) // guaranteed_page_records + 1
    for _ in range(max_pages):
        url = (
            endpoint
            + "?"
            + urllib.parse.urlencode(
                {
                    "after_sequence": after,
                    "limit": page_limit,
                }
            )
        )
        request = urllib.request.Request(
            url,
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
            },
        )
        try:
            with opener(request, timeout=timeout) as response:
                raw = response.read(MAX_PAGE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            raise ValueError(f"journal export HTTP {exc.code}") from exc
        if len(raw) > MAX_PAGE_BYTES:
            raise ValueError("journal export page exceeds size limit")
        page = _json(raw)
        validated = _validate_page(page, journal_id, after, anchor, journal_head)
        if page_schema is None:
            page_schema = page["schema"]
        elif page["schema"] != page_schema:
            raise ValueError("journal export schema changed during pagination")
        if journal_head is None:
            journal_head = page["journal_head"]
        rows.extend(validated)
        total_bytes += sum(row["capsule_bytes"] for row in validated)
        if len(rows) > MAX_RECORDS or total_bytes > MAX_ARCHIVE_BYTES:
            raise ValueError("journal archive exceeds size limit")
        after = page["next_sequence"]
        anchor = page["batch_head"]
        if page["complete"]:
            break
    else:
        raise ValueError("journal export exceeded pagination bound")

    if journal_head is None:
        raise ValueError("journal export returned no page")
    if anchor != journal_head:
        raise ValueError("journal export did not reach stable head")
    raw_rows = b"".join(_canonical({k: v for k, v in row.items() if k != "capsule_bytes"}) + b"\n" for row in rows)
    if len(raw_rows) > MAX_ARCHIVE_BYTES:
        raise ValueError("journal archive exceeds encoded size limit")
    manifest = {
        "schema": ARCHIVE_SCHEMA_V2 if page_schema == PAGE_SCHEMA_V2 else ARCHIVE_SCHEMA_V1,
        "journal_id": journal_id,
        "source_origin": parsed.scheme + "://" + parsed.netloc,
        "journal_head": journal_head,
        "records": len(rows),
        "first_sequence": 1 if rows else 0,
        "last_sequence": len(rows),
        "records_sha256": _sha(raw_rows),
        "source_reported_replay_verified": True,
        "independent_replay_verified": False,
        "production_admission": False,
        "hardware_execution_authenticated": False,
        "task_binding_required": True,
        "archive_key_id": _sha(key)[:16],
    }
    manifest["archive_hmac_sha256"] = hmac.new(key, _canonical(manifest), hashlib.sha256).hexdigest()
    temp = Path(tempfile.mkdtemp(prefix=".strata-journal-", dir=destination.parent))
    try:
        (temp / "records.jsonl").write_bytes(raw_rows)
        (temp / "manifest.json").write_bytes(_canonical(manifest) + b"\n")
        for name in ("records.jsonl", "manifest.json"):
            with (temp / name).open("rb") as stream:
                os.fsync(stream.fileno())
        temp_fd = os.open(temp, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(temp_fd)
        finally:
            os.close(temp_fd)
        os.rename(temp, destination)
        parent_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(parent_fd)
        finally:
            os.close(parent_fd)
    except Exception:
        shutil.rmtree(temp, ignore_errors=True)
        raise
    return manifest


def load_export(
    directory: Path,
    expected_journal_id: str | None = None,
    archive_key: bytes | str | None = None,
):
    """Revalidate the complete offline archive before any graph mutation."""
    directory = Path(directory)
    manifest_path = directory / "manifest.json"
    records_path = directory / "records.jsonl"
    if (
        not directory.is_dir()
        or manifest_path.is_symlink()
        or records_path.is_symlink()
        or not manifest_path.is_file()
        or not records_path.is_file()
    ):
        raise ValueError("invalid journal archive paths")
    with manifest_path.open("rb") as stream:
        manifest_raw = stream.read(1_000_001)
    with records_path.open("rb") as stream:
        records_raw = stream.read(MAX_ARCHIVE_BYTES + 1)
    if len(manifest_raw) > 1_000_000 or len(records_raw) > MAX_ARCHIVE_BYTES:
        raise ValueError("journal archive exceeds size limit")
    manifest = _json(manifest_raw)
    key = _archive_key(archive_key)
    if not isinstance(manifest, dict) or set(manifest) != MANIFEST_FIELDS:
        raise ValueError("unexpected journal archive manifest")
    if manifest["schema"] not in (ARCHIVE_SCHEMA_V1, ARCHIVE_SCHEMA_V2):
        raise ValueError("unsupported journal archive")
    if expected_journal_id is not None and manifest["journal_id"] != expected_journal_id:
        raise ValueError("journal id mismatch")
    if (
        not isinstance(manifest["journal_id"], str)
        or not manifest["journal_id"].strip()
        or len(manifest["journal_id"]) > 128
        or any(ord(c) < 32 for c in manifest["journal_id"])
    ):
        raise ValueError("invalid journal id")
    if manifest["archive_key_id"] != _sha(key)[:16] or not _digest(manifest["archive_hmac_sha256"]):
        raise ValueError("journal archive key identity mismatch")
    unsigned = {key_name: value for key_name, value in manifest.items() if key_name != "archive_hmac_sha256"}
    expected_hmac = hmac.new(key, _canonical(unsigned), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hmac, manifest["archive_hmac_sha256"]):
        raise ValueError("journal archive HMAC mismatch")
    if not _integer(manifest["records"], 0, MAX_RECORDS):
        raise ValueError("invalid journal archive record count")
    if not isinstance(manifest["source_origin"], str) or len(manifest["source_origin"]) > 512:
        raise ValueError("invalid journal source origin")
    if not _digest(manifest["journal_head"]) or manifest["records_sha256"] != _sha(records_raw):
        raise ValueError("journal archive integrity mismatch")
    if any(
        manifest[key] is not expected
        for key, expected in (
            ("source_reported_replay_verified", True),
            ("independent_replay_verified", False),
            ("production_admission", False),
            ("hardware_execution_authenticated", False),
            ("task_binding_required", True),
        )
    ):
        raise ValueError("invalid journal archive trust flags")
    rows = []
    previous = "0" * 64
    for sequence, line in enumerate(records_raw.splitlines(), 1):
        record = _json(line)
        record_schema = PAGE_SCHEMA_V1 if manifest["schema"] == ARCHIVE_SCHEMA_V1 else PAGE_SCHEMA_V2
        rows.append(_validate_record(record, manifest["journal_id"], sequence, previous, record_schema))
        previous = record["chain_hash"]
    if len(rows) != manifest["records"] or len(rows) > MAX_RECORDS:
        raise ValueError("journal archive record count mismatch")
    if (
        type(manifest["first_sequence"]) is not int
        or type(manifest["last_sequence"]) is not int
        or manifest["first_sequence"] != (1 if rows else 0)
        or manifest["last_sequence"] != len(rows)
    ):
        raise ValueError("journal archive sequence bounds mismatch")
    if previous != manifest["journal_head"]:
        raise ValueError("journal archive head mismatch")
    return rows, manifest


def import_export(
    session,
    directory: Path,
    expected_journal_id: str | None = None,
    archive_key: bytes | str | None = None,
):
    """Idempotently import immutable, non-admitting journal evidence into Neo4j.

    Snapshot head and archive origin stay in the signed archive manifest, not
    on receipt nodes, so later larger snapshots do not mutate prior receipts.
    """
    rows, manifest = load_export(directory, expected_journal_id, archive_key)
    if not rows:
        return {
            "journal_id": manifest["journal_id"],
            "receipts": 0,
            "production_admission": False,
            "hardware_execution_authenticated": False,
        }
    graph_rows = []
    for row in rows:
        graph_rows.append(
            {
                "schema": NODE_SCHEMA,
                "journal_id": manifest["journal_id"],
                "verification_scope": "magnitude-server-replay",
                "sequence": row["sequence"],
                "receipt_id": row["receipt_id"],
                "previous_hash": row["previous_hash"],
                "chain_hash": row["chain_hash"],
                "plan_id": row["plan_id"],
                "session_id": row.get("session_id"),
                "identity_provenance_sha256": row.get("identity_provenance_sha256"),
                "generation": row["generation"],
                "instruction_count": row["instruction_count"],
                "output_count": row["output_count"],
                "sources_json": _canonical(row["sources"]).decode(),
                "capsule_sha256": row["capsule_sha256"],
                "capsule_base64": row["capsule_base64"],
                "source_reported_replay_verified": True,
                "independent_replay_verified": False,
                "production_admission": False,
                "hardware_execution_authenticated": False,
                "task_binding_required": True,
            }
        )
        graph_rows[-1] = {key: value for key, value in graph_rows[-1].items() if value is not None}

    def write(tx):
        constraints = {
            (tuple(record["labelsOrTypes"]), frozenset(record["properties"]))
            for record in tx.run(
                "SHOW CONSTRAINTS YIELD type,labelsOrTypes,properties "
                "WHERE type IN ['UNIQUENESS','NODE_PROPERTY_UNIQUENESS'] "
                "AND labelsOrTypes=['StrataExecutionReceipt'] "
                "RETURN labelsOrTypes,properties"
            )
        }
        required = {
            ((LABEL,), frozenset(("journal_id", "sequence"))),
            ((LABEL,), frozenset(("journal_id", "receipt_id"))),
        }
        if not required <= constraints:
            raise ValueError("Strata execution receipt uniqueness constraints missing")
        result = list(
            tx.run(
                "UNWIND $rows AS row "
                "MERGE (r:StrataExecutionReceipt {journal_id:row.journal_id, sequence:row.sequence}) "
                "ON CREATE SET r += row, r.imported_at_ms=timestamp() "
                "RETURN r.sequence AS sequence, properties(r) AS props",
                rows=graph_rows,
            )
        )
        expected = {row["sequence"]: _canonical(row) for row in graph_rows}
        actual = {
            record["sequence"]: _canonical(
                {key: value for key, value in record["props"].items() if key != "imported_at_ms"}
            )
            for record in result
        }
        if len(result) != len(graph_rows) or actual != expected:
            raise ValueError("conflicting immutable Strata receipt")
        if any(
            type(record["props"].get("imported_at_ms")) is not int or record["props"]["imported_at_ms"] < 0
            for record in result
        ):
            raise ValueError("invalid Strata receipt import timestamp")
        return {
            "journal_id": manifest["journal_id"],
            "receipts": len(graph_rows),
            "journal_head": manifest["journal_head"],
            "production_admission": False,
            "hardware_execution_authenticated": False,
            "independent_replay_verified": False,
        }

    return session.execute_write(write)


def summarize(session, journal_id: str | None = None):
    """Historical-only aggregate; never infer runtime capacity or admission."""
    records = list(
        session.run(
            "MATCH (r:StrataExecutionReceipt) "
            "WHERE r.schema IN $schemas AND r.source_reported_replay_verified=true "
            "AND r.task_binding_required=true AND r.production_admission=false "
            "AND r.hardware_execution_authenticated=false "
            "AND r.independent_replay_verified=false "
            "AND ($journal_id IS NULL OR r.journal_id=$journal_id) "
            "RETURN r.journal_id AS journal_id,count(r) AS receipts,"
            "min(r.sequence) AS first_sequence,max(r.sequence) AS last_sequence,"
            "count(DISTINCT r.plan_id) AS plans "
            "ORDER BY journal_id",
            schemas=[NODE_SCHEMA_V1, NODE_SCHEMA],
            journal_id=journal_id,
        )
    )
    groups = [dict(record) for record in records]
    return {
        "schema": "assistx.strata-journal-summary.v1",
        "historical_only": True,
        "production_admission": False,
        "hardware_execution_authenticated": False,
        "independent_replay_verified": False,
        "status": "recorded" if groups else "no_imported_evidence",
        "groups": groups,
        "receipts": sum(group["receipts"] for group in groups),
    }
