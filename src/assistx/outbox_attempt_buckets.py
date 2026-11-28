"""Self-contained read-only attempt-count bucket contract (Plan R2 §4).

Additive only: imports nothing from and makes no changes to
``src/assistx/outbox_client.py``. Safe to import from a health probe.
"""
import os
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Optional

# Mirrors HEAD's runtime defaults so the classifier cap stays consistent.
MAX_RETRIES = int(os.environ.get("ASSISTX_OUTBOX_MAX_RETRIES", "10"))
STALE_READINESS_S = int(os.environ.get("ASSISTX_OUTBOX_STALE_S", "86400"))
STATUSES = ("pending", "failed", "claimed", "delivered", "dead")
ATTEMPT_BUCKETS = ("pending", "retry", "dead", "claimed", "delivered", "invalid")


def classify_outbox_attempt_count(
    status: Any, attempt_count: Any, max_retries: int = MAX_RETRIES
) -> str:
    """Pure (status, attempt_count) -> bucket; fail-closed on malformed input."""
    if status not in STATUSES:
        return "invalid"
    if isinstance(attempt_count, bool) or not isinstance(attempt_count, int):
        return "invalid"
    cap = int(max_retries)
    if cap < 0 or attempt_count < 0:
        return "invalid"
    if status == "dead" or attempt_count >= cap:
        return "dead"
    if status in ("claimed", "delivered"):
        return status
    if status == "pending" and attempt_count == 0:
        return "pending"
    if status in ("pending", "failed") and attempt_count > 0:
        return "retry"
    return "invalid"


def _parse_iso(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def read_queue_health(
    db_path: str,
    *,
    stale_after_s: Optional[int] = None,
    now: Optional[datetime] = None,
    read_only: bool = True,
    max_retries: Optional[int] = None,
) -> Dict[str, Any]:
    """Read-only depth/staleness snapshot with §4 attempt buckets."""
    now = now or datetime.now(timezone.utc)
    threshold = STALE_READINESS_S if stale_after_s is None else int(stale_after_s)
    cap = MAX_RETRIES if max_retries is None else int(max_retries)
    path = os.path.expanduser(db_path)
    health: Dict[str, Any] = {
        "db_path": path, "status": "absent", "ok": True,
        "reason": "outbox database not present", "stale_after_s": threshold,
        "total": 0, "attempt_buckets": {n: 0 for n in ATTEMPT_BUCKETS},
        "oldest_pending_at": None, "oldest_pending_age_s": None,
    }
    for status in STATUSES:
        health[status] = 0
    if not path or not os.path.exists(path):
        return health
    try:
        uri = f"file:{path}?mode=ro" if read_only else path
        conn = sqlite3.connect(uri, uri=read_only, timeout=5)
        try:
            rows = conn.execute("SELECT status, attempt_count FROM outbox").fetchall()
            oldest = conn.execute(
                "SELECT MIN(created_at) FROM outbox "
                "WHERE status IN ('pending', 'failed', 'claimed')"
            ).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        health.update(status="error", reason=f"outbox unreadable: {str(exc)[:200]}")
        return health
    for status, count in rows:
        health["attempt_buckets"][classify_outbox_attempt_count(status, count, cap)] += 1
        health["total"] += 1
        if status in STATUSES:
            health[status] += 1
    oldest_at = oldest[0] if oldest else None
    health["oldest_pending_at"] = oldest_at
    oldest_dt = _parse_iso(oldest_at)
    if oldest_dt is not None:
        age = max(0.0, (now - oldest_dt).total_seconds())
        health["oldest_pending_age_s"] = round(age, 3)
        if age > threshold:
            health.update(
                status="stale", ok=False,
                reason=f"oldest pending event is {age / 3600:.1f}h old "
                       f"(threshold {threshold / 3600:.1f}h)",
            )
            return health
    health["status"] = "ok"
    health.pop("reason", None)
    return health
