# assistx.free_router

Non-authoritative free-capacity adapter for OmniRoute/9router-compatible OpenAI endpoints.

## What it does

- **Discovers** OmniRoute/9router-compatible endpoints (`/models` or `/v1/models`)
- **Qualifies** exact free models by live pricing (`prompt == 0` and `completion == 0`)
- **Ingests** tool-capability metadata (`supported_parameters`, `capabilities`)
- **Detects** router aliases vs fixed model IDs (`autoRouting`, `/`-prefixed IDs)
- **Emits** a machine-readable `FreeCapacityProjection` JSON for auto-assist consumption

## What it never does

- Takes scheduling, admission, approval, or mutation authority
- Auto-routes to paid or reserve providers
- Approves a model on unknown pricing or identity (fail-closed)

## Provider policies

| Provider | Policy | Rationale |
|---|---|---|
| Z.AI (`z-ai`, `zhipu`) | **reserve** | Held in reserve until operator lifts policy |
| Cerebras (`cerebras`) | **payment_required** | Wafer-scale inference; payment credentials must be on file and approved by scheduling authority |
| All others | **allowed** | Subject to free-model pricing qualification |

## Usage

### As a library

```python
from assistx.free_router import emit_projection

projection = emit_projection("https://api.kilo.ai/api")
print(projection.model_dump_json(indent=2))
```

### As a CLI

```bash
# Probe Kilo anonymous endpoint
python -m assistx.free_router.cli --endpoint https://api.kilo.ai/api

# Pretty-print JSON
python -m assistx.free_router.cli --endpoint https://api.kilo.ai/api --pretty

# Custom bearer token
python -m assistx.free_router.cli --endpoint https://router.example.com --bearer sk-...
```

## Output schema

`FreeCapacityProjection` (`free-router-projection/v1`):

```json
{
  "schema_version": "free-router-projection/v1",
  "probe_timestamp_utc": "2026-10-06T...",
  "endpoint": {
    "endpoint_url": "https://api.kilo.ai/api",
    "kind": "kilo",
    "probe_status": "reachable",
    "latency_ms": 12.3,
    "total_models_reported": 400,
    "free_models_qualified": 15
  },
  "qualified_free_models": [...],
  "router_aliases": [...],
  "provider_policies": [...],
  "excluded_models": [...],
  "denial_reasons": {...}
}
```

## Endpoint kinds

| Kind | Models path | Auth |
|---|---|---|
| `kilo` | `GET /models` | `Bearer anonymous` |
| `omni_route` | `GET /v1/models` | Provider key |
| `open_router_compat` | `GET /v1/models` | Provider key |

## Tests

```bash
pytest tests/test_free_router_adapter.py tests/test_free_router_projection.py -v
```

## Design notes

- All HTTP is synchronous (`requests`) — matches dominant pattern in the codebase.
- `probe_endpoint` accepts an injectable `http_get` callable for testability — avoids module-level monkey-patching traps.
- Fail-closed: any unknown response shape raises `AdapterError`; the caller decides exit code.
