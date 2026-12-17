#!/usr/bin/env python3
"""Paired historical outcome comparison and nonexecuting experiment proposal."""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
from pathlib import Path
import sqlite3

SPEC = importlib.util.spec_from_file_location('consumer', Path(__file__).with_name('optiplex-prompt-evidence-consumer.py'))
assert SPEC and SPEC.loader
c = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(c)
MAX_RECEIPTS = 32


def wilson(successes, trials):
    if not 0 <= successes <= trials or trials <= 0:
        raise ValueError('trial_count')
    z = 1.959963984540054
    p = successes / trials
    den = 1 + z*z/trials
    center = (p + z*z/(2*trials))/den
    half = z*math.sqrt(p*(1-p)/trials+z*z/(4*trials*trials))/den
    return [max(0.0,center-half),min(1.0,center+half)]


def sign_test(wins, losses):
    n = wins+losses
    return min(1.0, 2*sum(math.comb(n,k) for k in range(min(wins,losses)+1))/2**n) if n else 1.0


def evaluate(raws):
    if not 1 <= len(raws) <= MAX_RECEIPTS:
        raise ValueError('receipt_count')
    with sqlite3.connect(':memory:') as db:
        c.init(db)
        for raw in raws:
            c.ingest(db,raw)
        ranking = c.rank(db)
        docs = [c.parse(row[0]) for row in db.execute('SELECT payload FROM prompt_receipts ORDER BY digest')]
    counts = {'literal_win':0,'baseline_win':0,'both_exact':0,'neither_exact':0}
    pairs = []
    for doc in docs:
        observations = {(r['target'],r['variant']):r for r in doc['evidence']['observations']}
        for target in ('OK','YES','NO'):
            a,b = [observations[target,v] for v in ('baseline','literal')]
            x,y = [r['exact_raw'] and r['stop_verified'] for r in (a,b)]
            category = 'both_exact' if x and y else 'baseline_win' if x else 'literal_win' if y else 'neither_exact'
            counts[category] += 1
            pairs.append({'receipt_sha256':doc['evidence_sha256'],'target':target,'outcome':category,'literal_minus_baseline_tokens':b['completion_tokens']-a['completion_tokens'],'literal_minus_baseline_ms':b['elapsed_ms']-a['elapsed_ms']})
    profiles = {}
    for name, data in ranking['profiles'].items():
        n = data['trials']
        profiles[name] = {**data,'exact_rate':data['exact_raw']/n,'mean_tokens':data['completion_tokens']/n,'mean_ms':data['elapsed_ms']/n,'wilson95_descriptive':wilson(data['exact_raw'],n)}
    a,b = profiles['baseline'],profiles['literal']
    # Descriptive accuracy-first preference, not a confidence-based promotion decision.
    preferred = ranking['observed_order'][0]
    proposal = {'schema':'fleet.next_prompt_experiment.v1','kind':'paired_replication','status':'PROPOSED_NOT_EXECUTED','strategies':['baseline','literal'],'case_order':[list(case) for case in c.q.CASES],'max_requests':len(c.q.CASES),'max_completion_tokens_per_request':c.q.MAX_TOKENS,'max_total_completion_tokens':len(c.q.CASES)*c.q.MAX_TOKENS,'temperature':0,'concurrency':1,'requires_explicit_execution_authorization':True,'preconditions':['same_runtime_model_and_artifact','idle_slots','resource_guard_pass','new_receipt_destination'],'stop_on':['identity_mismatch','request_failure','token_budget_violation','busy_runtime','failed_postcheck'],'fixed_order_limitation':True,'admission':'HOLD'}
    result = {'schema':'fleet.outcome_strategy_witness.v1','source':'untrusted_client_observations','input_receipts':len(raws),'distinct_receipts':len(docs),'receipt_ids':ranking['receipt_ids'],'profiles':profiles,'matched_pairs':len(pairs),'paired_counts':counts,'paired_observations':pairs,'literal_minus_baseline':{'exact_rate':b['exact_rate']-a['exact_rate'],'total_tokens':b['completion_tokens']-a['completion_tokens'],'total_ms':b['elapsed_ms']-a['elapsed_ms']},'sign_test_p_descriptive':sign_test(counts['literal_win'],counts['baseline_win']),'independence_assumption_verified':False,'descriptive_preference':preferred,'sample_floor_met':ranking['sample_floor_met'],'minimum_receipts_for_review':ranking['minimum_receipts_for_review'],'statistical_superiority_established':False,'source_authenticated':False,'promotion_authorized':False,'execution_authorized':False,'admission':'HOLD','next_experiment':proposal}
    return {'witness':result,'witness_sha256':c.q.digest(result)}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('receipts',nargs='+',type=Path)
    a = p.parse_args()
    if len(a.receipts)>MAX_RECEIPTS:
        raise ValueError('receipt_count')
    raws = []
    for path in a.receipts:
        with path.open('rb') as f:
            raws.append(f.read(c.MAX_BYTES+1))
    print(json.dumps(evaluate(raws),sort_keys=True))
    return 2


if __name__=='__main__':
    raise SystemExit(main())
