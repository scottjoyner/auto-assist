"""Explicit in-process startup binding for the reviewed core composition.

No environment-selected module, network configuration, credential creation,
or inference authority is supplied here. Only trusted bootstrap code may bind
the ASGI application before its first lifespan. A binding is not readiness:
the broker must still perform its independent per-effect admission checks.
"""
from dataclasses import dataclass
from .core_executor_dispatch import CoreExecutorDispatch
from .core_physical_broker import CorePhysicalBroker
from .core_native_transport import CoreNativeTransport
from .core_witnessed_attempt import CoreWitnessedAttemptConsumer
from .core_witnessed_terminal import CoreWitnessedTerminalStore
from .executor_security import ExecutorTokenCodec


class CoreStartupHold(RuntimeError):
    """Explicit composition cannot be started safely."""


@dataclass(frozen=True)
class _Binding:
    dispatch: CoreExecutorDispatch


def _validate(dispatch):
    if (type(dispatch) is not CoreExecutorDispatch
            or not all(callable(getattr(dispatch, name)) for name in (
                "issue_existing_claim_token", "evidence_reader", "count_tokens", "preflight"))
            or (dispatch.journal_factory is not None and not callable(dispatch.journal_factory))
            or dispatch.require_physical_completion is not True
            or not callable(dispatch.projection_loader)
            or not isinstance(dispatch.codec, ExecutorTokenCodec)
            or dispatch.codec.private_key is not None or dispatch.codec.public_key is None):
        raise CoreStartupHold("incomplete core startup binding")
    broker = dispatch.broker
    if (type(broker) is not CorePhysicalBroker or broker.verifier is not dispatch.codec
            or broker.return_physical_completion is not True
            or type(broker.upstream) is not CoreNativeTransport
            or type(broker.consume_attempt) is not CoreWitnessedAttemptConsumer):
        raise CoreStartupHold("reviewed physical broker required")
    store = getattr(broker.persist_terminal, "__self__", None)
    if (type(store) is not CoreWitnessedTerminalStore
            or store.authority is not broker.consume_attempt.authority
            or store.authority.verifier is not dispatch.codec
            or broker.persist_terminal != store.persist
            or broker.verify_terminal != store.verify):
        raise CoreStartupHold("shared witnessed terminal store required")
    # Type/identity checks prevent accidental incomplete wiring. They do not
    # prove external owner custody, live authority or endpoint readiness.
    return dispatch


def bind_core_executor(app, dispatch: CoreExecutorDispatch) -> None:
    """Trusted bootstrap only, before ASGI lifespan; no runtime hot swapping."""
    state = app.state
    if (hasattr(state, "_assistx_core_startup_binding")
            or getattr(state, "_assistx_core_startup_sealed", False)):
        raise CoreStartupHold("core startup binding already sealed or installed")
    state._assistx_core_startup_binding = _Binding(_validate(dispatch))


def seal_core_executor(app) -> CoreExecutorDispatch | None:
    """Freeze optional binding before any startup controller effects."""
    state = app.state
    bound = getattr(state, "_assistx_core_startup_binding", None)
    if getattr(state, "_assistx_core_startup_sealed", False):
        if hasattr(state, "_assistx_core_startup_binding"):
            raise CoreStartupHold("bound startup cannot be replayed in process")
        return None  # preserve ordinary unbound application lifespan behavior
    state._assistx_core_startup_sealed = True
    if not hasattr(state, "_assistx_core_startup_binding"):
        return None
    if type(bound) is not _Binding:
        raise CoreStartupHold("invalid explicit core startup binding")
    return _validate(bound.dispatch)


def start_bound_executor(dispatch, starter):
    """Do not downgrade an explicitly selected composition on any failure."""
    if dispatch is None:
        return starter()
    _validate(dispatch)
    try:
        return starter(core_dispatch=dispatch)
    except Exception:
        raise CoreStartupHold("configured core executor startup failed") from None
