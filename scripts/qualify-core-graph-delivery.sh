#!/usr/bin/env bash
# Disposable Community graph only; never accept an external database address.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image="${1:-neo4j:5.26.0}"
case "$image" in
  neo4j:5.26.0|neo4j:5.26.30|neo4j:2026.08.1) ;;
  *) echo "unsupported qualification image" >&2; exit 3;;
esac
[[ "${ASSISTX_RUN_CORE_GRAPH_QUALIFICATION:-0}" == 1 ]] || {
  echo "explicit disposable qualification opt-in required" >&2; exit 3;
}
awk '/MemAvailable:/ {found=1; if ($2<4194304) exit 1} END {if (!found) exit 1}' /proc/meminfo
docker image inspect "$image" --format 'image={{.Id}}'
id=""
scratch="$(mktemp -d)"
cleanup() {
  if [[ -n "$id" ]]; then docker rm -f -v "$id" >/dev/null 2>&1 || true; fi
  rm -rf -- "$scratch"
}
trap cleanup EXIT
pass="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
id="$(docker run --pull=never --rm -d --memory=1536m --memory-swap=1536m --cpus=2 \
  -p 127.0.0.1::7687 -e NEO4J_AUTH="neo4j/$pass" \
  -e NEO4J_server_memory_heap_initial__size=256m \
  -e NEO4J_server_memory_heap_max__size=512m \
  -e NEO4J_server_memory_pagecache_size=128m "$image")"
port="$(docker port "$id" 7687/tcp | awk -F: '$1=="127.0.0.1"{print $2}')"
[[ "$port" =~ ^[0-9]+$ && "$port" -ge 1024 && "$port" -le 65535 ]]
cd "$ROOT"
# Use a clean environment. The only database credentials are ephemeral.
env -i PATH="$PATH" HOME="$scratch" PYTHONDONTWRITEBYTECODE=1 \
  PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONPATH="$ROOT/src:$ROOT/tests" \
  TEST_NEO4J_URI="bolt://127.0.0.1:$port" TEST_NEO4J_USER=neo4j \
  TEST_NEO4J_PASSWORD="$pass" ASSISTX_NATIVE_DISPOSABLE_GRAPH=1 \
  ASSISTX_NATIVE_TEST_NEO4J_URI="bolt://127.0.0.1:$port" \
  ASSISTX_NATIVE_TEST_NEO4J_PASSWORD="$pass" python3 -B - <<'PY'
import os
import time
import pytest
from neo4j import GraphDatabase

for attempt in range(45):
    try:
        with GraphDatabase.driver(os.environ["TEST_NEO4J_URI"],
                auth=("neo4j", os.environ["TEST_NEO4J_PASSWORD"]),
                connection_timeout=2, max_transaction_retry_time=0) as driver:
            with driver.session(database="neo4j") as session:
                row = session.run("CALL dbms.components() YIELD name,versions,edition WHERE name = 'Neo4j Kernel' RETURN versions,edition").single(strict=True)
                if row["edition"] != "community":
                    raise SystemExit("unexpected graph edition")
                print("Disposable graph:", row["versions"], row["edition"], flush=True)
        break
    except Exception:
        time.sleep(2)
else:
    raise SystemExit("disposable graph not ready")

required = {
    "test_graph_core_publication_once_and_rejects_revoked_generation",
    "test_graph_generation_writer_wins_before_delivery_lock",
    "test_real_graph_lost_ack_after_successful_commit",
    "test_real_graph_lost_ack_duplicate_relationship_stays_uncertain[run]",
    "test_real_graph_lost_ack_duplicate_relationship_stays_uncertain[memory]",
    "test_real_graph_completed_and_read_only",
    "test_native_owner_writer_concurrent_retries",
    "test_real_graph_import_replay_and_conflict",
    *{"test_real_graph_reject_incomplete_or_ambiguous_delivery[" + case + "]" for case in (
        "missing_run", "duplicate_run", "missing_outcome", "duplicate_group",
        "duplicate_relationship", "missing_event", "wrong_claim", "tampered_usage")},
}
class RequireRealGraph:
    def __init__(self):
        self.passed = set()
        self.skipped = []
    def pytest_runtest_logreport(self, report):
        if report.skipped:
            self.skipped.append(report.nodeid)
        if report.when == "call" and report.passed:
            self.passed.add(report.nodeid.rsplit("::", 1)[-1])
    def pytest_sessionfinish(self, session, exitstatus):
        missing = required - self.passed
        if missing or self.skipped:
            print("Real graph gate failed:", sorted(missing), "skips:", self.skipped)
            session.exitstatus = pytest.ExitCode.TESTS_FAILED

raise SystemExit(pytest.main(["-q", "-p", "no:cacheprovider",
    "tests/test_mobile_harness_delivery_neo4j.py",
    "tests/test_native_owner_writer_neo4j.py",
    "tests/test_local_review_observations.py",
    "tests/test_core_graph_delivery.py"], plugins=[RequireRealGraph()]))
PY
