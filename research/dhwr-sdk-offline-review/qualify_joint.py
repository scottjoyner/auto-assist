"""Independent joint receipt oracle for disposable snapshots only."""
import hashlib,json,pathlib,subprocess,tempfile,time,statistics,sys
root=pathlib.Path(sys.argv[1]).resolve()
def load(p):return json.loads(p.read_bytes())
def canonical(v):return json.dumps(v,sort_keys=True,separators=(',',':'),ensure_ascii=True).encode()
def write(p,v):p.write_bytes(canonical(v)+b'\n')
def identity(p):return hashlib.sha256(p.read_bytes()).hexdigest(),p.stat().st_size,p.stat().st_mtime_ns
cases=load(root/'sensorgraft/research/mfck/native_portfolio_fixtures.json')
keys=['1','2','3','4','8','16','32','historical-0','historical-1']
matrix=[]
for key in keys:
    vec=root/'vectors'/key
    dp=load(vec/'pins.json');truth=load(vec/'expected.json')
    src=root/'graphs'/(key+'.json' if key.startswith('historical-') else key+'-1.json')
    base=load(src)
    assert base['revision']==1 and set(base['namespaces'])=={'dhwr_'+dp['source']}
    for case in cases:
        name=key+'_'+case['name']
        g=root/'joint-graphs'/(name+'.json')
        pairfile=root/'pairs'/(name+'.json')
        fixture=case['graph']
        assert set(fixture['namespaces'])=={'mfck_portfolio'}
        combined={**base,'namespaces':{**base['namespaces'],**fixture['namespaces']}}
        write(g,combined)
        binding=dict(dhwr_source=dp['source'],dhwr_authority=dp['authority'],dhwr_history_tip=dp['tip'],dhwr_composite_tip=truth['tip'],mfck_receipt=case['receipt'],mfck_context=case['context'])
        pair=hashlib.sha256(b'dhwr-mfck/offline-pair/v1\0'+canonical(binding)).hexdigest()
        pins=dict(composite_tip=truth['tip'],portfolio_receipt=case['receipt'],portfolio_context=case['context'],pair=pair)
        write(pairfile,pins)
        dhwr=dict(schema='C59C-SDK-OFFLINE-GRAPH-REVIEW-1',source=dp['source'],authority=dp['authority'],history_tip=dp['tip'],composite_tip=truth['tip'],namespace='dhwr_'+dp['source'],receipt_count=len(dp['catalog']),observed_revision=1,offline_graph_verified=True,live_registration_verified=False,execution_admitted=False,production_admission=False,economic_settlement_verified=False,distributed_freshness_verified=False)
        want=dict(schema='DHWR-MFCK-OFFLINE-JOINT-REVIEW-1',pair=pair,binding=binding,dhwr=dhwr,mfck=dict(receipt=case['receipt'],context=case['context'],advisory=case['action'],selected=case['selected']),observed_revision=1,offline_pair_verified=True,economic_causality_verified=False,economic_settlement_verified=False,live_registration_verified=False,distributed_freshness_verified=False,execution_admitted=False,production_admission=False)
        matrix.append(dict(name=name,key=key,case=case['name'],want=want,pins=pins,graph=g,pairfile=pairfile,vec=vec))
assert len(matrix)==27
before={x['name']:identity(x['graph']) for x in matrix}
def invoke(row,graph=None,pairfile=None,vec=None):
    v=vec or row['vec']
    start=time.monotonic_ns()
    r=subprocess.run([str(root/'joint'),str(graph or row['graph']),str(v/'evidence.json'),str(v/'pins.json'),str(pairfile or row['pairfile'])],capture_output=True,timeout=10)
    return r,(time.monotonic_ns()-start)/1e6
reviews=[];controls=[]
for row in matrix:
    for trial in range(2):
        r,ms=invoke(row)
        assert r.returncode==0 and not r.stderr,(row['name'],r.stderr)
        assert r.stdout==canonical(row['want'])+b'\n',(row['name'],r.stdout)
        assert identity(row['graph'])==before[row['name']]
        reviews.append(dict(name=row['name'],trial=trial,elapsed_ms=ms,receipt=json.loads(r.stdout)))
def refuse(name,row,**kw):
    graph=kw.get('graph',row['graph'])
    old=identity(graph) if graph.exists() else None
    r,ms=invoke(row,**kw)
    assert r.returncode!=0 and not r.stdout and r.stderr,(name,row['name'],r.stdout)
    assert (identity(graph) if graph.exists() else None)==old
    controls.append(dict(name=name,row=row['name'],elapsed_ms=ms,refused=True))
with tempfile.TemporaryDirectory(dir=root) as td:
    d=pathlib.Path(td)
    for i,row in enumerate(matrix):
        # Valid but unintended economic pairing and history pairing.
        other=matrix[(i//3)*3+(i+1)%3]
        assert other['case']!=row['case'] and other['key']==row['key']
        refuse('other_economic_pair',row,pairfile=other['pairfile'])
        other_history=matrix[(i+3)%27]
        assert other_history['key']!=row['key'] and other_history['case']==row['case']
        refuse('other_history_pair',row,pairfile=other_history['pairfile'])
        # A mixed pair must not inherit the old binding digest.
        mixed={**other['pins'],'pair':row['pins']['pair']}
        p=d/'mixed.json';write(p,mixed)
        refuse('mixed_binding',row,pairfile=p)
    row=matrix[0]
    for name in ['pair','portfolio_receipt','portfolio_context','composite_tip']:
        p=d/'bad.json';write(p,{**row['pins'],name:'ab'*32})
        refuse('wrong_'+name,row,pairfile=p)
    p=d/'extra.json';write(p,{**row['pins'],'extra':True})
    refuse('unknown_pin_field',row,pairfile=p)
    p=d/'oversize.json';p.write_bytes(b' '*2049);refuse('oversize_pin_file',row,pairfile=p)
    refuse('absent_graph',row,graph=d/'absent.json')
    for ns in ['mfck_portfolio','dhwr_'+row['want']['binding']['dhwr_source']]:
        v=load(row['graph']);del v['namespaces'][ns]
        p=d/'missing.json';write(p,v);refuse('missing_'+ns[:4],row,graph=p)
    v=load(row['graph']);v['namespaces']['mfck_portfolio']['nodes']['receipt']['properties']['action']='HOLD'
    p=d/'changed.json';write(p,v);refuse('changed_mfck_projection',row,graph=p)
assert len(reviews)==54 and len(controls)==91
assert {x['name']:identity(x['graph']) for x in matrix}==before
assert len(list((root/'joint-graphs').iterdir()))==27
out=root/'results'
write(out/'joint-reviews.json',reviews)
write(out/'joint-controls.json',controls)
summary=dict(status='PASS',matrix=27,reviews=len(reviews),controls=len(controls),dhwr_receipt_observations=sum(x['receipt']['dhwr']['receipt_count'] for x in reviews),mfck_advisory_observations=len(reviews),graph_writes=0,median_ms=statistics.median(x['elapsed_ms'] for x in reviews),max_ms=max(x['elapsed_ms'] for x in reviews))
write(out/'joint-summary.json',summary)
print(json.dumps(summary))
