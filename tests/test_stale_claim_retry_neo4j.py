"""Real transaction qualification, exclusively on an explicit empty disposable graph."""
import os

import pytest
from assistx.stale_claim_retry import reap_stale_claims


@pytest.fixture
def graph():
    from neo4j import GraphDatabase
    uri = os.environ.get('ASSISTX_NATIVE_TEST_NEO4J_URI', '')
    if os.environ.get('ASSISTX_NATIVE_DISPOSABLE_GRAPH') != '1' or not uri.startswith('bolt://127.0.0.1:'):
        pytest.skip('explicit disposable loopback graph required')
    password = os.environ.get('ASSISTX_NATIVE_TEST_NEO4J_PASSWORD')
    driver = GraphDatabase.driver(uri, auth=('neo4j', password) if password else None)
    try:
        with driver.session(database='neo4j') as session:
            assert session.run('MATCH (n) RETURN count(n) AS n').single()['n'] == 0
            assert session.run('SHOW CONSTRAINTS YIELD name RETURN count(*) AS n').single()['n'] == 0
            session.run("CREATE (:StaleClaimDisposableMarker {key:'fixture-only'})").consume()
            try:
                yield session
            finally:
                assert session.run("MATCH (:StaleClaimDisposableMarker {key:'fixture-only'}) RETURN count(*) AS n").single()['n'] == 1
                session.run("MATCH (n) WHERE n:StaleClaimDisposableMarker OR (n:Task AND n.stale_retry_fixture=true) DETACH DELETE n").consume()
    finally:
        driver.close()


def test_real_retry_boundary(graph, monkeypatch):
    monkeypatch.setenv('ASSISTX_STALE_SIGNAL_MAX_ATTEMPTS', '8')
    monkeypatch.setenv('STALE_CLAIM_REAP_SECONDS','600')
    graph.run('''
    UNWIND [{id:'exhausted',kind:'signal_request',status:'CLAIMED',execution_attempt:8,lease_expires_at_ts:1},
            {id:'below',kind:'signal_request',status:'CLAIMED',execution_attempt:7,lease_expires_at_ts:1},
            {id:'active',kind:'signal_request',status:'CLAIMED',execution_attempt:172,lease_expires_at_ts:9999999999999},
            {id:'other',kind:'fleet_workload',status:'CLAIMED',execution_attempt:99,lease_expires_at_ts:1},
            {id:'passive',kind:'signal_request',status:'CLAIMED_PASSIVE',execution_attempt:99,passive_claim_expires_at_ts:1},
            {id:'done',kind:'signal_request',status:'DONE',execution_attempt:172,lease_expires_at_ts:1}] AS p
    CREATE (t:Task) SET t=p,t.stale_retry_fixture=true
    ''').consume()
    result = reap_stale_claims(graph)
    assert result['reaped'] == 4 and result['retry_held'] == 1
    rows={r['id']: (r['status'],r['held'],r['attempt']) for r in graph.run('''
    MATCH (t:Task {stale_retry_fixture:true}) RETURN t.id AS id,t.status AS status,
        coalesce(t.stale_claim_retry_hold,false) AS held,t.execution_attempt AS attempt
    ''')}
    assert rows == {'active':('CLAIMED',False,172),'below':('READY',False,7),
                    'done':('DONE',False,172),'exhausted':('REVIEW',True,8),
                    'other':('READY',False,99),'passive':('READY',False,99)}
    result=reap_stale_claims(graph)
    assert result['reaped']==0 and result['retry_held']==0
