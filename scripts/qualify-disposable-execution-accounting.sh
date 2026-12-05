#!/usr/bin/env bash
# Run only against a newly created isolated graph. No production credentials.
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
image="${1:-neo4j:5.26.30}"
case "$image" in
  neo4j:5.26.30|neo4j:2026.08.1|neo4j:5) ;;
  *) echo "unqualified disposable image" >&2; exit 3;;
esac
[[ "${KIPNERTER_RUN_DISPOSABLE_GRAPH:-0}" == 1 ]] || {
  echo "explicit disposable graph opt-in required" >&2; exit 3;
}
awk '/MemAvailable:/ { if ($2<4194304) exit 1 }' /proc/meminfo || {
  echo "insufficient memory headroom for disposable graph" >&2; exit 3;
}
docker image inspect "$image" --format 'image={{.Id}}'
id=""
cleanup() {
  if [[ -n "$id" ]]; then
    docker rm -f -v "$id" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT
id="$(docker run --pull=never --rm -d --memory=1536m --memory-swap=1536m --cpus=1.5 \
  -p 127.0.0.1::7687 -e NEO4J_AUTH=neo4j/synthetic-kipnerter-test-only \
  -e NEO4J_server_memory_heap_initial__size=256m \
  -e NEO4J_server_memory_heap_max__size=384m \
  -e NEO4J_server_memory_pagecache_size=128m "$image")"
port="$(docker port "$id" 7687/tcp | awk -F: '$1=="127.0.0.1"{print $2}')"
[[ "$port" =~ ^[0-9]+$ && "$port" -ge 20000 && "$port" -le 65535 ]]
export KIPNERTER_DISPOSABLE_GRAPH_TEST=1
export KIPNERTER_DISPOSABLE_GRAPH_URI="bolt://127.0.0.1:$port"
python3 - <<'PY'
import os,time
from neo4j import GraphDatabase
for _ in range(30):
    try:
        with GraphDatabase.driver(os.environ["KIPNERTER_DISPOSABLE_GRAPH_URI"],
                auth=("neo4j","synthetic-kipnerter-test-only"),
                connection_timeout=2,max_transaction_retry_time=0) as d:
            d.verify_connectivity()
            with d.session(database="neo4j") as s:
                result=s.run("CALL dbms.components() YIELD versions,edition RETURN versions,edition").single().data()
                if result["edition"]!="community":
                    raise SystemExit("unexpected producer edition")
                print("server",result)
        break
    except Exception:
        time.sleep(2)
else:
    raise SystemExit("disposable database not ready")
PY
cd "$ROOT"
PYTHONPATH="$ROOT/src:$ROOT/tests" python3 -m pytest -q -s --disable-warnings \
  tests/test_disposable_execution_accounting.py
