"""Opt-in encrypted terminal store on the shared recoverable attempt authority.

Install schema ONLY during explicitly approved initialization/migration before
anchoring the new root. No live schema creation, signing key, grant provisioning
or automatic recovery. Authority and encryption-key custody are external.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict
import hashlib
import json
import os
import re
import time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from .core_physical_broker import CoreAttempt, digest
from .inference_attempt_ledger import AttemptDenied, DispatchBinding, _digest
from .inference_attempt_recovery import RecoverableWitnessedAttemptLedger
from .inference_attempt_witness import WitnessStatement,state_root
from .mobile_broker_admission import MobileSlotBinding,MobileTarget,MobileAdmissionIdentity
from .mobile_physical_execution import MobileTerminalObservation,MobileTerminalPersistenceReceipt

CORE_TERMINAL_SCHEMA = """
CREATE TABLE core_terminals (
 request_key TEXT PRIMARY KEY NOT NULL REFERENCES dispatch_fences(request_key),
 execution_id TEXT UNIQUE NOT NULL,
 metadata_json TEXT NOT NULL,
 nonce_hex TEXT NOT NULL,
 ciphertext_hex TEXT NOT NULL
);
"""
MAX_RESPONSE=256*1024
HEX64=re.compile(r"[0-9a-f]{64}\Z")
HEX32=re.compile(r"[0-9a-f]{32}\Z")

def canonical(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),ensure_ascii=False,allow_nan=False).encode()

class CoreWitnessedTerminalStore:
    def __init__(self,authority,key):
        if (not isinstance(authority,RecoverableWitnessedAttemptLedger)
                or type(key) is not bytes or len(key)!=32):
            raise AttemptDenied("independent terminal key and shared authority required")
        self.authority=authority
        self.cipher=AESGCM(key)
        # Detect absent schema or an unauthenticated state before composing
        # a dispatcher. Never install schema or reseed an existing authority.
        with self._anchored_read() as (conn,_):
            columns=tuple(row[1] for row in conn.execute("PRAGMA table_info(core_terminals)"))
            if columns!=("request_key","execution_id","metadata_json","nonce_hex","ciphertext_hex"):
                raise AttemptDenied("terminal_schema_not_provisioned")

    def _binding(self,attempt,terminal):
        if (not isinstance(attempt,CoreAttempt)
                or not isinstance(terminal,MobileTerminalObservation)
                or not isinstance(attempt.stable_request_id,str)
                or not re.fullmatch(r"core-round:[0-9a-f]{64}",attempt.stable_request_id)
                or not HEX32.fullmatch(terminal.execution_id)
                or terminal.terminal is not True
                or terminal.runtime_id!=attempt.runtime_id
                or terminal.artifact_fingerprint!=attempt.artifact_fingerprint
                or not re.fullmatch(r"sha256:[0-9a-f]{64}",attempt.artifact_fingerprint)
                or not HEX64.fullmatch(terminal.response_sha256)):
            raise AttemptDenied("terminal identity invalid")
        slot=MobileSlotBinding(terminal.runtime_id,terminal.runtime_generation,
                               terminal.slot,terminal.epoch,terminal.lease_token_sha256)
        target=MobileTarget(terminal.runtime_id,terminal.runtime_generation,terminal.artifact_fingerprint)
        target.validate()
        dispatch=DispatchBinding(attempt.runtime_id,attempt.provider_model,
             attempt.artifact_fingerprint[7:],attempt.request_sha256,"chat_completions",
             slot_binding_sha256=slot.sha256)
        return _digest("request/v1",attempt.stable_request_id),slot,target,dispatch.digest

    def _metadata(self,attempt,terminal,stamp):
        request,slot,target,dispatch=self._binding(attempt,terminal)
        return {"schema":"core-terminal-v1","request_key":request,
                "attempt_sha256":digest("core-plan-v1",attempt.__dict__),
                "dispatch_sha256":dispatch,"target_sha256":hashlib.sha256(canonical(asdict(target))).hexdigest(),
                "slot_binding_sha256":slot.sha256,"terminal":asdict(terminal),
                "persisted_at_ms":stamp}

    @contextmanager
    def _anchored_read(self):
        with closing(self.authority._connect()) as conn:
            statement=self.authority._fresh_statement()
            if state_root(conn)!=statement.root:
                raise AttemptDenied("terminal_witness_state_mismatch")
            yield conn,statement

    def _require_spend(self,conn,metadata):
        row=conn.execute("SELECT binding_digest,consumed_at_ms FROM dispatch_fences WHERE request_key=?",
                         (metadata["request_key"],)).fetchone()
        if (row is None or row[0]!=metadata["dispatch_sha256"] or type(row[1]) is not int
                or not 0<row[1]<=metadata["persisted_at_ms"]):
            raise AttemptDenied("terminal_without_consumed_physical_attempt")

    def _readback(self,conn,metadata):
        self._require_spend(conn,metadata)
        row=conn.execute("SELECT execution_id,metadata_json,nonce_hex,ciphertext_hex FROM core_terminals WHERE request_key=?",
                         (metadata["request_key"],)).fetchone()
        aad=canonical(metadata)
        if row is None or row[:2]!=(metadata["terminal"]["execution_id"],aad.decode()):
            raise AttemptDenied("terminal_record_mismatch")
        raw=self.cipher.decrypt(bytes.fromhex(row[2]),bytes.fromhex(row[3]),aad)
        if not 1<=len(raw)<=MAX_RESPONSE or hashlib.sha256(raw).hexdigest()!=metadata["terminal"]["response_sha256"]:
            raise AttemptDenied("terminal_response_digest_mismatch")
        return raw

    def persist(self,attempt,execution_id,target,identity,binding,terminal,response):
        request,expected_binding,expected_target,_=self._binding(attempt,terminal)
        if (execution_id!=terminal.execution_id or target!=expected_target or binding!=expected_binding
                or not isinstance(identity,MobileAdmissionIdentity)
                or identity.plan_sha256!=digest("core-plan-v1",attempt.__dict__)
                or type(response) is not bytes or not 1<=len(response)<=MAX_RESPONSE
                or hashlib.sha256(response).hexdigest()!=terminal.response_sha256):
            raise AttemptDenied("terminal_persistence_binding_invalid")
        stamp=int(time.time()*1000)
        metadata=self._metadata(attempt,terminal,stamp)
        aad=canonical(metadata);nonce=os.urandom(12)
        ciphertext=self.cipher.encrypt(nonce,response,aad)
        with self.authority._transaction() as conn:
            self._require_spend(conn,metadata)
            conn.execute("INSERT INTO core_terminals VALUES(?,?,?,?,?)",
                         (request,execution_id,aad.decode(),nonce.hex(),ciphertext.hex()))
        # Fresh independently signed root and authenticated readback after commit.
        with self._anchored_read() as (conn,statement):
            if self._readback(conn,metadata)!=response:
                raise AttemptDenied("terminal_readback_mismatch")
        return MobileTerminalPersistenceReceipt(
            journal_id=execution_id,execution_id=execution_id,
            target_sha256=metadata["target_sha256"],slot_binding_sha256=binding.sha256,
            response_sha256=terminal.response_sha256,persisted_at_ms=stamp,
            witness_generation=statement.generation,witness_root_sha256=statement.root,
            signature=statement.signature.hex(),durable=True,
            witness_body={"authority_id":statement.authority_id,"nonce":statement.nonce,
                          "generation":statement.generation,"root":statement.root})

    def recover_response(self,attempt,terminal):
        """Recover exact terminal bytes from the current authenticated state.

        Trusted reconciliation only: caller supplies the original independent
        attempt and terminal observation. A missing record or unavailable
        witness is HOLD, never proof of non-submission. This readback neither
        authorizes dispatch/publication nor releases a physical slot. It does
        not advance the witness, activate a capsule, or issue a receipt.
        """
        try:
            request,_,_,_=self._binding(attempt,terminal)
            with self._anchored_read() as (conn,_):
                row=conn.execute("SELECT metadata_json FROM core_terminals WHERE request_key=?",
                                 (request,)).fetchone()
                if row is None or type(row[0]) is not str or len(row[0])>16384:
                    raise AttemptDenied("terminal_recovery_unestablished")
                saved=json.loads(row[0])
                stamp=saved["persisted_at_ms"]
                if type(stamp) is not int or not 0<stamp<=int(time.time()*1000)+2500:
                    raise AttemptDenied("terminal_recovery_timestamp_invalid")
                metadata=self._metadata(attempt,terminal,stamp)
                if canonical(metadata).decode()!=row[0]:
                    raise AttemptDenied("terminal_recovery_binding_mismatch")
                return self._readback(conn,metadata)
        except AttemptDenied:
            raise
        except Exception as exc:
            raise AttemptDenied("terminal_recovery_unestablished") from exc

    def recover_answer_candidate(self,attempt,terminal,*,projection,task_id,claim_id,agent_id):
        """Validate a recovered final answer, never authorize Task publication.

        Only a first-round direct answer is supported: a later round needs
        independent validation of the preceding tool/decision history. The
        caller must separately establish task ownership, live claim and
        publication authority. No inference, tools, slot release or graph writes.
        """
        from .core_endpoint_harnesses import resolve_projected_endpoint
        from .core_physical_broker import unique_fields
        from .model_specific_chat_adapter import decode_decision
        try:
            if (not isinstance(attempt,CoreAttempt)
                    or not all(type(v) is str and 1<=len(v)<=256 for v in (task_id,claim_id,agent_id))
                    or (attempt.task_id,attempt.claim_id,attempt.agent_id)!=(task_id,claim_id,agent_id)
                    or type(attempt.round) is not int or attempt.round!=1
                    or type(attempt.projection_generation) is not int
                    or attempt.projection_generation!=projection.generation
                    or not isinstance(getattr(projection,"revision",None),str)
                    or not 1<=len(projection.revision)<=256):
                raise AttemptDenied("recovery_claim_or_round_mismatch")
            endpoint=resolve_projected_endpoint(projection,attempt.alias)
            if ((attempt.runtime_id,attempt.model_instance_id,attempt.artifact_fingerprint,
                 attempt.provider_model,attempt.resource_group)!=(endpoint.runtime_id,endpoint.model_instance_id,
                 endpoint.artifact_fingerprint,endpoint.policy.provider_model,endpoint.policy.resource_group)
                    or terminal.finish_reason!="stop"):
                raise AttemptDenied("recovery_endpoint_or_terminal_mismatch")
            correlation="agentloop:"+hashlib.sha256(json.dumps(
                [task_id,claim_id,agent_id,attempt.projection_generation],separators=(",",":")).encode()).hexdigest()
            if attempt.correlation_id!=correlation:
                raise AttemptDenied("recovery_correlation_mismatch")
            raw=self.recover_response(attempt,terminal)
            def nonfinite(_):
                raise ValueError("nonfinite response")
            payload=json.loads(raw,object_pairs_hook=unique_fields,parse_constant=nonfinite)
            decision=decode_decision(payload,endpoint.policy.provider_model)
            if decision.tool or decision.query or not decision.text.strip() or len(decision.text)>65536:
                raise AttemptDenied("recovery_requires_final_direct_answer")
            return {"status":"RECOVERED_ANSWER_CANDIDATE","task_id":task_id,"claim_id":claim_id,
                    "agent_id":agent_id,"projection_generation":attempt.projection_generation,
                    "observed_projection_revision":projection.revision,"correlation_id":correlation,
                    "request_sha256":attempt.request_sha256,"physical_execution_id":terminal.execution_id,
                    "response_sha256":terminal.response_sha256,"answer":decision.text,
                    "answer_sha256":hashlib.sha256(decision.text.encode()).hexdigest(),
                    "publication_authorized":False,"slot_release_authorized":False}
        except AttemptDenied:
            raise
        except Exception as exc:
            raise AttemptDenied("recovery_answer_unestablished") from exc

    def verify(self,attempt,receipt,terminal):
        try:
            if not isinstance(receipt,MobileTerminalPersistenceReceipt) or receipt.durable is not True:
                return False
            if type(receipt.persisted_at_ms) is not int or not 0<receipt.persisted_at_ms<=int(time.time()*1000)+2500:
                return False
            metadata=self._metadata(attempt,terminal,receipt.persisted_at_ms)
            body=receipt.witness_body
            if (receipt.execution_id!=terminal.execution_id or receipt.journal_id!=terminal.execution_id
                    or receipt.response_sha256!=terminal.response_sha256
                    or receipt.target_sha256!=metadata["target_sha256"]
                    or receipt.slot_binding_sha256!=metadata["slot_binding_sha256"]
                    or not isinstance(body,dict) or set(body)!={"authority_id","nonce","generation","root"}
                    or body["authority_id"]!=self.authority.authority_id
                    or not HEX64.fullmatch(body["nonce"])
                    or type(body["generation"]) is not int or body["generation"]<1
                    or body["generation"]!=receipt.witness_generation or body["root"]!=receipt.witness_root_sha256):
                return False
            old=WitnessStatement(body["authority_id"],body["generation"],body["root"],body["nonce"],bytes.fromhex(receipt.signature))
            self.authority._verify(old,old.nonce)
            # Verify inclusion in the current authenticated state. A concurrent
            # unrelated ledger advance is allowed, but no rollback or mismatch.
            with self._anchored_read() as (conn,fresh):
                if fresh.generation<old.generation or (fresh.generation==old.generation and fresh.root!=old.root):
                    return False
                self._readback(conn,metadata)
            return True
        except Exception:
            return False
