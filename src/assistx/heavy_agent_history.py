"""Private local model outcome history; descriptive, never a runtime grant.

Only trusted inference/verification adapters may write observations. Store
identities and bounded metrics, not prompts, responses, commands or credentials.
Profile identity must fingerprint the exact model artifact and runtime settings.
"""
from dataclasses import dataclass
from pathlib import Path
import os
import re
import sqlite3
import time

DIGEST = re.compile(r"[0-9a-f]{64}")
ID = re.compile(r"[a-zA-Z0-9_.:/-]{1,160}")
OUTCOMES = {
    "proposal": {"accepted","invalid_json","invalid_schema","unapproved_action","incomplete_generation"},
    "task": {"verified","rejected","unverified"},
    "infrastructure": {"transport_unresolved","receipt_untrusted","deadline","unavailable"},
}

@dataclass(frozen=True)
class Event:
    event_id: str
    profile_sha256: str
    task_class: str
    phase: str
    outcome: str
    tokens: int
    elapsed_ms: int
    observed_at_ms: int

class History:
    def __init__(self, directory):
        directory=Path(directory)
        if not directory.is_absolute() or directory.is_symlink():
            raise ValueError("private absolute directory required")
        st=directory.stat()
        if not directory.is_dir() or st.st_uid!=os.geteuid() or st.st_mode&0o077:
            raise ValueError("unsafe history directory")
        path=directory/"model-history.sqlite3"
        if path.is_symlink():
            raise ValueError("unsafe history path")
        self.db=sqlite3.connect(path,timeout=5,isolation_level=None)
        try:
            self.db.execute("PRAGMA synchronous=FULL")
            self.db.execute("""CREATE TABLE IF NOT EXISTS events (
                event_id TEXT PRIMARY KEY, profile_sha256 TEXT NOT NULL,
                task_class TEXT NOT NULL, phase TEXT NOT NULL,
                outcome TEXT NOT NULL, tokens INTEGER NOT NULL,
                elapsed_ms INTEGER NOT NULL, observed_at_ms INTEGER NOT NULL)""")
            self.db.execute("""CREATE INDEX IF NOT EXISTS events_profile
                ON events(profile_sha256,task_class,observed_at_ms)""")
        except BaseException:
            self.db.close()
            raise

    def record(self,e,*,now_ms=None):
        now=int(time.time()*1000) if now_ms is None else now_ms
        if (not isinstance(e,Event) or not isinstance(e.event_id,str)
            or not ID.fullmatch(e.event_id) or not isinstance(e.profile_sha256,str)
            or not DIGEST.fullmatch(e.profile_sha256)
            or not isinstance(e.task_class,str) or not ID.fullmatch(e.task_class)
            or e.phase not in OUTCOMES or e.outcome not in OUTCOMES[e.phase]
            or type(e.tokens) is not int or not 0<=e.tokens<=4_194_304
            or (e.phase!="infrastructure" and e.tokens==0)
            or type(e.elapsed_ms) is not int or not 0<=e.elapsed_ms<=86_400_000
            or type(e.observed_at_ms) is not int or not 0<=now-e.observed_at_ms<=86400000):
            raise ValueError("invalid history event")
        # Duplicate receipt IDs are never counted twice, even across restarts.
        self.db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?)",
            (e.event_id,e.profile_sha256,e.task_class,e.phase,e.outcome,e.tokens,
             e.elapsed_ms,e.observed_at_ms))

    def summary(self,profile_sha256,task_class,*,window_ms=604800000,now_ms=None):
        now=int(time.time()*1000) if now_ms is None else now_ms
        if (not isinstance(profile_sha256,str) or not DIGEST.fullmatch(profile_sha256)
            or not isinstance(task_class,str) or not ID.fullmatch(task_class)
            or type(window_ms) is not int or not 1<=window_ms<=2592000000):
            raise ValueError("invalid history query")
        rows=self.db.execute("""SELECT phase,outcome,COUNT(*),SUM(tokens),SUM(elapsed_ms)
            FROM events WHERE profile_sha256=? AND task_class=? AND observed_at_ms BETWEEN ? AND ?
            GROUP BY phase,outcome""",(profile_sha256,task_class,now-window_ms,now)).fetchall()
        counts={p:{} for p in OUTCOMES}
        task_tokens=task_ms=0
        for phase,outcome,count,tokens,elapsed in rows:
            counts[phase][outcome]=count
            if phase=="task":
                task_tokens+=tokens
                task_ms+=elapsed
        proposals=sum(counts["proposal"].values())
        tasks=sum(counts["task"].values())
        verified=counts["task"].get("verified",0)
        return {"profile_sha256":profile_sha256,"task_class":task_class,
            "counts":counts,"proposal_samples":proposals,"task_samples":tasks,
            "proposal_acceptance":counts["proposal"].get("accepted",0)/proposals if proposals else None,
            "task_verification_rate":verified/tasks if tasks else None,
            "task_tokens_per_verified":task_tokens/verified if verified else None,
            "summed_task_seconds_per_verified":task_ms/1000/verified if verified else None,
            "infrastructure_failures":sum(counts["infrastructure"].values()),
            "admission_granted":False}

    def close(self):self.db.close()
    def __enter__(self):return self
    def __exit__(self,*args):self.close()

def route_order(qualified,history,task_class,*,minimum_samples=20,now_ms=None):
    """Reorder already qualified profile hashes, never add or qualify a profile.

    Preserve initial ordering unless every candidate has adequate comparable
    independently verified task samples. Proposal validity is not task accuracy.
    """
    qualified=tuple(qualified)
    if (not qualified or len(set(qualified))!=len(qualified)
        or type(minimum_samples) is not int or not 20<=minimum_samples<=10000):
        raise ValueError("invalid routing sample floor")
    reports=[history.summary(p,task_class,now_ms=now_ms) for p in qualified]
    if any(r["task_samples"]<minimum_samples for r in reports):
        return qualified
    return tuple(r["profile_sha256"] for r in sorted(reports,key=lambda r:(
        -r["task_verification_rate"],
        r["task_tokens_per_verified"] if r["task_tokens_per_verified"] is not None else float("inf"),
        qualified.index(r["profile_sha256"]))))
