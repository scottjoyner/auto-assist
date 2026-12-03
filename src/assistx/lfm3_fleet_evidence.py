"""Read-only fleet evidence adapters. No location coordinates or event IDs."""
from __future__ import annotations
import hashlib
import hmac
import json
import re
import time
import urllib.request
import urllib.error
from urllib.parse import urlsplit
from .lfm3_agent_canary import ToolUnavailable
from .lfm3_storage_evidence import storage_intent, render_storage
from .lfm3_compute_evidence import compute_intent, render_compute

def fleet_presence(data: dict) -> dict:
    rows = []
    for p in [data.get("Self"), *data.get("Peer", {}).values()]:
        if not isinstance(p, dict):
            continue
        name = p.get("HostName")
        if not isinstance(name, str) or not name.strip():
            continue
        online = p.get("Online")
        rows.append({"name": re.sub(r"[^\w .-]", "_", name[:96]), "presence": "online" if online is True else "offline" if online is False else "unknown"})
    if not rows:
        raise ToolUnavailable("invalid_response")
    if len(rows) > 64:
        raise ToolUnavailable("invalid_response")
    return {"source":"tailnet presence (not service health)", "nodes":sorted(rows,key=lambda x:(x["name"].casefold(),x["presence"])),
            "online_nodes": sorted(x["name"] for x in rows if x["presence"]=="online")}

def receipt_summary(payload: dict) -> dict:
    if not isinstance(payload, dict) or type(payload.get("schema_version")) is not int or payload["schema_version"] != 1:
        raise ToolUnavailable("invalid_response")
    counts = {}
    for key in ("stored_event_count","projection_pending_count"):
        val = payload.get(key)
        if type(val) is not int or not 0 <= val <= 10**12:
            raise ToolUnavailable("invalid_response")
        counts[key] = val
    enabled = payload.get("projection_enabled")
    if type(enabled) is not bool:
        raise ToolUnavailable("invalid_response")
    return {"source":"authenticated server aggregate receipt summary", **counts,
            "projection_enabled":enabled, "per_device_acknowledgements":"unavailable",
            "device_local_queues":"unavailable"}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):
        return None

def fetch_receipts(base: str, secret: bytes, *, opener=None) -> dict:
    # Configured by operator only. No URL or credential comes from model/user.
    parts = urlsplit(base)
    if (parts.scheme != "https" or not parts.hostname or parts.username or parts.password
            or parts.path not in ("","/") or parts.query or parts.fragment or not secret):
        raise ToolUnavailable("invalid_response")
    raw = b'{"probe":"receipt-summary-v1"}'
    ts = str(int(time.time()))
    sig = hmac.new(secret, ts.encode()+b"\n"+raw, hashlib.sha256).hexdigest()
    req = urllib.request.Request(base.rstrip("/")+"/v1/location-events/receipt-summary",
        data=raw, headers={"Content-Type":"application/json","X-Kipnerter-Timestamp":ts,
                           "X-Kipnerter-Signature":"sha256="+sig}, method="POST")
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    try:
        with opener.open(req, timeout=5) as response:
            body = response.read(8193)
        if len(body)>8192:
            raise ToolUnavailable("invalid_response")
        return receipt_summary(json.loads(body))
    except TimeoutError as exc:
        raise ToolUnavailable("timeout") from exc
    except urllib.error.URLError as exc:
        raise ToolUnavailable("transport") from exc
    except (ValueError,TypeError) as exc:
        if isinstance(exc,ToolUnavailable):
            raise
        raise ToolUnavailable("invalid_response") from exc

def fleet_report_intent(query: str) -> bool:
    q=query.casefold()
    return bool(re.search(r"\bfleet(?:-wide)?\b",q) and re.search(r"\b(update|report|health|status|sync|telemetry|acknowledg\w*|queue\w*)\b",q))

