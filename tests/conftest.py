import os

os.environ["ASSISTX_RUNTIME_PROFILE"] = "test"
os.environ["ASSISTX_DEPENDENCY_MODE"] = "compat"

# assistx.api reads BASIC_AUTH_USER/PASS at import time, and with neither set every
# auth-required route answers 401. The tests authenticate with exactly these
# credentials as their fallback, so pin them here the way the profile and dependency
# mode are pinned. Without this the suite only passes on a machine that happens to
# have a .env exporting matching values, which is how 32 tests in test_migration_api
# came to fail on a clean checkout.
_TEST_AUTH_USER = "neo4j"
_TEST_AUTH_PASS = "redacted-rotate-credentials"
# Pin unconditionally: CI exports a different BASIC_AUTH_PASS, and a setdefault
# here left the suite using that value while individual tests authenticate with
# _TEST_AUTH_PASS (e.g. test_workbench_ui), yielding spurious 401s.
os.environ["BASIC_AUTH_USER"] = _TEST_AUTH_USER
os.environ["BASIC_AUTH_PASS"] = _TEST_AUTH_PASS

# Ensure the ``src`` layout is importable from subprocesses spawned by the code
# under test. Most subprocesses import AssistX modules; the analysis sandbox
# intentionally executes its runner file directly to avoid package startup side effects.
# pytest's ``pythonpath`` ini option only adjusts the in-process ``sys.path`` and is
# not propagated to child processes, so export it explicitly here.
_SRC_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "src"))
_existing_pythonpath = os.environ.get("PYTHONPATH", "")
if _SRC_DIR not in _existing_pythonpath.split(os.pathsep):
    os.environ["PYTHONPATH"] = (
        f"{_SRC_DIR}{os.pathsep}{_existing_pythonpath}" if _existing_pythonpath else _SRC_DIR
    )

import socket
import shutil
import subprocess
import time

import pytest
from assistx.neo4j_client import Neo4jClient

NEO4J_IMAGE = os.getenv("TEST_NEO4J_IMAGE", "neo4j:5.26-enterprise")
NEO4J_USER = os.getenv("TEST_NEO4J_USER", "neo4j")
NEO4J_PASSWORD = os.getenv("TEST_NEO4J_PASSWORD", "redacted-rotate-credentials")
NEO4J_FIXTURES = {"neo4j_container", "neo4j_client", "seeded_neo4j"}


def pytest_collection_modifyitems(items):
    """Classify tests that require the ephemeral Neo4j container as integration."""
    integration = pytest.mark.integration
    for item in items:
        if NEO4J_FIXTURES.intersection(item.fixturenames):
            item.add_marker(integration)


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for_neo4j(uri: str, timeout: int = 60) -> None:
    from neo4j import GraphDatabase

    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            driver = GraphDatabase.driver(uri, auth=(NEO4J_USER, NEO4J_PASSWORD))
            with driver.session() as session:
                session.run("RETURN 1").single()
            driver.close()
            return
        except Exception:
            time.sleep(1)
    raise RuntimeError(f"Neo4j did not become available at {uri} within {timeout}s")


