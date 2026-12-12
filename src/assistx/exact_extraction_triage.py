"""Conservative syntax-only review classification, with no execution authority.

A result is a deterministic candidate, not a provider completion. Callers must
retain its separate provenance and must not manufacture inference usage.
"""
from __future__ import annotations

import ast
import hashlib
import re
import textwrap
from dataclasses import dataclass

_MAX_SOURCE = 16_384
_CALL = re.compile(
    r"In [A-Za-z_][A-Za-z0-9_]*, copy the exact second argument string of the single "
    r"(_?require) call shown\."
)
_FINAL = re.compile(
    r"In [A-Za-z_][A-Za-z0-9_]*, copy the exact string argument of the FINAL "
    r"raise ValueError statement in this excerpt\. Ignore any earlier raise statements\."
)
_INTEGER = "Copy only the integer assigned to MAX_EXPORT_BYTES, preserving underscores."


@dataclass(frozen=True)
class SyntaxCandidate:
    value: str
    source_sha256: str
    question_sha256: str
    method: str


def classify_exact_extraction(question: str, source: str) -> SyntaxCandidate | None:
    """Return a candidate only for a recognized question and parseable excerpt.

    Never accepts an oracle, evaluates code, changes a queue, or issues a model call.
    Ambiguous, incomplete and out-of-scope input is deferred to the normal review.
    """
    if type(question) is not str or type(source) is not str:
        return None
    if not 0 < len(source) <= _MAX_SOURCE or not 0 < len(question) <= 512:
        return None
    if "\x00" in source or "\x00" in question:
        return None
    call = _CALL.fullmatch(question)
    final = _FINAL.fullmatch(question)
    if not (call or final or question == _INTEGER):
        return None
    try:
        qbytes, sbytes = question.encode("utf-8"), source.encode("utf-8")
        if len(sbytes) > _MAX_SOURCE:
            return None
        cleaned = textwrap.dedent(source)
        tree = ast.parse(cleaned)
    except (SyntaxError, ValueError, UnicodeError, RecursionError):
        return None

    def string(node):
        if isinstance(node, ast.Constant) and type(node.value) is str:
            return node.value
        return None

    value = None
    if call:
        if len(tree.body) != 1 or not isinstance(tree.body[0], ast.Expr):
            return None
        node = tree.body[0].value
        matching_calls = [n for n in ast.walk(tree)
                          if isinstance(n, ast.Call)
                          and isinstance(n.func, ast.Name)
                          and n.func.id == call[1]]
        if len(matching_calls) != 1:
            return None
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == call[1] and len(node.args) == 2
                and not node.keywords and not isinstance(node.args[0], ast.Starred)):
            value = string(node.args[1])
        method = "single-call-second-literal"
    elif final:
        # Ignore text and comments, not real statements. Exclude nested scopes
        # so a lexically last raise cannot silently refer to another function.
        nodes = list(ast.walk(tree))
        if any(isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef,
                             ast.Lambda)) for n in nodes):
            return None
        raises = sorted((n for n in nodes if isinstance(n, ast.Raise)),
                        key=lambda n: (n.lineno, n.col_offset))
        if not raises:
            return None
        node = raises[-1].exc
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "ValueError" and len(node.args) == 1
                and not node.keywords and raises[-1].cause is None):
            value = string(node.args[0])
        method = "final-valueerror-literal"
    else:
        # Require a direct top-level assignment and reject competing writes,
        # including augmented assignments, loop targets and deletion.
        writes = [n for n in ast.walk(tree) if isinstance(n, ast.Name)
                  and n.id == "MAX_EXPORT_BYTES"
                  and isinstance(n.ctx, (ast.Store, ast.Del))]
        assigns = [n for n in tree.body if isinstance(n, ast.Assign)
                   and len(n.targets) == 1 and isinstance(n.targets[0], ast.Name)
                   and n.targets[0].id == "MAX_EXPORT_BYTES"]
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for a in node.names:
                    bound = a.asname if a.asname else a.name.split('.')[0]
                    if bound == "MAX_EXPORT_BYTES":
                        return None
                    if isinstance(node, ast.ImportFrom) and a.name == "*":
                        return None
            elif isinstance(node, ast.MatchMapping):
                if node.rest == "MAX_EXPORT_BYTES":
                    return None
            elif isinstance(node, ast.MatchStar) and node.name == "MAX_EXPORT_BYTES":
                return None
            elif isinstance(node, ast.MatchAs) and node.name == "MAX_EXPORT_BYTES":
                return None
            elif isinstance(node, ast.ExceptHandler) and node.name == "MAX_EXPORT_BYTES":
                return None
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name == "MAX_EXPORT_BYTES":
                    return None
        if len(writes) != 1 or len(assigns) != 1:
            return None
        node = assigns[0].value
        if isinstance(node, ast.Constant) and type(node.value) is int:
            lexeme = ast.get_source_segment(cleaned, node)
            if lexeme is not None and re.fullmatch(r"[0-9]+(?:_[0-9]+)*", lexeme):
                value = lexeme
        method = "integer-source-lexeme"
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeError:
            return None
    if not isinstance(value, str) or not 0 < len(value) <= 512 or any(ord(c) < 32 for c in value):
        return None
    return SyntaxCandidate(value, hashlib.sha256(sbytes).hexdigest(),
                           hashlib.sha256(qbytes).hexdigest(), method)
