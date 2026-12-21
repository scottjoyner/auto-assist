"""Historical-only checkpoint qualification; no production or archive writes.
Run with the separately compiled native receiver and the existing Phase157
archive. Coordinator-derived pins are local test evidence, not signed trust.
"""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from assistx.core_numeric_answer import HistoricalNumericPublication, canonical_archive, sha

PLAN_PIN = 'af1be19f28324cd64b18fe769ebe1d7cfdccf76c21162c8e2998e0019aa5e519'


def qualify(receiver, archive):
    plan = (archive / 'source-plan.json').read_bytes()
    assert sha(plan) == PLAN_PIN
    manifest = {line.split()[1].lstrip('*'): line.split()[0] for line in (archive / 'SHA256SUMS').read_text().splitlines()}
    assert len(manifest) == 52 and all(sha((archive / name).read_bytes()) == digest for name, digest in manifest.items())
    entries, ids = [], {}
    for c in json.loads(plan)['cases']:
        case = c['id']; name = case + '.receipt.json'; rb = (archive / name).read_bytes()
        if json.loads(rb)['origin'] != 'MODEL_WITH_EXACT_NUMERIC_GATE':
            continue
        wire = (archive / (case + '.request.json')).read_bytes()
        raw = (archive / (case + '.response.json')).read_bytes()
        v = HistoricalNumericPublication(plan, PLAN_PIN, case, 'deathstar-lfm3-omni-2b-q8-rx480', rb, manifest[name]).build(wire, raw)
        entries.append(dict(receipt=v, receipt_sha256=sha(canonical_archive(v))))
        ids[case] = v['publication_id']
    def q(id, op, *args):
        return dict(id=id, operation=op, inputs=[dict(publication_id=ids[c], field=f) for c,f in args])
    queries = [q('phase66-groups','sum',*[('group-66-'+x,'total') for x in ('1','5','15','30')]),
               q('phase66-events','sum',*[('group-66-'+x,'events') for x in ('1','5','15','30')]),
               q('phase-total','sum',('phase-66','total'),('phase-69','total')),
               q('phase-events','sum',('phase-66','events'),('phase-69','events')),
               q('strict-other','sum',('all-counts','strict'),('all-counts','other')),
               q('group-diff','difference',('group-66-5','events'),('group-66-15','events')),
               q('equal-count','equal',('group-69-1','total'),('phase-69','total')),
               q('greater-count','greater',('all-counts','total'),('absent-group','total'))]
    b = dict(schema='eapr.historical_numeric_index.v1',production_admission=False,entries=entries,queries=queries)
    def run(bundle, checkpoint=None, pin=None):
        raw = canonical_archive(bundle)
        if checkpoint is None:
            args=[receiver,'--index',sha(raw)]
        else:
            args=[receiver,'--reuse',sha(raw),pin or sha(canonical_archive(checkpoint))]
            raw=canonical_archive(dict(bundle=bundle,checkpoint=checkpoint))
        return subprocess.run(args,input=raw,capture_output=True,timeout=8)
    def accepted(r):
        assert r.returncode == 0, r.stderr.decode()
        return json.loads(r.stdout)
    def persist(path, data):
        with path.open('xb') as f:
            f.write(data);f.flush();os.fsync(f.fileno())
    cold = accepted(run(b)); assert cold['native_dispatches']==32 and cold['reused_queries']==0
    assert [x['value'] for x in cold['results']]==[189,108,218,120,218,9,True,True]
    with tempfile.TemporaryDirectory(prefix='historical-numeric-index-') as tmp:
        root=Path(tmp);checkpoint=root/'checkpoint.json';bundle=root/'bundle.json'
        persist(checkpoint,canonical_archive(cold));persist(bundle,canonical_archive(b))
        pin=sha(checkpoint.read_bytes());source_pin=sha(bundle.read_bytes())
        reopened=json.loads(checkpoint.read_bytes());original=json.loads(bundle.read_bytes())
        hot=accepted(run(original,reopened,pin));assert hot['native_dispatches']==0 and hot['reused_queries']==8 and hot['results']==cold['results']
        changed=copy.deepcopy(original)
        changed['queries'][0]['inputs'][0]=dict(publication_id=ids['absent-group'],field='total')
        changed['queries'][7]['inputs'][1]=dict(publication_id=ids['group-66-1'],field='strict')
        sparse=accepted(run(changed,reopened,pin));assert sparse['native_dispatches']==8 and sparse['reused_queries']==6
        assert sparse['results'][0]['value']==130 and sparse['results'][7]['value'] is True
        assert sparse['results'][7]['computation_sha256']!=cold['results'][7]['computation_sha256']
        assert sparse['results']==accepted(run(changed))['results']
        assert all(sparse['results'][i]==cold['results'][i] for i in range(1,7))
        # Negative controls: pins supplied separately; structural controls use
        # deliberately re-pinned synthetic bad checkpoints, not real authority.
        negatives=0
        assert run(original,reopened,'0'*64).returncode==1;negatives+=1
        for edit in [lambda x:x.update(engine_sha256='0'*64),
                     lambda x:x.update(production_admission=True),
                     lambda x:x['results'][0].update(value=-1),
                     lambda x:x['results'].append(x['results'][0]),
                     lambda x:x['results'][0]['native'].pop()]:
            bad=copy.deepcopy(reopened);edit(bad)
            assert run(original,bad).returncode==1;negatives+=1
        # A changed query with a missing dependency cannot reuse a prior value.
        missing=copy.deepcopy(original);missing['queries'][0]['inputs'][0]['publication_id']='0'*64
        assert run(missing,reopened,pin).returncode==1;negatives+=1
        assert sha(checkpoint.read_bytes())==pin and sha(bundle.read_bytes())==source_pin
        print(json.dumps(dict(receipts=len(entries),cold_dispatches=32,unchanged_dispatches=0,unchanged_reused=8,
            sparse_dispatches=8,sparse_reused=6,full_recompute_parity=True,negative_denials=negatives,
            unchanged_source_files=True,checkpoint_sha256=pin,engine_sha256=cold['engine_sha256'],
            historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))

    qualify_dag(b, ids, run, accepted, persist, receiver)


def qualify_dag(base, ids, run, accepted, persist, receiver):
    """A bounded topological graph with shared parents and converging paths."""
    def leaf(case,field):return dict(publication_id=ids[case],field=field)
    def parent(id):return dict(derived_query=id)
    def q(id,operation,*inputs):return dict(id=id,operation=operation,inputs=list(inputs))
    b=copy.deepcopy(base)
    b['queries'] += [q('derived-total','sum',parent('phase66-groups'),leaf('phase-69','total')),
        q('derived-gap','difference',parent('phase66-groups'),parent('phase66-events')),
        q('diamond','difference',parent('derived-total'),parent('derived-gap')),
        q('diamond-compare','greater',parent('diamond'),leaf('all-counts','strict')),
        q('independent-sum','sum',parent('phase-total'),parent('phase-events')),
        q('independent-diff','difference',parent('independent-sum'),parent('strict-other'))]
    cold=accepted(run(b));assert cold['native_dispatches']==56 and cold['reused_queries']==0
    assert [r['value'] for r in cold['results'][8:]]==[218,81,137,True,338,120]
    old={r['id']:r for r in cold['results']}
    assert old['diamond']['inputs'][0]['computation_sha256']==old['derived-total']['computation_sha256']
    assert old['diamond']['inputs'][1]['computation_sha256']==old['derived-gap']['computation_sha256']
    with tempfile.TemporaryDirectory(prefix='historical-numeric-dag-') as tmp:
        checkpoint=Path(tmp)/'checkpoint.json';persist(checkpoint,canonical_archive(cold));pin=sha(checkpoint.read_bytes());saved=json.loads(checkpoint.read_bytes())
        hot=accepted(run(b,saved,pin));assert hot['reused_queries']==14 and hot['native_dispatches']==0 and hot['results']==cold['results']
        changed=copy.deepcopy(b);changed['queries'][0]['inputs'][0]=leaf('absent-group','total')
        sparse=accepted(run(changed,saved,pin));new={r['id']:r for r in sparse['results']}
        assert sparse['native_dispatches']==20 and sparse['reused_queries']==9
        affected={'phase66-groups','derived-total','derived-gap','diamond','diamond-compare'}
        assert {k for k in new if new[k]!=old[k]}==affected
        assert [new[k]['value'] for k in ['phase66-groups','derived-total','derived-gap','diamond','diamond-compare']]==[130,159,22,137,True]
        assert sparse['results']==accepted(run(changed))['results']
        same=copy.deepcopy(b);same['queries'][2]['inputs'][1]=leaf('group-69-1','total')
        prov=accepted(run(same,saved,pin));assert prov['native_dispatches']==12 and prov['reused_queries']==11
        assert [r['value'] for r in prov['results']]==[r['value'] for r in cold['results']]
        assert {r['id'] for r in prov['results'] if r!=old[r['id']]}=={'phase-total','independent-sum','independent-diff'}
        assert prov['results']==accepted(run(same))['results']
        negative=0
        for edit in [lambda x:x['queries'][8]['inputs'].__setitem__(0,parent('derived-total')),
                     lambda x:x['queries'][8]['inputs'].__setitem__(0,parent('diamond')),
                     lambda x:x['queries'][8]['inputs'].__setitem__(0,parent('unknown')),
                     lambda x:x['queries'][8]['inputs'].__setitem__(0,parent('equal-count')),
                     lambda x:x['queries'][8]['inputs'].__setitem__(1,parent('phase66-groups')),
                     lambda x:x['queries'][8]['inputs'][0].update(field='value'),
                     lambda x:x['queries'].pop(0)]:
            bad=copy.deepcopy(b);edit(bad);r=run(bad,saved,pin);assert r.returncode==1 and not r.stdout,r;negative+=1
        deep=copy.deepcopy(b);previous='diamond'
        for i in range(33):
            id=f'depth-{i}';deep['queries'].append(q(id,'sum',parent(previous),leaf('absent-group','total')));previous=id
        r=run(deep);assert r.returncode==1 and b'derived depth bounds' in r.stderr and not r.stdout;negative+=1
        assert sha(checkpoint.read_bytes())==pin
        print(json.dumps(dict(dag_queries=14,cold_dispatches=56,unchanged_dispatches=0,unchanged_reused=14,
            sparse_dispatches=20,sparse_reused=9,provenance_only_dispatches=12,provenance_only_reused=11,
            changed_descendant_ids=sorted(affected),diamond_value_unchanged=True,full_recompute_parity=True,
            negative_denials=negative,checkpoint_sha256=pin,historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))

    qualify_subgraphs(b,cold,receiver,persist)
    qualify_reconciliation(b,cold,ids,run,accepted,receiver,persist)


def qualify_subgraphs(bundle,cold,receiver,persist):
    from historical_numeric_subgraph import export_packet
    b=canonical_archive(bundle);c=canonical_archive(cold);by_id={r['id']:r for r in cold['results']}
    targets=[q['id'] for q in bundle['queries']]
    full=export_packet(b,sha(b),c,sha(c),targets)
    runner=Path(__file__).with_name('historical_numeric_subgraph.py')
    def receive(raw,pin):
        return subprocess.run([sys.executable,'-B',str(runner),receiver,pin],input=raw,capture_output=True,timeout=20)
    results=[]
    with tempfile.TemporaryDirectory(prefix='historical-subgraph-') as tmp:
        for i,(selected,count) in enumerate([(['diamond-compare'],6),(['independent-diff'],5),(['group-diff'],1),(['diamond-compare','independent-diff'],11)]):
            raw=export_packet(b,sha(b),c,sha(c),selected);path=Path(tmp)/f'packet-{i}.json';persist(path,raw);pin=sha(raw)
            r=receive(path.read_bytes(),pin);assert r.returncode==0,r.stderr
            received=json.loads(r.stdout);assert received['native_dispatches']==4*count and len(received['results'])==count
            assert all(row==by_id[row['id']] for row in received['results']) and received['targets']==selected
            assert path.read_bytes()==raw
            results.append(dict(targets=selected,source_receipts=received['source_receipts'],queries=count,dispatches=4*count,packet_bytes=len(raw),full_packet_bytes=len(full)))
        packet=json.loads(export_packet(b,sha(b),c,sha(c),['diamond-compare']));neg=0
        def denied(x,pin=None):
            raw=canonical_archive(x);r=receive(raw,pin or sha(raw));assert r.returncode==1 and not r.stdout,r
        denied(packet,'0'*64);neg+=1
        for edit in [lambda x:x.update(production_admission=True),lambda x:x.update(engine_sha256='0'*64),
                     lambda x:x['bundle']['queries'].pop(0),lambda x:x['bundle']['entries'].pop(0),
                     lambda x:x['expected'][0].update(computation_sha256='0'*64),lambda x:x['targets'].append('missing'),
                     lambda x:x['bundle']['entries'].append(copy.deepcopy(x['bundle']['entries'][0])),
                     lambda x:x['bundle']['queries'].append(copy.deepcopy(bundle['queries'][5]))]:
            bad=copy.deepcopy(packet);edit(bad);denied(bad);neg+=1
        print(json.dumps(dict(subgraph_transfers=results,negative_denials=neg,independent_process=True,
            historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))

    qualify_deltas(bundle,cold,receiver,persist)


def qualify_deltas(bundle,cold,receiver,persist):
    from historical_numeric_subgraph import export_packet,export_delta,reconstruct_delta
    b=canonical_archive(bundle);c=canonical_archive(cold)
    def packet(targets):return export_packet(b,sha(b),c,sha(c),targets)
    diamond=packet(['diamond-compare']);independent=packet(['independent-diff']);combined=packet(['diamond-compare','independent-diff']);single=packet(['group-diff']);full=packet([q['id'] for q in bundle['queries']])
    runner=Path(__file__).with_name('historical_numeric_subgraph.py');rows=[]
    with tempfile.TemporaryDirectory(prefix='historical-delta-') as tmp:
        for i,(label,base,target) in enumerate([('diamond-to-combined',diamond,combined),('independent-to-combined',independent,combined),('combined-to-full',combined,full),('full-to-single',full,single),('unchanged',diamond,diamond)]):
            path=Path(tmp)/f'base-{i}.json';persist(path,base);bp=sha(base);tp=sha(target);delta=export_delta(base,bp,target,tp);dp=sha(delta)
            assert reconstruct_delta(base,bp,delta,dp,tp)==target
            r=subprocess.run([sys.executable,'-B',str(runner),'--delta',receiver,str(path),bp,dp,tp],input=delta,capture_output=True,timeout=20)
            assert r.returncode==0,r.stderr;received=json.loads(r.stdout);assert received['packet_sha256']==tp
            assert path.read_bytes()==base
            d=json.loads(delta);n=len(d['new_entries']);total=len(json.loads(target)['bundle']['entries'])
            rows.append(dict(case=label,target_bytes=len(target),delta_bytes=len(delta),new_receipts=n,reused_receipts=total-n,native_dispatches=received['native_dispatches']))
        bp=sha(diamond);tp=sha(combined);delta=export_delta(diamond,bp,combined,tp);d=json.loads(delta);negative=0
        for edit in [lambda x:x.update(base_packet_sha256='0'*64),lambda x:x.update(target_packet_sha256='0'*64),
                     lambda x:x.update(production_admission=True),lambda x:x['new_entries'].pop(),
                     lambda x:x['new_entries'].append(copy.deepcopy(x['new_entries'][0])),
                     lambda x:x['new_entries'][0]['receipt'].update(answer='{}'),
                     lambda x:x['skeleton']['bundle']['entries'].reverse(),
                     lambda x:x['skeleton'].update(engine_sha256='0'*64)]:
            bad=copy.deepcopy(d);edit(bad);raw=canonical_archive(bad)
            try:reconstruct_delta(diamond,bp,raw,sha(raw),tp)
            except ValueError:negative+=1
            else:raise AssertionError('invalid delta accepted')
        for base,base_pin,delta_pin,target_pin in [(independent,bp,sha(delta),tp),(diamond,bp,'0'*64,tp),(diamond,bp,sha(delta),'0'*64)]:
            try:reconstruct_delta(base,base_pin,delta,delta_pin,target_pin)
            except ValueError:negative+=1
            else:raise AssertionError('invalid pin accepted')
        print(json.dumps(dict(delta_transfers=rows,negative_denials=negative,exact_reconstruction=True,independent_process=True,
              historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))

    qualify_cached_deltas(bundle,cold,receiver,persist)


def qualify_cached_deltas(bundle,cold,receiver,persist):
    from historical_numeric_subgraph import export_packet,export_delta,receive_packet
    b=canonical_archive(bundle);c=canonical_archive(cold);runner=Path(__file__).with_name('historical_numeric_subgraph.py')
    def packet(targets):return export_packet(b,sha(b),c,sha(c),targets)
    diamond=packet(['diamond-compare']);independent=packet(['independent-diff']);combined=packet(['diamond-compare','independent-diff']);single=packet(['group-diff']);full=packet([q['id'] for q in bundle['queries']])
    rows=[];checkpoints={}
    with tempfile.TemporaryDirectory(prefix='historical-cached-delta-') as tmp:
        def send(base,target,checkpoint,checkpoint_pin=None):
            bp=sha(base);tp=sha(target);delta=export_delta(base,bp,target,tp);dp=sha(delta);cp=checkpoint_pin or sha(checkpoint)
            # Each test has unique files; no mutable cache alias or shared DB.
            with tempfile.TemporaryDirectory(dir=tmp) as d:
                base_path=Path(d)/'base';cp_path=Path(d)/'checkpoint';persist(base_path,base);persist(cp_path,checkpoint)
                r=subprocess.run([sys.executable,'-B',str(runner),'--cached-delta',receiver,str(base_path),bp,dp,tp,str(cp_path),cp],input=delta,capture_output=True,timeout=20)
                assert base_path.read_bytes()==base and cp_path.read_bytes()==checkpoint
                return r,len(delta)
        for label,base,target,reused,dispatches in [('diamond-to-combined',diamond,combined,6,20),('independent-to-combined',independent,combined,5,24),('combined-to-full',combined,full,11,12),('full-to-single',full,single,1,0),('unchanged',diamond,diamond,6,0)]:
            if sha(base) not in checkpoints:
                checkpoints[sha(base)]=canonical_archive(receive_packet(base,sha(base),receiver,include_checkpoint=True)['checkpoint'])
            r,size=send(base,target,checkpoints[sha(base)]);assert r.returncode==0,r.stderr
            out=json.loads(r.stdout);fresh=receive_packet(target,sha(target),receiver)
            assert out['results']==fresh['results'] and out['reused_queries']==reused and out['native_dispatches']==dispatches
            assert out['checkpoint']['results']==fresh['results']
            rows.append(dict(case=label,delta_bytes=size,target_bytes=len(target),native_dispatches=dispatches,full_dispatches=fresh['native_dispatches'],reused_queries=reused))
            checkpoints[sha(target)]=canonical_archive(out['checkpoint'])
        # Actual chained cache receipt: the combined checkpoint was obtained
        # from synchronization, then served as the base of the full graph.
        cp=checkpoints[sha(diamond)];negative=0
        for bad,pin in [(cp,'0'*64),(checkpoints[sha(independent)],None)]:
            r,_=send(diamond,combined,bad,pin);assert r.returncode==1 and not r.stdout;negative+=1
        for edit in [lambda x:x.update(bundle_sha256='0'*64),lambda x:x.update(engine_sha256='0'*64),
                     lambda x:x.update(production_admission=True),lambda x:x['results'][0].update(value=-1),
                     lambda x:x['results'].pop(),lambda x:x['results'].reverse()]:
            bad=json.loads(cp);edit(bad);r,_=send(diamond,combined,canonical_archive(bad));assert r.returncode==1 and not r.stdout;negative+=1
        print(json.dumps(dict(cached_delta_transfers=rows,negative_denials=negative,chained_checkpoint=True,full_recompute_parity=True,
            independent_process=True,historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))


def qualify_reconciliation(bundle,cold,ids,run,accepted,receiver,persist):
    from historical_numeric_subgraph import export_packet,receive_packet,reconcile_checkpoints
    def packet(b,c,targets):
        raw=canonical_archive(b);cp=canonical_archive(c);return export_packet(raw,sha(raw),cp,sha(cp),targets)
    def base(raw):
        cp=canonical_archive(receive_packet(raw,sha(raw),receiver,include_checkpoint=True)['checkpoint'])
        return raw,sha(raw),cp,sha(cp)
    target=packet(bundle,cold,[q['id'] for q in bundle['queries']]);pin=sha(target)
    diamond=base(packet(bundle,cold,['diamond-compare']));independent=base(packet(bundle,cold,['independent-diff']));single=base(packet(bundle,cold,['group-diff']));overlap=base(packet(bundle,cold,['diamond-compare','independent-diff']))
    changed=copy.deepcopy(bundle);changed['queries'][2]['inputs'][1]=dict(publication_id=ids['group-69-1'],field='total')
    variant_cold=accepted(run(changed));assert [r['value'] for r in variant_cold['results']]==[r['value'] for r in cold['results']]
    variant=base(packet(changed,variant_cold,['independent-diff']))
    fresh=receive_packet(target,pin,receiver);assert fresh['native_dispatches']==56
    rows=[]
    with tempfile.TemporaryDirectory(prefix='historical-reconcile-') as tmp:
        # Save each independently generated base and reopen exact bytes. No shared mutable state.
        def reopen(bases):
            out=[]
            with tempfile.TemporaryDirectory(dir=tmp) as folder:
                for i,(raw,bp,cp,cpin) in enumerate(bases):
                    p=Path(folder)/f'base-{i}';q=Path(folder)/f'checkpoint-{i}';persist(p,raw);persist(q,cp)
                    out.append((p.read_bytes(),bp,q.read_bytes(),cpin))
                result=reconcile_checkpoints(target,pin,out,receiver)
                assert all(sha((Path(folder)/f'base-{i}').read_bytes())==x[1] and sha((Path(folder)/f'checkpoint-{i}').read_bytes())==x[3] for i,x in enumerate(bases))
                return result
        for label,bases,reused,conflicts,excluded in [('disjoint',[diamond,independent],11,0,0),('overlap',[diamond,overlap],11,0,0),('three-bases',[diamond,independent,single],12,0,0),('stale-provenance',[diamond,variant],8,0,3),('conflicting-versions',[diamond,variant,independent],11,3,3)]:
            r=reopen(bases);assert r['results']==fresh['results'] and r['reused_queries']==reused and r['native_dispatches']==4*(14-reused),label
            rec=r['reconciliation'];assert rec['eligible_queries']==reused and len(rec['conflicting_logical_ids'])==conflicts and rec['nonmatching_versions']==excluded,label
            reverse=reopen(list(reversed(bases)));assert reverse==r,label
            rows.append(dict(case=label,bases=len(bases),reused_queries=reused,native_dispatches=r['native_dispatches'],conflicting_logical_ids=rec['conflicting_logical_ids'],excluded_versions=excluded))
        negatives=0
        def denied(bases,tp=pin):
            nonlocal negatives
            try:reconcile_checkpoints(target,tp,bases,receiver)
            except ValueError:negatives+=1
            else:raise AssertionError('invalid reconciliation accepted')
        denied([diamond,diamond]);denied([]);denied([diamond],'0'*64)
        a,bp,c,cp=independent
        denied([diamond,(a,bp,c,'0'*64)]);denied([diamond,(a,'0'*64,c,cp)])
        denied([diamond,(a,bp,variant[2],variant[3])])
        for edit in [lambda x:x.update(engine_sha256='0'*64),lambda x:x.update(production_admission=True),lambda x:x['results'][0].update(value=-1),lambda x:x['results'].pop()]:
            bad=json.loads(c);edit(bad);raw=canonical_archive(bad);denied([diamond,(a,bp,raw,sha(raw))])
        print(json.dumps(dict(reconciliation_cases=rows,negative_denials=negatives,order_independent=True,full_recompute_parity=True,independent_process=True,historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))

    qualify_registry(target,diamond,independent,variant,single,overlap,receiver,persist)


def qualify_registry(target,diamond,independent,variant,single,overlap,receiver,persist):
    import sqlite3
    import multiprocessing as mp
    from historical_numeric_registry import create,inspect,add_root,merge
    runner=Path(__file__).with_name('historical_numeric_registry.py')
    with tempfile.TemporaryDirectory(prefix='historical-registry-') as tmp:
        path=Path(tmp)/'registry.db';head=create(path);roots=[]
        for raw,pin,_,_ in (diamond,independent,variant):
            r=add_root(path,head,raw,pin,receiver);assert r['inserted'];roots.append(r['version_id']);head=r['head']
        before_merge=path.read_bytes();old_head=head
        m=merge(path,head,target,sha(target),roots,receiver);head=m['head']
        assert m['inserted'] and m['native_dispatches']==12 and m['reused_queries']==11 and len(m['reconciliation']['conflicting_logical_ids'])==3
        view=inspect(path,head);assert len(view['versions'])==4 and view['versions'][-1]['parents']==sorted(roots)
        child=subprocess.run([sys.executable,'-B',str(runner),'inspect',str(path),head],capture_output=True,timeout=15)
        assert child.returncode==0 and json.loads(child.stdout)==view,child.stderr
        saved=path.read_bytes();dup=merge(path,head,target,sha(target),list(reversed(roots)),receiver)
        assert not dup['inserted'] and dup['version_id']==m['version_id'] and dup['head']==head and path.read_bytes()==saved
        neg=0
        def denied(fn):
            nonlocal neg
            try:fn()
            except (ValueError,FileExistsError):neg+=1
            else:raise AssertionError('registry control accepted')
        denied(lambda:create(path));denied(lambda:inspect(path,old_head));denied(lambda:inspect(path,'0'*64))
        denied(lambda:merge(path,head,target,sha(target),['f'*64],receiver));denied(lambda:merge(path,head,target,sha(target),[roots[0],roots[0]],receiver))
        denied(lambda:add_root(path,head,single[0],'0'*64,receiver));assert path.read_bytes()==saved
        rollback=Path(tmp)/'older.db';persist(rollback,before_merge);denied(lambda:inspect(rollback,head));assert len(inspect(rollback,old_head)['versions'])==3
        altered=Path(tmp)/'altered.db';persist(altered,saved)
        with sqlite3.connect(altered) as c:c.execute('UPDATE versions SET checkpoint=? WHERE seq=1',(b'{}',))
        denied(lambda:inspect(altered,head))
        # Two independently executing writers compete using one pinned head.
        ctx=mp.get_context('fork');barrier=ctx.Barrier(2);queue=ctx.Queue()
        def contender(raw,pin):
            barrier.wait(timeout=10)
            try:queue.put(('accepted',add_root(path,head,raw,pin,receiver)))
            except ValueError as e:queue.put(('denied',str(e)))
        workers=[ctx.Process(target=contender,args=(x[0],x[1])) for x in (single,overlap)]
        for w in workers:w.start()
        outcomes=[queue.get(timeout=25) for w in workers]
        for w in workers:w.join(10);assert w.exitcode==0
        winners=[r for tag,r in outcomes if tag=='accepted'];losers=[r for tag,r in outcomes if tag=='denied']
        assert len(winners)==len(losers)==1 and 'head mismatch' in losers[0],outcomes
        final_head=winners[0]['head'];final=inspect(path,final_head);assert len(final['versions'])==5 and final['versions'][:4]==view['versions']
        child=subprocess.run([sys.executable,'-B',str(runner),'inspect',str(path),final_head],capture_output=True,timeout=15)
        assert child.returncode==0 and json.loads(child.stdout)==final
        print(json.dumps(dict(registry_versions=5,root_versions=4,merge_versions=1,conflicting_versions_preserved=3,
            native_dispatches=m['native_dispatches'],reused_queries=m['reused_queries'],idempotent_merge=True,
            restart_parity=True,concurrent_winners=1,stale_writers_denied=1,negative_denials=neg,
            external_head_sha256=final_head,historical_only=True,production_admission=False,new_model_calls=0),sort_keys=True))

        qualify_signed_ancestry(path,final_head,final,m['version_id'],old_head,rollback)


def qualify_signed_ancestry(path,head,view,target,old_head,rollback):
    from historical_registry_ancestry import export_ancestry,statement,verify_ancestry,DOMAIN
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives.serialization import Encoding,PublicFormat
    # Explicitly test-only authority; no key file or service provisioning.
    key=Ed25519PrivateKey.generate();pub=key.public_key().public_bytes(Encoding.Raw,PublicFormat.Raw)
    rid=sha(b'isolated historical registry qualification');nonce=os.urandom(32).hex()
    signed=statement(rid,head,len(view['versions']),nonce);sig=key.sign(DOMAIN+canonical_archive(signed))
    proof=export_ancestry(path,head,target);pin=sha(proof)
    def check(raw=proof,proof_pin=pin,body=signed,signature=sig,public=pub,challenge=nonce,minimum=5,wanted=target):
        return verify_ancestry(raw,proof_pin,body,signature,public,registry_id=rid,nonce=challenge,minimum_sequence=minimum,expected_target=wanted)
    got=check();assert len(got['ancestry'])==4 and got['target']==target and not got['payload_availability_verified']
    # Separate process receives public key, proof and signed challenge only.
    script="from historical_registry_ancestry import verify_ancestry; from historical_numeric_subgraph import canonical_archive; import json,sys; x=json.load(sys.stdin); print(canonical_archive(verify_ancestry(bytes.fromhex(x['proof']),x['pin'],x['body'],bytes.fromhex(x['sig']),bytes.fromhex(x['pub']),registry_id=x['rid'],nonce=x['nonce'],minimum_sequence=5,expected_target=x['target'])).decode(),end='')"
    env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parent)+os.pathsep+os.environ.get('PYTHONPATH','')}
    wire=canonical_archive(dict(proof=proof.hex(),pin=pin,body=signed,sig=sig.hex(),pub=pub.hex(),rid=rid,nonce=nonce,target=target))
    r=subprocess.run([sys.executable,'-B','-c',script],input=wire,capture_output=True,env=env,timeout=10);assert r.returncode==0 and json.loads(r.stdout)==got,r.stderr
    negative=0
    def denied(**kwargs):
        nonlocal negative
        try:check(**kwargs)
        except ValueError:negative+=1
        else:raise AssertionError('invalid ancestry accepted')
    denied(challenge=os.urandom(32).hex());denied(public=Ed25519PrivateKey.generate().public_key().public_bytes(Encoding.Raw,PublicFormat.Raw))
    denied(signature=bytes([sig[0]^1])+sig[1:]);denied(minimum=6);denied(proof_pin='0'*64);denied(wanted=view['versions'][0]['id'])
    for edit in [lambda x:x['events'].pop(),lambda x:x['events'].reverse(),lambda x:x['events'][-1]['version'].update(production_admission=True),lambda x:x['events'][3]['version'].update(parents=[])]:
        p=json.loads(proof);edit(p);raw=canonical_archive(p);denied(raw=raw,proof_pin=sha(raw))
    old_target=view['versions'][0]['id'];old=export_ancestry(rollback,old_head,old_target);old_signed=statement(rid,old_head,3,nonce);old_sig=key.sign(DOMAIN+canonical_archive(old_signed));denied(raw=old,proof_pin=sha(old),body=old_signed,signature=old_sig,wanted=old_target)
    print(json.dumps(dict(signed_head_verified=True,public_key_only_receiver=True,ancestry_versions=4,head_sequence=5,negative_denials=negative,proof_bytes=len(proof),historical_only=True,production_admission=False,payload_availability_verified=False,new_model_calls=0),sort_keys=True))

if __name__=='__main__':
    assert len(sys.argv)==3, 'usage: qualify_historical_numeric_index.py RECEIVER ARCHIVE'
    qualify(str(Path(sys.argv[1]).resolve(strict=True)),Path(sys.argv[2]).resolve(strict=True))
