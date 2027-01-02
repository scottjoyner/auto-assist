"""Offline qualification using independent retained vectors and prior graph snapshots."""
import argparse, hashlib, json, pathlib, subprocess, tempfile, time, statistics
p=argparse.ArgumentParser()
p.add_argument('root',type=pathlib.Path)
args=p.parse_args()
root=args.root.resolve()
binary=root/'review'
out=root/'results'
out.mkdir(exist_ok=True)
def load(p):return json.loads(p.read_bytes())
def snapshot(p):
    return (hashlib.sha256(p.read_bytes()).hexdigest(),p.stat().st_size,p.stat().st_mtime_ns)
def call(graph,vector,tip,pins=None,evidence=None):
    start=time.monotonic_ns()
    r=subprocess.run([str(binary),str(graph),str(evidence or vector/'evidence.json'),str(pins or vector/'pins.json'),tip],capture_output=True,timeout=10)
    return r,(time.monotonic_ns()-start)/1e6
def expected(p,t,revision):
    return dict(schema='C59C-SDK-OFFLINE-GRAPH-REVIEW-1',source=p['source'],authority=p['authority'],history_tip=p['tip'],composite_tip=t,namespace='dhwr_'+p['source'],receipt_count=len(p['catalog']),observed_revision=revision,offline_graph_verified=True,live_registration_verified=False,execution_admitted=False,production_admission=False,economic_settlement_verified=False,distributed_freshness_verified=False)
results=[];controls=[]
graphs=sorted((root/'graphs').glob('*.json'))
assert len(graphs)==23
inventory_before={p.name:snapshot(p) for p in graphs}
for g in graphs:
    key=g.stem if g.stem.startswith('historical-') else g.stem.split('-')[0]
    v=root/'vectors'/key
    pins=load(v/'pins.json');truth=load(v/'expected.json');tip=truth['tip']
    want=expected(pins,tip,1)
    for trial in range(2):
        r,ms=call(g,v,tip)
        assert r.returncode==0,(g,r.stderr)
        actual=json.loads(r.stdout)
        assert actual==want,(g,actual,want)
        assert r.stdout==json.dumps(want,sort_keys=True,separators=(',',':')).encode()+b'\n'
        assert not r.stderr
        results.append(dict(graph=g.name,trial=trial,receipt_count=want['receipt_count'],elapsed_ms=ms,receipt=actual,exact=True))
        assert snapshot(g)==inventory_before[g.name]
with tempfile.TemporaryDirectory(dir=root) as temp:
    d=pathlib.Path(temp)
    v=root/'vectors'/'2';g=root/'graphs'/'2-1.json'
    pins=load(v/'pins.json');tip=load(v/'expected.json')['tip'];bad='ab'*32
    def refuse(name,graph=g,expected_tip=tip,pins_path=None,evidence_path=None):
        before=snapshot(graph) if graph.exists() else None
        r,ms=call(graph,v,expected_tip,pins_path,evidence_path)
        assert r.returncode!=0 and not r.stdout and r.stderr,(name,r.returncode,r.stdout)
        assert (snapshot(graph) if graph.exists() else None)==before
        controls.append(dict(case=name,refused=True,ms=ms))
    refuse('wrong_external_tip',expected_tip=bad)
    refuse('noncanonical_tip',expected_tip='AB'*32)
    refuse('absent_graph',graph=d/'absent.json')
    refuse('different_verified_graph',graph=root/'graphs'/'3-1.json')
    for key in ['source','authority','tip','head','batch','capacity_zero','capacity_excess','catalog_empty','catalog_excess']:
        changed=json.loads(json.dumps(pins))
        if key in ['source','authority','tip']:changed[key]=bad
        elif key in ['head','batch']:changed['catalog'][0][key]=bad
        elif key=='capacity_zero':changed['max_evidence_bytes']=0
        elif key=='capacity_excess':changed['max_evidence_bytes']=524289
        elif key=='catalog_empty':changed['catalog']=[]
        else:changed['catalog']=changed['catalog'][:1]*33
        q=d/(key+'.json');q.write_text(json.dumps(changed))
        refuse(key,pins_path=q)
    q=d/'oversized-pins.json';q.write_bytes(b' '*16385);refuse('oversized_pins',pins_path=q)
    q=d/'edited-evidence.json';q.write_bytes((v/'evidence.json').read_bytes()+b' ');refuse('changed_evidence',evidence_path=q)
    q=d/'oversized-evidence.json';q.write_bytes(b' '* (pins['max_evidence_bytes']+1));refuse('oversized_evidence',evidence_path=q)
    edited=load(g);ns=edited['namespaces']['dhwr_'+pins['source']]
    ns['edges'].clear();q=d/'edited-graph.json';q.write_text(json.dumps(edited));refuse('missing_predecessor',graph=q)
assert {p.name:snapshot(p) for p in (root/'graphs').glob('*.json')}==inventory_before
assert len(list((root/'graphs').iterdir()))==23
assert len(results)==46 and len(controls)==17
(out/'reviews.json').write_text(json.dumps(results,indent=2)+'\n')
(out/'controls.json').write_text(json.dumps(controls,indent=2)+'\n')
summary=dict(process_reviews=len(results),negative_controls=len(controls),distinct_graphs=len(graphs),receipt_nodes_reviewed=sum(x['receipt_count'] for x in results),snapshot_writes=0,median_process_ms=statistics.median(x['elapsed_ms'] for x in results),max_process_ms=max(x['elapsed_ms'] for x in results),status='PASS')
(out/'summary.json').write_text(json.dumps(summary,indent=2)+'\n')
print(json.dumps(summary))
