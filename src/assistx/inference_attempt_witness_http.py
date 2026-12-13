"""HTTPS client for an independently hosted monotonic inference-attempt witness.

The HMAC client secret belongs only to the AssistX authority broker. Auto-Router
workers never receive it. The returned Ed25519 statement is verified by
WitnessedAttemptLedger using a separately pinned public key.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import stat
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit
from typing import Any

import httpx

from .inference_attempt_ledger import AttemptDenied
from .inference_attempt_witness import AttemptWitness, WitnessStatement


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON field")
        result[key] = value
    return result


def _read_private_file(path: Path, *, minimum: int, maximum: int) -> bytes:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or info.st_mode & 0o077 or info.st_nlink != 1
                or not minimum <= info.st_size <= maximum):
            raise AttemptDenied("witness_client_secret_custody_invalid")
        raw = path.read_bytes()
        if len(raw) != info.st_size or not minimum <= len(raw) <= maximum:
            raise AttemptDenied("witness_client_secret_size_invalid")
        return raw
    except AttemptDenied:
        raise
    except OSError as exc:
        raise AttemptDenied("witness_client_secret_unavailable") from exc


def _validate_ca_file(path: Path) -> str:
    try:
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o022
                or info.st_size <= 0 or info.st_size > 1024 * 1024):
            raise AttemptDenied("witness_ca_file_invalid")
        return str(path)
    except AttemptDenied:
        raise
    except OSError as exc:
        raise AttemptDenied("witness_ca_file_unavailable") from exc


class HttpAttemptWitness(AttemptWitness):
    """Synchronous, pinned-CA HTTPS transport for the AttemptWitness protocol."""

    def __init__(
        self,
        *,
        base_url: str,
        client_id: str,
        secret_file: Path,
        ca_file: Path,
        timeout_seconds: float = 2.0,
    ) -> None:
        parsed = urlsplit(str(base_url).strip().rstrip("/"))
        if (parsed.scheme != "https" or not parsed.hostname or parsed.username
                or parsed.password or parsed.query or parsed.fragment):
            raise AttemptDenied("witness_https_url_required")
        if (type(client_id) is not str or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", client_id)):
            raise AttemptDenied("witness_client_id_invalid")
        if (type(timeout_seconds) not in (int, float)
                or not 0.2 <= float(timeout_seconds) <= 5.0):
            raise AttemptDenied("witness_timeout_invalid")
        self.base_url = str(base_url).strip().rstrip("/")
        self.client_id = client_id
        self.secret = _read_private_file(Path(secret_file), minimum=32, maximum=4096)
        ca = _validate_ca_file(Path(ca_file))
        try:
            tls_context = ssl.create_default_context(cafile=ca)
            self._client = httpx.Client(
                verify=tls_context,
                timeout=float(timeout_seconds),
                trust_env=False,
                follow_redirects=False,
            )
        except Exception as exc:
            raise AttemptDenied("witness_https_client_unavailable") from exc

    @staticmethod
    def _nonce(value: str) -> str:
        if type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None:
            raise AttemptDenied("witness_nonce_invalid")
        return value

    @staticmethod
    def _authority(value: str) -> str:
        if (type(value) is not str or not 1 <= len(value) <= 160
                or any(c.isspace() for c in value)):
            raise AttemptDenied("witness_authority_id_invalid")
        return value

    def _post(self, path: str, payload: dict[str, Any]) -> WitnessStatement:
        nonce = self._nonce(payload.get("nonce"))
        authority_id = self._authority(payload.get("authority_id"))
        try:
            body = json.dumps(
                payload, ensure_ascii=False, sort_keys=True,
                separators=(",", ":"), allow_nan=False,
            ).encode("utf-8")
            timestamp = str(int(time.time()))
            body_digest = hashlib.sha256(body).hexdigest()
            message = "\n".join((
                "assistx-attempt-witness-http-v1", "POST", path,
                self.client_id, timestamp, nonce, body_digest,
            )).encode("utf-8")
            signature = hmac.new(self.secret, message, hashlib.sha256).hexdigest()
            response = self._client.post(
                self.base_url + path,
                content=body,
                headers={
                    "Content-Type": "application/json",
                    "X-Witness-Client": self.client_id,
                    "X-Witness-Timestamp": timestamp,
                    "X-Witness-Nonce": nonce,
                    "X-Witness-Auth": signature,
                },
            )
        except AttemptDenied:
            raise
        except Exception as exc:
            raise AttemptDenied("witness_service_unavailable") from exc
        if response.status_code != 200:
            raise AttemptDenied("witness_service_rejected_request")
        try:
            value = json.loads(response.content, object_pairs_hook=_strict_object)
            if not isinstance(value, dict) or set(value) != {
                "authority_id", "generation", "root", "nonce", "signature",
            }:
                raise ValueError("response schema mismatch")
            if value.get("authority_id") != authority_id or value.get("nonce") != nonce:
                raise ValueError("witness response binding mismatch")
            generation = value.get("generation")
            root = value.get("root")
            if type(generation) is not int or not 0 <= generation < 2**63 - 1:
                raise ValueError("invalid generation")
            if type(root) is not str or re.fullmatch(r"[0-9a-f]{64}", root) is None:
                raise ValueError("invalid root")
            raw_signature = base64.b64decode(value.get("signature", ""), validate=True)
            if len(raw_signature) != 64:
                raise ValueError("invalid signature")
            return WitnessStatement(authority_id, generation, root, nonce, raw_signature)
        except Exception as exc:
            raise AttemptDenied("witness_response_invalid") from exc

    def read(self, authority_id: str, nonce: str) -> WitnessStatement:
        return self._post("/v1/attempt-witness/read", {
            "authority_id": self._authority(authority_id),
            "nonce": self._nonce(nonce),
        })

    def advance(
        self, authority_id: str, expected_generation: int,
        expected_root: str, next_root: str, nonce: str,
    ) -> WitnessStatement:
        if (type(expected_generation) is not int or not 0 <= expected_generation < 2**63 - 1
                or any(type(value) is not str or re.fullmatch(r"[0-9a-f]{64}", value) is None
                       for value in (expected_root, next_root))):
            raise AttemptDenied("witness_advance_request_invalid")
        return self._post("/v1/attempt-witness/advance", {
            "authority_id": self._authority(authority_id),
            "expected_generation": expected_generation,
            "expected_root": expected_root,
            "next_root": next_root,
            "nonce": self._nonce(nonce),
        })

    def close(self) -> None:
        self._client.close()
