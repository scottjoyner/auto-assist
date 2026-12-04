"""Bounded lexical retrieval of operator-reviewed committed document passages.

No checkout changes, graph writes, filesystem search, NAS traversal, or
model-supplied file paths. The corpus and exact revision are server-owned.
The renderer quotes recorded evidence, not current operational truth.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from .lfm3_agent_canary import ToolUnavailable

_INTENT = re.compile(r"\s*search (?:fleet |sensorgraph |nas )?knowledge for (.{1,240})\s*", re.I)
_TOKEN = re.compile(r"[\w-]{3,40}", re.UNICODE)
_STOP = {"the","and","for","what","about","with","from","are","does","how","was"}

def knowledge_topic(query):
    m = _INTENT.fullmatch(query)
    return m.group(1).strip() if m and m.group(1).strip() else None

@dataclass(frozen=True)
class Passage:
    path: str
    first: int
    last: int

    def __post_init__(self):
        if (not re.fullmatch(r"[A-Za-z0-9_./-]+\.md",self.path)
            or self.path.startswith("/") or ".." in self.path.split("/")
            or not 1 <= self.first <= self.last <= 10000
            or self.last-self.first > 16):
            raise ValueError("invalid reviewed passage")

class CommittedKnowledge:
    def __init__(self, repo, revision, passages):
        self.repo = Path(repo)
        self.revision = revision
        self.passages = tuple(passages)
        if (not self.repo.is_absolute() or not re.fullmatch(r"[0-9a-f]{40}", revision)
            or not 1 <= len(self.passages) <= 24
            or len({p.path for p in self.passages}) > 6):
            raise ValueError("invalid reviewed corpus")

    def _git(self,*args):
        # Do not inherit alternate object directories or Git configuration overrides.
        env = {k:v for k,v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_NO_REPLACE_OBJECTS="1",GIT_OPTIONAL_LOCKS="0",GIT_TERMINAL_PROMPT="0",
                   GIT_CONFIG_NOSYSTEM="1",GIT_CONFIG_GLOBAL="/dev/null",GIT_NO_LAZY_FETCH="1")
        try:
            return subprocess.check_output(["/usr/bin/git","-C",str(self.repo),*args],
                                           timeout=3,stderr=subprocess.DEVNULL,env=env)
        except subprocess.TimeoutExpired as exc:
            raise ToolUnavailable("timeout") from exc
        except (OSError,subprocess.CalledProcessError) as exc:
            raise ToolUnavailable("transport") from exc

    def _read(self,path):
        ref=self.revision+":"+path
        if self._git("cat-file","-t",self.revision).strip()!=b"commit":
            raise ToolUnavailable("invalid_response")
        entry=self._git("ls-tree",self.revision,"--",path).decode("utf-8").strip()
        if not entry.startswith(("100644 blob ","100755 blob ")) or entry.split("\t")[-1]!=path:
            raise ToolUnavailable("invalid_response")
        if int(self._git("cat-file","-s",ref))>65536:
            raise ToolUnavailable("invalid_response")
        raw=self._git("cat-file","blob",ref)
        if len(raw)>65536:
            raise ToolUnavailable("invalid_response")
        return raw.decode("utf-8",errors="strict").splitlines()

    def search(self,args):
        topic=knowledge_topic(args.get("task",""))
        if topic is None:
            raise ToolUnavailable("invalid_response")
        terms={x for x in _TOKEN.findall(topic.casefold()) if x not in _STOP}
        if not terms or len(terms)>12:
            raise ToolUnavailable("invalid_response")
        cache={}; found=[]
        for p in self.passages:
            if p.path not in cache:
                cache[p.path]=self._read(p.path)
            lines=cache[p.path]
            if len(lines)<p.last:
                raise ToolUnavailable("invalid_response")
            excerpt="\n".join(lines[p.first-1:p.last])
            if len(excerpt)>1200 or any(ord(c)<32 and c not in "\n\t" for c in excerpt):
                raise ToolUnavailable("invalid_response")
            words=set(_TOKEN.findall(excerpt.casefold()))
            score=len(terms & words)
            if score:
                found.append((score,p.path,p.first,p.last,excerpt))
        found.sort(key=lambda x:(-x[0],x[1],x[2]))
        return {"revision":self.revision,"searched_passages":len(self.passages),
                "matches":[{"path":p,"first":a,"last":b,"text":s} for _,p,a,b,s in found[:3]]}

def render_knowledge(observations, _required):
    evidence=next((x.get("data") for x in observations if x.get("action")=="knowledge_search" and x.get("status")=="ok"),None)
    if evidence is None:
        return "The reviewed knowledge snapshot is unavailable. No search result can be established.",True
    matches=evidence["matches"]
    if not matches:
        return ("No matching passage was found in the configured knowledge snapshot. This does not establish that the wider fleet corpus has no relevant information. Revision: " + evidence["revision"] + "."),False
    blocks=["## Recorded fleet knowledge",
            "These are excerpts from a pinned committed snapshot, not live measurements or execution instructions."]
    for m in matches:
        # Plain-text quotation; escape source markup to avoid active links/images.
        escaped=re.sub(r"([\\`*_{}\[\]()<>!#|])",r"\\\1",m["text"])
        blocks.append(f"**Source:** {m['path']} · lines {m['first']}–{m['last']}\n\n"+ "\n".join("> "+line for line in escaped.splitlines()))
    blocks.append("Revision: `"+evidence["revision"]+"`")
    return "\n\n".join(blocks),False