def operational_requirements(query: str) -> tuple[str,...]:
    if compute_intent(query):
        return ("compute_inventory",)
    if not fleet_report_intent(query):
        if storage_intent(query):
            return ("storage_inventory",)
        if (re.search(r"\b(location|phonelog)\b", query.casefold())
                and re.search(r"\b(sync|ingest\w*|deliver\w*|queue\w*|points?|graph|status|logging)\b", query.casefold())):
            return ("sync_receipts",)
        return ()
    required=["fleet_status","runtime_health"]
    if re.search(r"\b(sync|telemetry|acknowledg\w*|queue\w*|delivery|location|battery)\b",query.casefold()):
        required.append("sync_receipts")
    if re.search(r"\b(storage|nas|disk|ssd|mounts?)\b",query.casefold()):
        required.append("storage_inventory")
    if re.search(r"\b(compute|gpu|vram|ram|cpu|memory)\b",query.casefold()):
        required.append("compute_inventory")
    return tuple(required)

def render_fleet_report(observations: list[dict], required: tuple[str,...]) -> tuple[str,bool]:
    """Render source-bound facts; no model-written operational claims."""
    if required == ("compute_inventory",):
        return render_compute(observations, required)
    if required == ("storage_inventory",):
        return render_storage(observations, required)
    data={x["action"]:x.get("data",{}) for x in observations if x.get("status")=="ok"}
    if required == ("sync_receipts",):
        receipt=data.get("sync_receipts")
        if receipt is None:
            return "Location ingestion: authenticated server receipt summary unavailable; counts unknown.", True
        return ("## Location ingestion\n\n"
                f"Durably received: {receipt['stored_event_count']:,}; pending graph projection: {receipt['projection_pending_count']:,}.\n\n"
                f"Projection enabled: {'yes' if receipt['projection_enabled'] else 'no'}. "
                "Physical iPhone delivery, local queue, and individual graph records are not verified by this aggregate."), True
    missing=False
    lines=[]
    if "fleet_status" in required:
        lines.append("## Fleet status")
        presence=data.get("fleet_status",{})
        nodes=presence.get("nodes")
        if not isinstance(nodes,list):
            lines.append("Tailnet presence: unavailable.")
            missing=True
        else:
            for state in ("online","offline","unknown"):
                names=[x["name"] for x in nodes if x["presence"]==state]
                if names:
                    lines.append(f"**{state.title()} ({len(names)}):** "+", ".join(names))
            lines.append("Counts are tailnet records, not deduplicated physical devices. Tailnet presence does not establish service health.")
    if "runtime_health" in required:
        lines.append("## Inference endpoints")
        endpoints=data.get("runtime_health",{}).get("endpoints")
        if not isinstance(endpoints,list) or not endpoints:
            lines.append("Endpoint health: unavailable.")
            missing=True
        else:
            for row in endpoints:
                lines.append(f"- {row['role']}: {row['health']} (configured model: {row['configured_model']})")
                if row["health"]!="healthy":
                    missing=True
            lines.append("HTTP health is not model admission or fleet-wide runtime coverage.")
    if "sync_receipts" in required:
        lines.append("## Location delivery and sync")
        receipt=data.get("sync_receipts")
        if receipt is None:
            lines.append("Authenticated server receipt summary: unavailable; durable event count and projection backlog are unknown.")
        else:
            lines.append(f"Server-stored events: {receipt['stored_event_count']:,}; server projection pending: {receipt['projection_pending_count']:,}.")
            lines.append(f"Server projection enabled: {'yes' if receipt['projection_enabled'] else 'no'}.")
        lines.append("Per-device delivery acknowledgements, device-local queues, battery, location and motion require separately authorized device telemetry; not established by these checks.")
        missing=True
    if "storage_inventory" in required:
        storage, partial = render_storage(observations, required)
        lines.append(storage)
        missing = missing or partial
    if "compute_inventory" in required:
        compute, partial = render_compute(observations, required)
        lines.append(compute)
        missing = missing or partial
    return "\n\n".join(lines),missing
