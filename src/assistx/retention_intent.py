"""Explicitly pinned non-genesis append intent and lost-acknowledgement recovery.

No mutable cursor or automatic authority. The caller must retain and authorize
the exact intent and source snapshot independently of the native journal.
"""
import argparse
import json
from pathlib import Path

from retention_collector import CAP, digest, is_pin, pinned, require
from retention_pending import audit, object_bytes
from retention_snapshot import plan, encode
from retention_append import advance

MAX_INTENT = 4096


def derive(root, snapshot, scope, identity, previous_snapshot, previous_head):
    """Prepare exact successor commitment without writing or authorizing it."""
    require(all(is_pin(x) for x in (*scope, previous_snapshot, previous_head)), "scope and prior pins")
    require(len(identity)==2 and all(type(x) is int and x>=0 for x in identity), "local file identity")
    root=Path(root)
    _, old=object_bytes(root,previous_snapshot,CAP)
    _, raw=object_bytes(root,snapshot,CAP)
    _, old_claim=object_bytes(root,previous_head,2048)
    end=json.loads(old_claim)["end"]
    require(type(end) is int and 0<end<len(raw) and end<=len(old), "next source range")
    require(raw[:end]==old[:end], "accepted prefix mismatch")
    prior,_=plan(old[:end],*scope)
    steps,_=plan(raw,*scope)
    index=len(prior)
    require(digest(prior[-1][0])==previous_head and index<len(steps)
            and digest(steps[index-1][0])==previous_head, "prior commitment mismatch")
    successor=digest(steps[index][0])
    return encode(dict(schema="retention-append-intent.v1",scope=list(scope),
        identity=list(identity),previous_snapshot=previous_snapshot,previous_head=previous_head,
        snapshot=snapshot,successor=successor))


def execute(binary,journal,source,root,intent_path,intent_pin):
    """Recover only exact approved successor, or execute from exact prior.

    After commit, source may have grown or disappeared: recovery reads retained
    custody only, and does not authorize any additional source advancement.
    """
    root=Path(root)
    require(root.is_dir() and not root.is_symlink(),"private custody root")
    raw=pinned(intent_path,intent_pin,MAX_INTENT)
    i=json.loads(raw)
    require(isinstance(i,dict) and set(i)=={"schema","scope","identity","previous_snapshot",
            "previous_head","snapshot","successor"} and i["schema"]=="retention-append-intent.v1","intent schema")
    scope=tuple(i["scope"]);identity=tuple(i["identity"])
    require(len(scope)==3 and is_pin(i["successor"]),"intent scope or successor")
    expected=derive(root,i["snapshot"],scope,identity,i["previous_snapshot"],i["previous_head"])
    require(raw==expected,"intent exact successor mismatch")
    # Probe exact successor without mutation. Any failure still requires the
    # independently pinned previous head to pass a complete audit before writes.
    try:
        view=audit(binary,journal,root,i["snapshot"],*scope,i["successor"])
    except (ValueError,RuntimeError,OSError):
        audit(binary,journal,root,i["previous_snapshot"],*scope,i["previous_head"])
    else:
        return dict(status="RECOVERED_COMMITTED",intent_sha256=intent_pin,
                    accepted_head=i["successor"],accepted_snapshot=i["snapshot"],
                    view=view,execution_authorized=False)
    r=advance(binary,journal,source,root,identity,scope,i["snapshot"],
              i["previous_snapshot"],i["previous_head"])
    require(r["status"]=="ADVANCED" and r["accepted_head"]==i["successor"],"unexpected successor")
    return dict(status="ADVANCED",intent_sha256=intent_pin,accepted_head=i["successor"],
                accepted_snapshot=i["snapshot"],view=r["view"],execution_authorized=False)


def main():
    p=argparse.ArgumentParser(description=__doc__)
    for k in ("binary","journal","source","custody","intent","intent-pin"):
        p.add_argument("--"+k,required=True)
    a=p.parse_args()
    print(json.dumps(execute(a.binary,a.journal,a.source,a.custody,a.intent,a.intent_pin),sort_keys=True))


if __name__=="__main__":
    main()
