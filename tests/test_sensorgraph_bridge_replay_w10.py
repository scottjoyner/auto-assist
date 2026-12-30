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
  fenced out, and only the exact ``claim_owner`` token can release (§3, §8);
* an at-least-once replay of an ``event_id`` is dropped by ``enqueue()``, so a
  repeated x1-370 observation never mints a second claimable row (§2 step 5);
* that dedup spans the whole lifecycle: a replay arriving *after* the row was
  claimed and released is also dropped, so a completed event never resurrects a
  claimable row (§2 step 5);
* dedup is keyed on ``event_id`` alone -- two genuinely distinct observations
  with otherwise identical payloads both stay claimable (§2 step 5);
* a ``claim_owner`` token is bound to the exact row it was minted for -- a token
  from one event's claim cannot release a different event's row (§3, §8);
* a completed event is delivered exactly once: a late ``event_id`` replay, a
  repeat release, or a rival flusher/owner cannot produce a second POST (§2
  step 5, §3, §8).

Set ``ASSISTX_CLAIM_SRC`` to point at another reviewed copy of the claim
source; otherwise the pinned historical object is read via ``git show``. The
source check skips cleanly when neither is available.
"""

import json
import os
import sqlite3
import subprocess
import types
from datetime import datetime, timedelta, timezone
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
                        datetime.now(timezone.utc).isoformat(),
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
                "claimed_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=200)
                ).isoformat(),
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
                "claimed_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=5000)
                ).isoformat(),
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


def test_replayed_event_id_is_dropped_without_a_second_claimable_row(client):
    """An at-least-once replay must not mint a second claimable authority record.

    §2 step 5 of the bridge doc requires an at-least-once destination (e.g.
    ``event_id`` idempotency): the x1-370/outbox producer can deliver the same
    observation more than once. The reviewed ``enqueue()`` dedups on
    ``event_id`` under a write reservation, so a replay collapses onto the
    original row -- it neither inserts a second claimable row nor overwrites
    the first record's authority. A second claimant must find nothing.
    """
    first = client.enqueue({"event_id": "evt-x1370-dedup", "source": "x1-370", "seq": 1})
    replay = client.enqueue({"event_id": "evt-x1370-dedup", "source": "x1-370", "seq": 2})

    # The replay is dropped: it resolves to the very same outbox row and does
    # not overwrite the original payload (the replay's ``seq: 2`` is absent).
    assert replay.outbox_id == first.outbox_id
    with sqlite3.connect(client.db_path) as conn:
        rows = conn.execute(
            "SELECT outbox_id, payload_json, status, claim_owner FROM outbox WHERE event_id=?",
            ("evt-x1370-dedup",),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == first.outbox_id
    assert rows[0][1] == first.payload_json
    assert '"seq": 1' in rows[0][1]
    assert '"seq": 2' not in rows[0][1]
    assert rows[0][2] == "pending"
    assert rows[0][3] is None

    # One authority record => exactly one claim; no second row for a rival.
    entry = client._claim_next()
    assert entry is not None
    assert entry.outbox_id == first.outbox_id
    assert client._claim_next() is None


def test_distinct_event_ids_with_identical_payload_are_not_deduped(client):
    """Dedup is keyed on ``event_id``, never on the observation payload.

    §2 step 5 requires the destination to be at-least-once and idempotent *by
    event_id*. The complement of the replay guard matters just as much: two
    genuinely distinct x1-370 observations that happen to carry the same body
    (same ``source``/``seq``) must both be enqueued. A payload-hash dedup would
    silently drop the second event and leave a real observation unclaimable.
    The reviewed ``enqueue()`` dedups only on ``event_id`` under BEGIN IMMEDIATE,
    so each distinct id keeps its own authority row.
    """
    first = client.enqueue({"event_id": "evt-distinct-A", "source": "x1-370", "seq": 7})
    second = client.enqueue({"event_id": "evt-distinct-B", "source": "x1-370", "seq": 7})

    # The observation bodies are byte-for-byte identical once the correlation
    # id is removed -- only ``event_id`` differs between the two enqueues.
    payload_a = json.loads(first.payload_json)
    payload_b = json.loads(second.payload_json)
    assert payload_a != payload_b  # they differ in event_id
    payload_a.pop("event_id")
    payload_b.pop("event_id")
    assert payload_a == payload_b  # otherwise identical observations

    # Two distinct event_ids => two distinct rows, neither collapsed.
    assert second.outbox_id != first.outbox_id
    assert first.event_id == "evt-distinct-A"
    assert second.event_id == "evt-distinct-B"
    with sqlite3.connect(client.db_path) as conn:
        rows = conn.execute(
            "SELECT outbox_id, event_id, status, claim_owner FROM outbox "
            "WHERE event_id IN ('evt-distinct-A', 'evt-distinct-B')"
        ).fetchall()
    assert len(rows) == 2
    assert {r[1] for r in rows} == {"evt-distinct-A", "evt-distinct-B"}
    assert all(r[2] == "pending" and r[3] is None for r in rows)

    # Both authority records remain claimable; there is no phantom third row.
    claimed_ids = {client._claim_next().outbox_id for _ in range(2)}
    assert claimed_ids == {first.outbox_id, second.outbox_id}
    assert client._claim_next() is None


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


def test_quarantine_hold_survives_process_restart(client, claim_mod):
    """A quarantine hold persists across a simulated process restart.

    Simulate a crash/restart by discarding the in-memory client and opening a
    fresh ``OutboxClient`` on the same tmp_path SQLite file. The persisted row
    must remain quarantined, stay unclaimable even with its lease long expired,
    and an at-least-once replay of its ``event_id`` must resolve to the same
    single row -- never minting a second claimable authority record (doc §§1-2,
    §8). No network, no live DB: only the committed claim source and tmp_path.
    """
    held_id = "hold-restart-1"
    event_id = "evt-quarantine-restart"
    _seed(
        client,
        [
            {
                "outbox_id": held_id,
                "event_id": event_id,
                "status": "claimed",
                "claim_owner": QUARANTINE_LABEL,
                # Lease already expired: only the quarantine marker holds it.
                "claimed_at": (
                    datetime.now(timezone.utc) - timedelta(seconds=5000)
                ).isoformat(),
            }
        ],
    )
    assert _row(client, held_id, ["status", "claim_owner"]) == (
        "claimed",
        QUARANTINE_LABEL,
    )
    assert client._claim_next() is None

    # --- Simulated process restart: drop in-memory state, reopen same DB. ---
    db_path = client.db_path
    del client
    restarted = claim_mod.OutboxClient(
        db_path=db_path,
        api_url="",
        auto_flush=False,
    )
    # Default 90s lease: the held row's lease is ~5000s expired, so only the
    # quarantine marker can be keeping it from being recovered.

    # (1) The persisted row is still quarantined on disk after the restart.
    assert _row(restarted, held_id, ["status", "claim_owner"]) == (
        "claimed",
        QUARANTINE_LABEL,
    )
    health = restarted.queue_health()
    assert health["quarantined"] == 1
    assert health["claimable_pending"] == 0

    # (2) Still not claimable post-restart. A free control row proves the
    # restarted flusher can claim at all, so it is the hold -- not a dead
    # client or DB -- that makes it skip the quarantined row.
    _seed(restarted, [{"outbox_id": "free-restart-1", "event_id": "evt-free-restart"}])
    entry = restarted._claim_next()
    assert entry is not None
    assert entry.outbox_id == "free-restart-1"
    assert restarted._claim_next() is None
    assert _row(restarted, held_id, ["status", "claim_owner"]) == (
        "claimed",
        QUARANTINE_LABEL,
    )

    # (3) No duplicate: the at-least-once replay resolves to the persisted row,
    # not a second claimable row, even after the restart.
    replay = restarted.enqueue({"event_id": event_id, "source": "x1-370", "seq": 2})
    assert replay.outbox_id == held_id
    with sqlite3.connect(restarted.db_path) as conn:
        rows = conn.execute(
            "SELECT outbox_id, status, claim_owner FROM outbox WHERE event_id=?",
            (event_id,),
        ).fetchall()
    assert rows == [(held_id, "claimed", QUARANTINE_LABEL)]
    # The replayed/quarantined row is still unclaimable.
    assert restarted._claim_next() is None


def test_claim_token_is_bound_to_its_event_row(client, claim_mod):
    """A token minted for one event_id cannot claim a different event's row.

    §3/§8 make the per-claim ``claim_owner`` token the sole write fence. That
    fence is scoped to the *exact row* the token was minted for, not global: a
    flusher that legitimately holds event A must not be able to replay its token
    to mutate event B's row (a cross-row / confused-deputy token-reuse edge).
    The reviewed ``_release()`` guards on ``outbox_id`` AND ``claim_owner``
    together, so a token borrowed from another event is rejected and leaves the
    target row untouched. This complements the single-row wrong-token test:
    every wrong token there shares the target's ``outbox_id``; here the forged
    entry carries the *target's* outbox_id and event_id but a *foreign* token.
    """
    first = client.enqueue({"event_id": "evt-token-A", "source": "x1-370", "seq": 1})
    second = client.enqueue({"event_id": "evt-token-B", "source": "x1-370", "seq": 2})
    assert first.event_id != second.event_id
    assert first.outbox_id != second.outbox_id

    # Claim both rows; map by outbox_id so ordering of the oldest-first claim
    # (equal created_at timestamps) cannot make the assertions order-dependent.
    claimed = {}
    for _ in range(2):
        entry = client._claim_next()
        assert entry is not None
        claimed[entry.outbox_id] = entry
    assert set(claimed) == {first.outbox_id, second.outbox_id}
    entry_a = claimed[first.outbox_id]
    entry_b = claimed[second.outbox_id]
    token_a, token_b = entry_a.claim_owner, entry_b.claim_owner
    assert token_a != token_b

    def _forged(target, token):
        """An OutboxEntry naming target's row but presenting a borrowed token."""
        forged = claim_mod.OutboxEntry(
            target.outbox_id,
            target.event_id,
            target.payload_json,
            target.attempt_count,
            target.last_attempt_at,
            "claimed",
            target.created_at,
        )
        forged.claim_owner = token
        return forged

    # A's token cannot release B's row, and B's token cannot release A's row,
    # even though each forged entry names the correct target row/event.
    assert client._release(_forged(second, token_a), "delivered", 1) is False
    assert client._release(_forged(first, token_b), "delivered", 1) is False

    # Neither cross-row attempt touched either row: both remain claimed under
    # their own token, with no status/attempt_count/claim_owner mutation.
    assert _row(client, first.outbox_id, ["status", "claim_owner", "attempt_count"]) == (
        "claimed",
        token_a,
        0,
    )
    assert _row(client, second.outbox_id, ["status", "claim_owner", "attempt_count"]) == (
        "claimed",
        token_b,
        0,
    )

    # Each row still yields only to the token it was minted with.
    assert client._release(entry_a, "delivered", 1) is True
    assert client._release(entry_b, "delivered", 1) is True
    assert _row(client, first.outbox_id, ["status", "claim_owner"]) == ("delivered", None)
    assert _row(client, second.outbox_id, ["status", "claim_owner"]) == ("delivered", None)