@pytest.fixture(scope="session")
def neo4j_container():
    # Offline by default, like the health integration harness: graph-backed
    # tests run against an explicitly provisioned TEST_NEO4J_URI, or against a
    # throwaway container when TEST_NEO4J_USE_DOCKER=1 is requested. In either
    # case the tests keep their real assertions; with no graph configured they
    # are skipped rather than reported as setup errors.
    external_uri = os.getenv("TEST_NEO4J_URI", "").strip()
    if not external_uri and os.getenv("TEST_NEO4J_USE_DOCKER", "").strip().lower() not in {
        "1", "true", "yes", "on"
    }:
        pytest.skip("Neo4j-backed tests are offline: set TEST_NEO4J_URI or TEST_NEO4J_USE_DOCKER=1")
    if external_uri:
        try:
            _wait_for_neo4j(external_uri)
        except RuntimeError as exc:
            pytest.skip(f"configured Neo4j is unavailable: {exc}")
        yield {"uri": external_uri, "user": NEO4J_USER, "password": NEO4J_PASSWORD}
        return

    if shutil.which("docker") is None:
        pytest.skip("Docker is required to run ephemeral Neo4j tests")

    port = _find_free_port()
    container_name = f"assistx-test-neo4j-{int(time.time())}"
    cmd = [
        "docker",
        "run",
        "--rm",
        "-d",
        "-p",
        f"{port}:7687",
        "-e",
        f"NEO4J_AUTH={NEO4J_USER}/{NEO4J_PASSWORD}",
        "-e",
        "NEO4J_ACCEPT_LICENSE_AGREEMENT=yes",
        "--name",
        container_name,
        NEO4J_IMAGE,
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        pytest.skip(f"cannot start ephemeral Neo4j container: {exc}")
    container_id = result.stdout.strip()
    uri = f"bolt://127.0.0.1:{port}"

    try:
        try:
            _wait_for_neo4j(uri)
        except RuntimeError as exc:
            # No service is available in this environment; skip the tests that
            # genuinely require Neo4j rather than report setup errors or
            # weakening their assertions with a mock graph.
            pytest.skip(f"ephemeral Neo4j is unavailable: {exc}")
        yield {"uri": uri, "user": NEO4J_USER, "password": NEO4J_PASSWORD}
    finally:
        subprocess.run(["docker", "rm", "-f", container_id], capture_output=True, text=True)


@pytest.fixture(scope="session")
def neo4j_client(neo4j_container):
    client = Neo4jClient(
        uri=neo4j_container["uri"],
        user=neo4j_container["user"],
        password=neo4j_container["password"],
        database=None,  # use default db (tests run ephemeral CE container without 'assistx' db)
    )
    client.ensure_schema()
    yield client
    client.close()


@pytest.fixture
def seeded_neo4j(neo4j_client):
    with neo4j_client.driver.session() as s:
        s.run("MATCH (n) DETACH DELETE n").consume()
    neo4j_client.ensure_schema()
    conversation_id = neo4j_client.upsert_conversation("pytest conversation", "pytest")
    neo4j_client.add_utterances(
        conversation_id,
        [
            {"id": "utterance-1", "text": "Hello from pytest", "author": "tester"},
        ],
    )
    neo4j_client.add_summary_and_tasks(
        conversation_id,
        {"text": "A short summary"},
        [{"title": "Review item", "status": "READY"}],
    )
    return neo4j_client

# Source-integrity witness: a full test suite must never silently replace the
# exact Hermes adapter implementation after checkout. In particular, the
# physical canary pins this source at the Git-blob level. This witness uses
# local file hashes only, never imports or executes the adapter under test.
_HERMES_TRACKED_ADAPTER = 'src/assistx/agents/hermes_agent_adapter.py'
_HERMES_BASELINE_SHA = None
_HERMES_DRIFT_REPORTED = False


def _hermes_git_blob_sha(data: bytes) -> str:
    import hashlib

    return hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest()


def pytest_sessionstart(session):
    import pathlib

    global _HERMES_BASELINE_SHA
    repo = pathlib.Path(__file__).resolve().parents[1]
    sha = subprocess.run(
        ['git', '-C', str(repo), 'rev-parse', 'HEAD:' + _HERMES_TRACKED_ADAPTER],
        capture_output=True, text=True, timeout=7, check=True,
    ).stdout.strip()
    current = _hermes_git_blob_sha((repo / _HERMES_TRACKED_ADAPTER).read_bytes())
    if current != sha:
        pytest.exit(
            f'Hermes adapter changed BEFORE pytest: HEAD {sha}, working tree {current}',
            returncode=1,
        )
    _HERMES_BASELINE_SHA = sha


@pytest.hookimpl(trylast=True)
def pytest_runtest_teardown(item, nextitem):
    import pathlib

    global _HERMES_DRIFT_REPORTED
    if _HERMES_DRIFT_REPORTED or _HERMES_BASELINE_SHA is None:
        return
    repo = pathlib.Path(__file__).resolve().parents[1]
    current = _hermes_git_blob_sha((repo / _HERMES_TRACKED_ADAPTER).read_bytes())
    if current != _HERMES_BASELINE_SHA:
        _HERMES_DRIFT_REPORTED = True
        pytest.fail(
            f'Hermes adapter tracked source mutated during/after {item.nodeid}: '
            f'HEAD={_HERMES_BASELINE_SHA}; working={current}',
            pytrace=False,
        )
