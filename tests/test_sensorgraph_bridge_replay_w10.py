"""Offline SensorGraph/outbox bridge replay + claim_owner fence assertions (w10).

Self-contained and offline: no MCP server, no network, no live DB, no production
change. It loads the reviewed claim-protocol ``OutboxClient`` from committed
history (r23, ``73ab5a57``) and replays the bridge sequence described in
``docs/mcp-outbox-bridge-r22.md`` §§1-3 and §8 against the *real* fence code.

It pins the doc's authority boundary with executable assertions:

* an ``sess-`` MCP / x1-370 correlation label is **not** a fence -- a stale
  claim carrying one is recovered with a fresh token (§2 step 3, §8);
* quarantine-labelled rows are never claimable, even after lease expiry (§1);
* a release presenting any wrong token (including the session label) is
  fenced out, and only the exact ``claim_owner`` token can release (§3, §8).

Set ``ASSISTX_CLAIM_SRC`` to point at another reviewed copy of the claim
source; otherwise the pinned historical object is read via ``git show``. The
source check skips cleanly when neither is available.
"""

import os
import sqlite3
import subprocess
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
PINNED_CLAIM_COMMIT = "73ab5a57652c7a49f0f568d4638f1e96c546cb6c"
CLAIM_SRC_REL = "src/assistx/outbox_client.py"

# Correlation metadata only -- never a release fence (doc §2 step 3, §8).
SESSION_LABEL = "sess-" + "a" * 32
QUARANTINE_LABEL = "quarantine:operator-hold"


