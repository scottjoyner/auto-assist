# Explicit core executor startup binding (review candidate)

The API's normal startup previously invoked the fleet executor without the reviewed CoreExecutorDispatch. A deployment could contain the new broker code yet still hold every core task because the dispatcher was unbound.

A trusted in-process ASGI bootstrap may now compose the reviewed dispatcher and explicitly bind it to the application before the first lifespan:

```python
from assistx.api import app
from assistx.core_service_composition import compose_core_dispatch
from assistx.core_startup import bind_core_executor

# All arguments below must be supplied by independently authorized deployment
# services; this example deliberately provides no default credentials or grants.
dispatch = compose_core_dispatch(**trusted_owner_supplied_dependencies)
bind_core_executor(app, dispatch)
# Serve this exact app in the same process.
```

The binding is single-use and revalidated at lifespan entry and executor startup. It requires the physical broker, native transport, shared witnessed attempt consumer and its corresponding terminal store, a verification-only codec and preflight. Invalid bindings, a disabled executor or an already-started executor fail closed. An explicitly bound startup failure cannot fall back to an unbound legacy executor. Without an explicit binding, legacy startup behavior remains unchanged. This API is for trusted in-process configuration only; no HTTP endpoint, environment-selected import, automatic credential generation, hot swap or new authority is introduced.

Type and identity checks establish wiring consistency, not external custody or readiness. The independently owned witness, slot ledger, native runtime attestation, existing claim issuer, reviewed evidence routes, serving tokenizer and projection must still be provisioned by their owners. Each claim and effect must pass the existing preflight and admission boundaries. Restart a process for any binding change; do not run competing ledgers for the same physical resource.

## Review qualification

The focused tests use the genuine composed broker with a disposable HTTP server, signed synthetic state and encrypted terminal store. Startup tests assert that the real API lifespan passes the bound dispatch exactly once, retains the unbound default, refuses late/replayed binding and rejects an explicit startup failure. All unrelated startup controllers are replaced with no-effect test callbacks. The test does not start the production executor or consume a production inference grant.

The actual API lifespan test requires the project's runtime dependencies, including LangGraph. Run in an isolated test environment with no production credentials or database access:

```sh
python -m pytest -q tests/test_core_service_composition.py
```

## Deployment reconciliation observed on 2026-12-05

The API and Hermes adapter use different host source mounts. At inspection the API source checkout was 86fa4abaed6cfabe15612081ea60fc4ddd678648 with five local changes; the Hermes deployment tree did not expose a Git HEAD. The remote main at f1ae630ec4c633bf91aacce30356d39e11ae6557 includes the native transport and witnessed broker (#764), plus the corrected resident X-Wing Inkling harness (#767). The running packages lacked the reviewed broker and runner modules. This is a source/promotion gap, not permission to overwrite either live tree.

Do not copy a patch into a live bind mount. Preserve the five local changes and reconcile them into an immutable reviewed candidate; reconcile Hermes's separate source tree and Compose inputs; verify source hashes, runtime dependencies, rollback target, and independently owned runtime credentials and witness. Explicitly verify that the configured bootstrap binds the dispatcher and that preflight admits the target before any live task. No production change is authorized by this document.
