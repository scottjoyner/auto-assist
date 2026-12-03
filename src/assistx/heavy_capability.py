"""Installer-defined capability labels; hints never grant runtime authority."""
import re
from dataclasses import dataclass

_LABEL=re.compile(r'[a-z][a-z0-9_-]{0,31}\Z')

def labels(value):
    if not isinstance(value,(list,tuple,set,frozenset)) or len(value)>16 or any(not isinstance(x,str) or not _LABEL.fullmatch(x) for x in value) or len(set(value))!=len(value):raise ValueError('invalid capability labels')
    return tuple(sorted(value))

@dataclass(frozen=True)
class WorkerCapabilities:
    labels: tuple
    context_tokens: int
    def __post_init__(self):
        object.__setattr__(self,'labels',labels(self.labels))
        if type(self.context_tokens) is not int or not 1024<=self.context_tokens<=1048576:raise ValueError('invalid worker context')
