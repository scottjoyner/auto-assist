"""Pin the AssistX decision-receipt *wire contract* by reading source as text.

Rationale (also recorded in ``docs/RECEIPT_SCHEMA Wire_Contract_20261128.md``):

The AssistX integration-acceptance note
(``docs/INTEGRATION_ACCEPTANCE_20261128.md``, blocker 4c) flags a Pydantic
``UserWarning``: the ``schema`` field of ``DecisionReceipt`` shadows
``pydantic.BaseModel.schema``.  Renaming that field would silently change the
JSON key emitted on the wire, so this slice deliberately does **not** rename,
suppress the warning, or touch any configuration.  Instead this hermetic test
locks the contract as it stands at the pinned head: the exact lines that define
``RECEIPT_SCHEMA`` and the ``DecisionReceipt.schema`` field are read from disk
as plain text (no application module is imported) and compared byte-for-byte
with the values captured at head ``5d707460``.

If someone later changes the wire key, the constant value, or the field
definition (e.g. to silence the warning by renaming), this test fails with an
explicit diff naming the expected and observed source lines.  Runtime warning
behaviour is intentionally out of scope (NO_DATA); no ``pytest.warns`` /
``filterwarnings`` suppression is used here.
"""

from __future__ import annotations

from pathlib import Path

# Captured verbatim from src/assistx/system_one_receipt.py at head 5d707460.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_RECEIPT_SOURCE = _REPO_ROOT / "src" / "assistx" / "system_one_receipt.py"

_EXPECTED_CONSTANT_LINE = 'RECEIPT_SCHEMA = "system-one-decision-receipt-v1"'
_EXPECTED_CONSTANT_VALUE = "system-one-decision-receipt-v1"
_EXPECTED_MODEL_LINE = "class DecisionReceipt(_ExactModel):"
_EXPECTED_FIELD_LINE = '    schema: Literal["system-one-decision-receipt-v1"] = RECEIPT_SCHEMA'
_EXPECTED_JSON_FIELD_NAME = "schema"


def _receipt_lines() -> list[str]:
    """Read the receipt module as text only; never import application code."""
    assert _RECEIPT_SOURCE.is_file(), (
        "Receipt source file is missing; cannot pin the wire contract: "
        f"{_RECEIPT_SOURCE}"
    )
    return _RECEIPT_SOURCE.read_text(encoding="utf-8").splitlines()


def _find_unique(lines: list[str], predicate, description: str) -> tuple[int, str]:
    hits = [(i, line) for i, line in enumerate(lines, start=1) if predicate(line)]
    assert len(hits) == 1, (
        f"Expected exactly one {description} line in {_RECEIPT_SOURCE}, "
        f"found {len(hits)}: {hits!r}. The receipt wire contract may have changed."
    )
    return hits[0]


def test_receipt_schema_constant_is_unchanged() -> None:
    """The RECEIPT_SCHEMA constant line and its value are pinned to head 5d707460."""
    lines = _receipt_lines()
    lineno, actual_line = _find_unique(
        lines,
        lambda line: line.startswith("RECEIPT_SCHEMA"),
        "module-level RECEIPT_SCHEMA constant",
    )
    assert actual_line == _EXPECTED_CONSTANT_LINE, (
        f"RECEIPT_SCHEMA definition changed at {_RECEIPT_SOURCE}:{lineno}.\n"
        f"  expected: {_EXPECTED_CONSTANT_LINE!r}\n"
        f"  found:    {actual_line!r}\n"
        "This constant is part of the receipt wire contract and must not change "
        "without an explicit contract revision."
    )
    actual_value = actual_line.split("=", 1)[1].strip().strip('"')
    assert actual_value == _EXPECTED_CONSTANT_VALUE, (
        f"RECEIPT_SCHEMA value changed at {_RECEIPT_SOURCE}:{lineno}.\n"
        f"  expected value: {_EXPECTED_CONSTANT_VALUE!r}\n"
        f"  found value:    {actual_value!r}"
    )


def test_decision_receipt_schema_field_wire_name_is_unchanged() -> None:
    """The DecisionReceipt JSON key ``schema`` and its field line are pinned."""
    lines = _receipt_lines()
    model_lineno, actual_model_line = _find_unique(
        lines,
        lambda line: line.startswith("class DecisionReceipt"),
        "DecisionReceipt model declaration",
    )
    assert actual_model_line == _EXPECTED_MODEL_LINE, (
        f"DecisionReceipt declaration changed at {_RECEIPT_SOURCE}:{model_lineno}.\n"
        f"  expected: {_EXPECTED_MODEL_LINE!r}\n"
        f"  found:    {actual_model_line!r}"
    )

    field_lineno, actual_field_line = _find_unique(
        lines,
        lambda line: line.lstrip().startswith("schema:"),
        "DecisionReceipt.schema field",
    )
    assert actual_field_line == _EXPECTED_FIELD_LINE, (
        f"DecisionReceipt.schema field changed at {_RECEIPT_SOURCE}:{field_lineno}.\n"
        f"  expected: {_EXPECTED_FIELD_LINE!r}\n"
        f"  found:    {actual_field_line!r}\n"
        "Renaming or retyping this field changes the JSON wire key/contract; "
        "do not use a rename to silence the Pydantic shadow warning."
    )

    json_field_name = actual_field_line.lstrip().split(":", 1)[0]
    assert json_field_name == _EXPECTED_JSON_FIELD_NAME, (
        f"Receipt JSON wire key changed at {_RECEIPT_SOURCE}:{field_lineno}.\n"
        f"  expected field name: {_EXPECTED_JSON_FIELD_NAME!r}\n"
        f"  found field name:    {json_field_name!r}"
    )

    # The field's default must still derive from the pinned constant.
    assert actual_field_line.rstrip().endswith("= RECEIPT_SCHEMA"), (
        "DecisionReceipt.schema no longer defaults to RECEIPT_SCHEMA at "
        f"{_RECEIPT_SOURCE}:{field_lineno}; found {actual_field_line!r}."
    )
