import hashlib
import pytest

from assistx.exact_extraction_triage import classify_exact_extraction as classify

CALL = "In terminal, copy the exact second argument string of the single require call shown."
FINAL = ("In validate_snapshot, copy the exact string argument of the FINAL "
         "raise ValueError statement in this excerpt. Ignore any earlier raise statements.")
INTEGER = "Copy only the integer assigned to MAX_EXPORT_BYTES, preserving underscores."

@pytest.mark.parametrize("q,source,expected", [
    (CALL, '    require(a == b, "token mismatch")', "token mismatch"),
    (CALL, 'require(f("decoy"), "target")', "target"),
    (CALL, 'require(\n    x,\n    "target",\n)', "target"),
    (CALL.replace(" require ", " _require "), '_require(x, "target")', "target"),
    (FINAL, 'if a:\n    raise ValueError("first")\nif b:\n    raise ValueError("last")', "last"),
    (FINAL, 'raise ValueError("actual")\n# raise ValueError("decoy")', "actual"),
    (INTEGER, 'MAX_EXPORT_BYTES = 16_000_000\nOTHER = 2', "16_000_000"),
])
def test_supported(q, source, expected):
    got = classify(q, source)
    assert got.value == expected
    assert got.source_sha256 == hashlib.sha256(source.encode()).hexdigest()
    assert got.question_sha256 == hashlib.sha256(q.encode()).hexdigest()

@pytest.mark.parametrize("q,source", [
    (CALL, 'require(x, "a"); require(y, "b")'),
    (CALL, 'other.require(x, "a")'),
    (CALL, 'require(x, some_variable)'),
    (CALL, 'require(x, f"{secret}")'),
    (CALL, 'require(*x, "a")'),
    (CALL, 'require(x, "a", extra=True)'),
    (CALL, 'require(x, "a"'),
    (CALL, 'x = "require(x, \\"a\\")"'),
    (CALL, 'require(x, "a")\nprint("effect")'),
    (CALL, 'require(x, "")'),
    (CALL, 'require(x, "a\\n")'),
    (CALL, 'require(x, "a")\x00'),
    (CALL, ' ' * 17000),
    (CALL, 'require(x, "\ud800")'),
    (FINAL, 'raise ValueError("first")\nraise TypeError("last")'),
    (FINAL, 'raise ValueError("first")\nraise ValueError(v)'),
    (FINAL, 'raise ValueError("first")\nraise ValueError("last") from exc'),
    (FINAL, 'raise ValueError("first")\ndef nested():\n    raise ValueError("last")'),
    (FINAL, '        raise ValueError("a")\n    if x:\n        raise ValueError("b")'),
    (INTEGER, 'MAX_EXPORT_BYTES = 10\nMAX_EXPORT_BYTES += 1'),
    (INTEGER, 'MAX_EXPORT_BYTES = 10\nif x:\n    MAX_EXPORT_BYTES = 11'),
    (INTEGER, 'MAX_EXPORT_BYTES = 1 + 2'),
    (INTEGER, 'MAX_EXPORT_BYTES = 0x10'),
    (INTEGER, 'MAX_EXPORT_BYTES = True'),
    (INTEGER, 'MAX_EXPORT_BYTES = -1'),
    ("unrecognized", 'require(x, "a")'),
    (None, 'require(x, "a")'),
    (CALL, None),
])
def test_fail_closed(q, source):
    assert classify(q, source) is None

def test_never_evaluates_condition():
    assert classify(CALL, 'require(__import__("nonexistent"), "literal")').value == "literal"


@pytest.mark.parametrize("source", [
    'require(require(x, "inner"), "outer")',
    'require(check(require(x, "inner")), "outer")',
])
def test_single_call_rejects_nested_same_name(source):
    assert classify(CALL, source) is None