def _load_claim_module():
    """Load the reviewed claim-protocol source into an isolated module."""
    override = os.environ.get("ASSISTX_CLAIM_SRC")
    if override and Path(override).is_file():
        src = Path(override).read_text(encoding="utf-8")
        origin = override
    else:
        try:
            result = subprocess.run(
                [
                    "git",
                    "-C",
                    str(REPO_ROOT),
                    "show",
                    f"{PINNED_CLAIM_COMMIT}:{CLAIM_SRC_REL}",
                ],
                capture_output=True,
                text=True,
                check=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            pytest.skip(f"reviewed claim-protocol source unavailable: {exc}")
        src = result.stdout
        origin = f"{PINNED_CLAIM_COMMIT}:{CLAIM_SRC_REL}"
    mod = types.ModuleType("assistx_claim_replay")
    mod.__file__ = origin
    exec(compile(src, origin, "exec"), mod.__dict__)
    return mod


@pytest.fixture(scope="module")
def claim_mod():
    return _load_claim_module()


@pytest.fixture()
def client(claim_mod, tmp_path):
    """A real flusher on a tmp_path SQLite file with delivery disabled."""
    return claim_mod.OutboxClient(
        db_path=str(tmp_path / "outbox.sqlite"),
        api_url="",
        auto_flush=False,
        claim_lease_s=90,
    )


def _seed(client, rows):
    """Insert claim-era rows; each row is a dict of outbox fields."""
    with client._lock:
        conn = sqlite3.connect(client.db_path)
        try:
            for row in rows:
                conn.execute(
                    "INSERT INTO outbox (outbox_id, event_id, payload_json, "
                    "attempt_count, last_attempt_at, status, created_at, "
                    "claim_owner, claimed_at) VALUES (?, ?, ?, 0, NULL, ?, ?, ?, ?)",
                    (
                        row["outbox_id"],
                        row["event_id"],
                        "{}",
                        row.get("status", "pending"),
                        datetime.now(UTC).isoformat(),
                        row.get("claim_owner"),
                        row.get("claimed_at"),
                    ),
                )
            conn.commit()
        finally:
            conn.close()


def _row(client, outbox_id, columns):
    with sqlite3.connect(client.db_path) as conn:
        return conn.execute(
            f"SELECT {', '.join(columns)} FROM outbox WHERE outbox_id=?",
            (outbox_id,),
        ).fetchone()


def test_stale_session_claim_is_recovered_with_fresh_token(client):
    """A stale sess-* claim is not a fence: it is recovered with a fresh token."""
    _seed(
        client,
        [
            {
                "outbox_id": "stale-sess-1",
                "event_id": "evt-stale",
                "status": "claimed",
                "claim_owner": SESSION_LABEL,
                "claimed_at": (datetime.now(UTC) - timedelta(seconds=200)).isoformat(),
            }
        ],
    )
    entry = client._claim_next()
    assert entry is not None
    assert entry.outbox_id == "stale-sess-1"
    assert entry.status == "claimed"
    # The new fence token is a fresh uuid4 hex string, not the old session label.
    assert entry.claim_owner != SESSION_LABEL
    assert entry.claim_owner
    assert all(c in "0123456789abcdef" for c in entry.claim_owner)
    assert len(entry.claim_owner) == 32


def test_claim_owner_token_is_the_sole_release_fence(client, claim_mod):
    """Every wrong token -- including the session label -- is fenced out."""
    _seed(client, [{"outbox_id": "fence-1", "event_id": "evt-fence"}])
    entry = client._claim_next()
    assert entry is not None
    token = entry.claim_owner
    assert token != SESSION_LABEL

    wrong_tokens = [
        SESSION_LABEL,
        "0" * 32,
        token[:-1] + ("0" if token[-1] != "0" else "1"),
        "",
    ]
    for wrong in wrong_tokens:
        bad = claim_mod.OutboxEntry(
            entry.outbox_id,
            entry.event_id,
            entry.payload_json,
            entry.attempt_count,
            entry.last_attempt_at,
            "claimed",
            entry.created_at,
        )
        bad.claim_owner = wrong
        assert client._release(bad, "delivered", 1) is False

    # None of the fenced attempts touched the row.
    assert _row(client, "fence-1", ["status", "claim_owner"]) == ("claimed", token)

    # Only the exact token releases, and the fence is cleared afterwards.
    assert client._release(entry, "delivered", 1) is True
    assert _row(client, "fence-1", ["status", "claim_owner"]) == ("delivered", None)
    # A replayed release with the same token cannot double-release a row.
    assert client._release(entry, "delivered", 2) is False


def test_quarantine_hold_survives_lease_expiry(client):
    """A quarantine marker is a hold, not a claim; expiry does not release it."""
    _seed(
        client,
        [
            {
                "outbox_id": "held-1",
                "event_id": "evt-held",
                "status": "claimed",
                "claim_owner": QUARANTINE_LABEL,
                "claimed_at": (datetime.now(UTC) - timedelta(seconds=5000)).isoformat(),
            },
            {"outbox_id": "free-1", "event_id": "evt-free"},
        ],
    )
    claimed_ids = []
    for _ in range(5):
        entry = client._claim_next()
        if entry is None:
            break
        claimed_ids.append(entry.outbox_id)
    assert "held-1" not in claimed_ids
    assert "free-1" in claimed_ids
    assert _row(client, "held-1", ["status", "claim_owner"]) == (
        "claimed",
        QUARANTINE_LABEL,
    )


def test_valid_session_owner_cannot_claim_a_quarantine_hold(client):
    """A valid session owner= label cannot bypass a genuine operator hold.

    The forgery guard refuses quarantine-shaped labels; the converse attack is
    to present an innocent session label to claim a row that is operator-held.
    The quarantine guard lives in both the claim SELECT and its guarded UPDATE,
    independent of ``owner`` validation, so the hold survives even with a valid
    owner supplied (doc §1, §8). Use a static expired timestamp to stay offline
    and independent of the clock import style. Hermetic: tmp_path SQLite only.
    """
    held = "QUARANTINE:operator-hold"  # upper-case exercises SQLite's case-insensitive LIKE
    expired = "2000-01-01T00:00:00+00:00"
    _seed(
        client,
        [
            {
                "outbox_id": "held-owner-1",
                "event_id": "evt-held-owner",
                "status": "claimed",
                "claim_owner": held,
                "claimed_at": expired,
            },
            {"outbox_id": "free-owner-1", "event_id": "evt-free-owner"},
        ],
    )

    # The valid session label claims only the free row, never the held one.
    entry = client._claim_next(owner=SESSION_LABEL)
    assert entry is not None
    assert entry.outbox_id == "free-owner-1"
    assert entry.claim_owner == SESSION_LABEL

    # The operator hold is untouched: still claimed by its quarantine marker,
    # never rewritten with the supplied session label.
    assert _row(client, "held-owner-1", ["status", "claim_owner"]) == ("claimed", held)
    # Repeated claims cannot take the expired hold either.
    assert client._claim_next(owner=SESSION_LABEL) is None
    assert _row(client, "held-owner-1", ["status", "claim_owner"]) == ("claimed", held)


def test_session_supplied_owner_cannot_forge_operator_hold(client, claim_mod):
    """A session/x1-370 label passed as owner= cannot escalate to operator authority.

    The reviewed claim protocol lets a caller supply ``owner=`` to correlate a
    claim with its own identity (doc §8: "correlation metadata, not principals").
    Because SQLite LIKE is ASCII-case-insensitive, an unvalidated label such as
    ``QUARANTINE:hold`` would be treated as an operator quarantine hold by the
    claim guard -- a session could forge a permanent hold and act as a principal.
    The guard rejects the prefix in every casing; a legitimate session label is
    accepted only as the release fence, never as authority.
    """
    # Case-insensitive quarantine forgery is refused at label validation.
    for forged in (
        "quarantine:operator-hold",
        "QUARANTINE:operator-hold",
        "QuArAnTiNe:operator-hold",
    ):
        with pytest.raises(ValueError):
            claim_mod._validate_claim_owner(forged)

    # A claim attempt carrying a forged hold label is refused without touching
    # the row (it stays pending/claimable rather than becoming a fake hold).
    _seed(client, [{"outbox_id": "forged-1", "event_id": "evt-forged"}])
    with pytest.raises(ValueError):
        client._claim_next(owner="QUARANTINE:operator-hold")
    assert _row(client, "forged-1", ["status", "claim_owner"]) == ("pending", None)

    # A valid session label is accepted as owner but is only the release fence:
    # a different session/x1-370-derived label is fenced out.
    entry = client._claim_next(owner=SESSION_LABEL)
    assert entry is not None
    assert entry.claim_owner == SESSION_LABEL
    impostor = claim_mod.OutboxEntry(
        entry.outbox_id,
        entry.event_id,
        entry.payload_json,
        claim_owner="sess-" + "b" * 32,
    )
    assert client._release(impostor, "delivered", 1) is False
    assert _row(client, "forged-1", ["status", "claim_owner"]) == (
        "claimed",
        SESSION_LABEL,
    )
    # Only the exact supplied label releases; correlation metadata is not a
    # principal and the token remains the sole fence (doc §3, §8).
    assert client._release(entry, "delivered", 1) is True
    assert _row(client, "forged-1", ["status", "claim_owner"]) == ("delivered", None)


def test_replay_is_offline_no_network_no_live_db(client, claim_mod, monkeypatch, tmp_path):
    """The bridge replay must not open a socket or a DB outside tmp_path."""

    def _deny(*args, **kwargs):
        raise AssertionError("network access attempted during offline bridge replay")

    monkeypatch.setattr(claim_mod, "urlopen", _deny)
    assert client.api_url == ""
    assert Path(client.db_path).parent == tmp_path

    _seed(client, [{"outbox_id": "replay-1", "event_id": "evt-replay"}])
    entry = client._claim_next()
    assert entry is not None
    assert client._release(entry, "delivered", 1) is True
    assert _row(client, "replay-1", ["status"]) == ("delivered",)


def test_recovered_claim_fences_the_previous_owner(client, claim_mod):
    """A recovered row must fence out its previous owner's late release.

    Bridge replay contract (doc §2 step 5): when a flusher loses its lease,
    another flusher may recover and re-claim the row with a fresh token. The
    previous owner still holds an in-memory entry with the old token; a late
    release from it is a replay and must be refused. Hermetic: tmp_path SQLite,
    no network and no live DB.
    """
    stale_owner = "1" * 32
    _seed(
        client,
        [
            {
                "outbox_id": "recovered-1",
                "event_id": "evt-recovered",
                "status": "claimed",
                "claim_owner": stale_owner,
                "claimed_at": (datetime.now(UTC) - timedelta(seconds=200)).isoformat(),
            }
        ],
    )
    lost_entry = claim_mod.OutboxEntry(
        "recovered-1",
        "evt-recovered",
        "{}",
        status="claimed",
        created_at=datetime.now(UTC).isoformat(),
        claim_owner=stale_owner,
    )

    # A second flusher recovers the expired claim and mints a fresh token.
    recovered = client._claim_next()
    assert recovered is not None
    assert recovered.outbox_id == "recovered-1"
    fresh_token = recovered.claim_owner
    assert fresh_token != stale_owner
    assert fresh_token

    # The previous owner's late release is a replay: refused, row untouched.
    assert client._release(lost_entry, "delivered", 1) is False
    assert _row(client, "recovered-1", ["status", "claim_owner"]) == (
        "claimed",
        fresh_token,
    )

    # Only the recovering owner's token may release the row.
    assert client._release(recovered, "delivered", 1) is True
    assert _row(client, "recovered-1", ["status"]) == ("delivered",)