def test_replay_after_release_does_not_recreate_a_claimable_row(client):
    """An event_id replay after completion must not resurrect a claimable row.

    §2 step 5 requires the at-least-once destination to dedup by ``event_id``
    over the row's *whole* lifecycle, not just while it is pending. A producer
    can re-emit an observation after the original was delivered (a delayed
    x1-370 retry arriving post-ack). If ``enqueue()`` only deduped against
    pending/failed/claimed rows, that replay would INSERT a fresh pending row
    and hand a rival flusher a second claimable authority record for an event
    that was already completed.

    The reviewed ``enqueue()`` looks up ``event_id`` across
    pending/failed/claimed/delivered under BEGIN IMMEDIATE and returns the
    original delivered row, so no new authority record is minted and nothing
    is left for ``_claim_next()`` to pick up.
    """
    event_id = "evt-replay-after-release"
    first = client.enqueue({"event_id": event_id, "source": "x1-370", "seq": 1})

    # Take the one claimable row and complete it through the sole release fence.
    entry = client._claim_next()
    assert entry is not None
    assert entry.outbox_id == first.outbox_id
    assert client._release(entry, "delivered", 1) is True
    assert _row(client, first.outbox_id, ["status", "claim_owner"]) == (
        "delivered",
        None,
    )
    assert client._claim_next() is None

    # A late replay (different seq, same event_id) arrives after completion.
    replay = client.enqueue({"event_id": event_id, "source": "x1-370", "seq": 2})

    # It resolves to the original delivered row: no new entry, no payload and
    # no status rewrite. The late ``seq: 2`` never overwrites the first-seen
    # ``seq: 1`` authority record.
    assert replay.outbox_id == first.outbox_id
    assert replay.status == "delivered"
    assert replay.claim_owner is None
    with sqlite3.connect(client.db_path) as conn:
        rows = conn.execute(
            "SELECT outbox_id, event_id, payload_json, status, claim_owner "
            "FROM outbox WHERE event_id=?",
            (event_id,),
        ).fetchall()
    assert len(rows) == 1
    assert rows[0][0] == first.outbox_id
    assert rows[0][1] == event_id
    assert '"seq": 1' in rows[0][2]
    assert '"seq": 2' not in rows[0][2]
    assert rows[0][3:] == ("delivered", None)

    # The decisive edge: the replay did not recreate a claimable authority
    # record. Nothing is left to claim, and no rival can get a second row.
    assert client._claim_next() is None
    with sqlite3.connect(client.db_path) as conn:
        claimable = conn.execute(
            "SELECT COUNT(*) FROM outbox WHERE status IN ('pending', 'failed')"
        ).fetchone()[0]
    assert claimable == 0


