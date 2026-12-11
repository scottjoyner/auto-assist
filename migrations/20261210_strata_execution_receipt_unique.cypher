// Explicit operator review required before applying to a production graph.
// Receipts are historical evidence only and never create Task/AgentRun/TraceEvent.
CREATE CONSTRAINT strata_execution_receipt_sequence_unique IF NOT EXISTS
FOR (r:StrataExecutionReceipt)
REQUIRE (r.journal_id, r.sequence) IS UNIQUE;
CREATE CONSTRAINT strata_execution_receipt_id_unique IF NOT EXISTS
FOR (r:StrataExecutionReceipt)
REQUIRE (r.journal_id, r.receipt_id) IS UNIQUE;
