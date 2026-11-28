# Receipt `schema` wire contract — 2026-11-28

Scope: pin, do not change, the AssistX decision-receipt wire contract flagged
by blocker 4c of `docs/INTEGRATION_ACCEPTANCE_20261128.md`.

## Background

At head `5d707460`, `src/assistx/system_one_receipt.py` defines:

- `:11` — `RECEIPT_SCHEMA = "system-one-decision-receipt-v1"`
- `:153-154` — `class DecisionReceipt(_ExactModel):` with field
  `schema: Literal["system-one-decision-receipt-v1"] = RECEIPT_SCHEMA`

The field name `schema` shadows `pydantic.BaseModel.schema`, which produces a
`UserWarning` in the first-wave acceptance run. Renaming the field would
silence the warning but would change the emitted JSON key and therefore the
receipt wire contract. This slice deliberately does **not** rename, does not
add warning suppression, and does not change any configuration.

## What pins it

`tests/test_receipt_schema_wire_contract_20261128.py` reads the two source
regions as plain text (it never imports application modules) and asserts:

1. the module-level `RECEIPT_SCHEMA` line is exactly
   `RECEIPT_SCHEMA = "system-one-decision-receipt-v1"` and its value is
   `system-one-decision-receipt-v1`;
2. the `DecisionReceipt` declaration is exactly
   `class DecisionReceipt(_ExactModel):`;
3. the field line is exactly
   `    schema: Literal["system-one-decision-receipt-v1"] = RECEIPT_SCHEMA`,
   the parsed JSON field name is `schema`, and the default still refers to
   `RECEIPT_SCHEMA`.

Each assertion emits an explicit expected/found message naming file and line so
a future contract change is caught at review time rather than in production.

## Non-actions / guard

Guard `FLEET_LAUNCH_HOLD SWAP_RESERVE_LOW` applies: no full suite, no install,
no network/service/DB, no gate or security config change, no push/merge/reset.
Runtime warning behaviour is out of scope (NO_DATA) — the tests record the
source-level contract only.