def test_completed_event_is_delivered_exactly_once(claim_mod, monkeypatch, tmp_path):
    """A released event must never produce a second delivery notification.

    §2 step 5 and §3/§8 require the claim protocol to make delivery
    at-least-once *without* a concurrent double send: a row is claimed, POSTed
    once, then released as ``delivered``. The remaining edge this pins is the
    full flush path, not just ``_release()``'s return value (which an existing
    test already covers): even after the row completes, a late ``event_id``
    replay, a repeated flush, and a rival flusher with a different session
    owner must all find nothing claimable, so the POST happens exactly once.

    The destination is mocked (``_deliver`` is replaced, so no socket is
    opened); SQLite lives entirely under ``tmp_path`` and the reviewed claim
    source is loaded from committed history. Fully offline.
    """
    notifications = []

    def _fake_deliver(self, entry):
        notifications.append((entry.outbox_id, entry.event_id))
        return True

    monkeypatch.setattr(claim_mod.OutboxClient, "_deliver", _fake_deliver)
    flusher = claim_mod.OutboxClient(
        db_path=str(tmp_path / "exactly-once.sqlite"),
        api_url="http://assistx.invalid",
        auto_flush=False,
    )
    event_id = "evt-delivered-once"
    first = flusher.enqueue({"event_id": event_id, "source": "x1-370", "seq": 1})

    # The first flush claims, POSTs once, and releases the row as delivered.
    assert flusher.flush() == 1
    assert notifications == [(first.outbox_id, event_id)]
    assert _row(flusher, first.outbox_id, ["status", "claim_owner", "attempt_count"]) == (
        "delivered",
        None,
        1,
    )

    # A second flush finds nothing deliverable: no double notification.
    assert flusher.flush() == 0
    assert notifications == [(first.outbox_id, event_id)]

    # A late replay (different seq, same event_id) resolves to the completed
    # row; it neither mints a new claimable row nor triggers a second POST.
    replay = flusher.enqueue({"event_id": event_id, "source": "x1-370", "seq": 2})
    assert replay.outbox_id == first.outbox_id
    assert flusher.flush() == 0
    assert notifications == [(first.outbox_id, event_id)]

    # A rival flusher on the same DB with a different, valid session owner
    # cannot re-claim the delivered row for a second notification either.
    rival = claim_mod.OutboxClient(
        db_path=flusher.db_path,
        api_url="http://assistx.invalid",
        auto_flush=False,
    )
    assert rival._claim_next(owner="sess-" + "c" * 32) is None
    assert rival.flush() == 0
    assert notifications == [(first.outbox_id, event_id)]
    assert _row(rival, first.outbox_id, ["status", "claim_owner"]) == ("delivered", None)

