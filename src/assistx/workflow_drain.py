"""Consistent claim/list policy and explicit startup drain for maintenance."""
from __future__ import annotations
import json
import os
from typing import Any


def startup_workflow_mode() -> str:
    mode = os.getenv('ASSISTX_WORKFLOW_STARTUP_MODE', 'resume').strip().lower()
    if mode not in ('resume', 'drain'):
        raise ValueError('invalid ASSISTX_WORKFLOW_STARTUP_MODE')
    return mode


def queue_class(task: dict[str, Any]) -> str:
    payload = task.get('payload_json')
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except (ValueError, TypeError):
            payload = {}
    if not isinstance(payload, dict):
        payload = {}
    return str(payload.get('queue_class') or task.get('queue_class') or 'interactive')


def permits_new_claim(mode: str, task: dict[str, Any]) -> bool:
    # Preserve the existing claim endpoint's critical-only drain semantics.
    # A priority label must not widen the scope of maintenance admission.
    return mode != 'drain' or queue_class(task) == 'critical'
