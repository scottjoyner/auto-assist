"""Read-only Git acceptance observations for an owner-pinned local repository.

No model-supplied paths, commands, revisions, or acceptance criteria. This
adapter proves source identity and change scope, not compilation or runtime
success. A separate trusted build executor must supply exact-head test evidence.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
import time
from uuid import uuid4

from .heavy_agent_task_contract import Observation

SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")

@dataclass(frozen=True)
class GitPin:
    root: Path
    target: str
    base: str
    head: str
    allowed_paths: tuple[str, ...]

    def __post_init__(self):
        if (not isinstance(self.root, Path) or not self.root.is_absolute()
            or not isinstance(self.target,str) or not self.target
            or not all(isinstance(s,str) and SHA.fullmatch(s) for s in (self.base,self.head))
            or not isinstance(self.allowed_paths,tuple) or not self.allowed_paths
            or len(set(self.allowed_paths))!=len(self.allowed_paths)
            or any(not isinstance(p,str) or not p or p.startswith("/")
                   or any(part in {"",".",".."} for part in p.split("/"))
                   or any(ord(c)<32 for c in p) for p in self.allowed_paths)):
            raise ValueError("invalid git pin")

def inspect(pin, deadline):
    """Observe exact head, tree, clean worktree and changed-path scope."""
    env={k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_OPTIONAL_LOCKS":"0","GIT_CONFIG_NOSYSTEM":"1",
                "GIT_CONFIG_GLOBAL":"/dev/null","LC_ALL":"C","GIT_TERMINAL_PROMPT":"0"})
    def git(*args):
        remaining=deadline-time.monotonic()
        if remaining<=0: raise TimeoutError("acceptance deadline")
        return subprocess.check_output(
            ["/usr/bin/git","--no-optional-locks","-c","core.fsmonitor=false",
             "-c","core.untrackedCache=false","-C",str(pin.root),*args],
            env=env,stderr=subprocess.DEVNULL,timeout=min(remaining,15))
    root=Path(os.fsdecode(git("rev-parse","--show-toplevel").rstrip(b"\n")))
    if root.resolve()!=pin.root.resolve(): raise ValueError("repository root mismatch")
    def state():
        head=git("rev-parse","--verify","HEAD^{commit}").decode().strip()
        dirty=git("status","--porcelain=v1","-z","--untracked-files=all",
                  "--ignore-submodules=none")
        return head,dirty
    before=state()
    if before[0]!=pin.head: raise ValueError("exact head mismatch")
    git("merge-base","--is-ancestor",pin.base,pin.head)
    tree=git("rev-parse","--verify",pin.head+"^{tree}").decode().strip()
    changed=tuple(sorted(os.fsdecode(p) for p in git("diff","--no-ext-diff","--no-textconv",
        "--name-only","-z","--no-renames",pin.base,pin.head,"--").split(b"\0") if p))
    after=state()
    if after!=before: raise ValueError("repository changed during inspection")
    return {"git.head":pin.head,"git.tree":tree,"git.clean":"clean" if not after[1] else "dirty",
            "git.scope":"within_scope" if changed and set(changed)<=set(pin.allowed_paths)
                        else "outside_scope" if changed else "no_changes",
            "changed_paths":changed}

def observe(contract,pin,deadline):
    """Only the four explicit source checks are supported. No effect audit."""
    values=inspect(pin,deadline)
    supported={"git.head","git.tree","git.clean","git.scope"}
    now=int(time.time()*1000)
    observations=[]
    for r in contract.requirements:
        if r.kind!="read" or r.target!=pin.target or r.check_id not in supported:
            continue
        actual=values[r.check_id]
        observations.append(Observation(contract.fingerprint,r.requirement_id,r.target,
            r.check_id,"git-"+uuid4().hex,now,"pass" if actual==r.expected else "fail",actual))
    return observations,None
