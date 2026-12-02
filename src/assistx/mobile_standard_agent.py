"""Opt-in mobile contract for an isolated read-only agent runner.

Production registration deliberately supplies no runner. Admission and
operator approval must be implemented by the trusted server-side installer;
client requests cannot configure endpoints, tools, permissions or budgets.
"""
from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .lfm3_agent_canary import final_answer
import json


class StrictWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class StandardAgentRequest(StrictWire):
    query: str = Field(min_length=1, max_length=3000)

    @model_validator(mode="after")
    def nonblank(self):
        if not self.query.strip():
            raise ValueError("query required")
        return self


class Activity(StrictWire):
    step: int = Field(ge=1, le=4)
    action: Literal["fleet_status", "runtime_health", "delegate", "sync_receipts", "knowledge_search", "storage_inventory", "compute_inventory"]
    status: Literal["ok", "unavailable"]
    duration_ms: int = Field(ge=0)
    error: Literal["timeout", "transport", "incomplete", "invalid_response",
                   "reasoning_rejected", "identity_mismatch", "tool_error"] | None

    @model_validator(mode="after")
    def consistent(self):
        if (self.error is None) != (self.status == "ok"):
            raise ValueError("inconsistent tool status")
        return self


class VerificationWire(StrictWire):
    status: Literal["not_checked", "verified", "corrected", "failed"]
    scope: Literal["inclusive_integer_sum"] | None
    reason: Literal["delegate_unverified", "delegate_mismatch", "health_unverified",
                    "delegate_unverified,health_unverified",
                    "delegate_mismatch,health_unverified", "verifier_error"] | None


class Metrics(StrictWire):
    duration_ms: int = Field(ge=0)
    model_calls: int = Field(ge=0, le=5)
    tool_calls: int = Field(ge=0, le=4)


class DelegatedTaskResult(StrictWire):
    status: Literal["completed", "partial", "blocked"]
    answer: str = Field(max_length=65536)
    artifact_ref: str = Field(pattern=r"^[A-Za-z0-9_.:-]{1,128}$")
    worker_receipt_count: int = Field(ge=0, le=128)
    model: str = Field(min_length=1, max_length=256)

    @model_validator(mode="after")
    def valid_result(self):
        import re
        if len(self.answer.encode()) > 65536 or re.search(r"<\s*/?\s*(think|analysis|reasoning)\b", self.answer, re.I):
            raise ValueError("invalid heavy answer")
        if self.status == "completed" and (not self.answer.strip() or self.worker_receipt_count < 1):
            raise ValueError("missing heavy execution receipt")
        return self


class DelegatedTask(StrictWire):
    task_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    status: Literal["queued", "running", "completed", "partial", "blocked", "hold", "expired", "cancelled"]
    created_at: float = Field(allow_inf_nan=False)
    deadline_at: float = Field(allow_inf_nan=False)
    result: DelegatedTaskResult | None

    @model_validator(mode="after")
    def valid_task(self):
        if self.deadline_at <= self.created_at or (self.status in ("completed", "partial", "blocked")) != (self.result is not None) or (self.result is not None and self.result.status != self.status):
            raise ValueError("inconsistent heavy task")
        return self


class StandardAgentResponse(StrictWire):
    schema_version: Literal["agent-response.v1"]
    request_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    status: Literal["completed", "partial", "blocked"]
    answer: str = Field(min_length=1, max_length=6200)
    stop_reason: Literal["elapsed_budget", "tool_budget", "controller_invalid_route",
                         "controller_timeout", "controller_transport",
                         "controller_incomplete", "controller_invalid_response",
                         "controller_reasoning_rejected", "controller_identity_mismatch",
                         "controller_tool_error", "final_unavailable",
                         "verification_failed", "verification_corrected", "evidence_incomplete"] | None
    activity: list[Activity] = Field(max_length=4)
    verification: VerificationWire
    metrics: Metrics
    delegated_task: DelegatedTask | None = None

    @model_validator(mode="after")
    def validate_receipt(self):
        if self.metrics.tool_calls != len(self.activity):
            raise ValueError("tool count mismatch")
        if [x.step for x in self.activity] != list(range(1, len(self.activity) + 1)):
            raise ValueError("invalid step sequence")
        if len({x.action for x in self.activity}) != len(self.activity):
            raise ValueError("duplicate tool")
        if self.status == "completed" and (self.stop_reason is not None or
            any(x.status != "ok" for x in self.activity) or
            self.verification.status in ("corrected", "failed")):
            raise ValueError("inconsistent completion status")
        if self.verification.status == "verified" and self.verification.scope is None:
            raise ValueError("verification scope required")
        if self.delegated_task is not None and (self.status != "partial" or self.stop_reason != "evidence_incomplete" or self.verification.status != "not_checked" or not any(x.action == "delegate" and x.status == "ok" for x in self.activity)):
            raise ValueError("delegation receipt requires successful delegation, not verified completion")
        final_answer(json.dumps({"answer": self.answer}))
        return self
