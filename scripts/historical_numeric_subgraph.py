"""Historical-only portable dependency closure; no live graph or task writes.

A coordinator must independently establish the packet pin. Parent hashes are
lineage references, not standalone membership proofs or source signatures.
The receiver needs only the packet, pinned native executable and trusted pin.
"""
import json
import re
import subprocess
import sys
from pathlib import Path
from assistx.core_numeric_answer import canonical_archive, parse, sha

CAP = 2 * 1024 * 1024


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def digest(value):
    return type(value) is str and re.fullmatch(r'[0-9a-f]{64}',value) is not None


def canonical_parse(raw, pin):
    require(type(raw) is bytes and 0<len(raw)<=CAP and digest(pin) and sha(raw)==pin,'external content pin')
    value=parse(raw,CAP)
    require(type(value) is dict and canonical_archive(value)==raw,'canonical packet')
    return value


def closure(bundle, targets):
    require(type(bundle) is dict and set(bundle)=={'schema','production_admission','entries','queries'}
            and bundle['schema']=='eapr.historical_numeric_index.v1' and bundle['production_admission'] is False,'bundle scope')
    entries=bundle['entries'];queries=bundle['queries']
    require(type(entries) is list and 1<=len(entries)<=128 and type(queries) is list and 1<=len(queries)<=128,'bundle bounds')
    require(type(targets) is list and 1<=len(targets)<=128 and all(type(t) is str and 1<=len(t)<=80 for t in targets)
            and len(set(targets))==len(targets),'target inventory')
    by_id={};by_receipt={}
    for entry in entries:
        require(type(entry) is dict and set(entry)=={'receipt','receipt_sha256'} and type(entry['receipt']) is dict,'entry shape')
        rid=entry['receipt'].get('publication_id')
        require(digest(rid) and rid not in by_receipt and sha(canonical_archive(entry['receipt']))==entry['receipt_sha256'],'entry pin')
        by_receipt[rid]=entry
    for q in queries:
        require(type(q) is dict and set(q)=={'id','operation','inputs'} and type(q['id']) is str and q['id'] not in by_id
                and type(q['inputs']) is list and 2<=len(q['inputs'])<=7,'query shape')
        for inp in q['inputs']:
            require(type(inp) is dict,'input shape')
            if set(inp)=={'derived_query'}:
                require(type(inp['derived_query']) is str and inp['derived_query'] in by_id,'non-topological dependency')
            else:
                require(set(inp)=={'publication_id','field'} and digest(inp['publication_id']) and inp['publication_id'] in by_receipt
                        and type(inp['field']) is str,'source dependency')
        by_id[q['id']]=q
    needed=set(); leaves=set(); stack=list(targets)
    while stack:
        qid=stack.pop();require(qid in by_id,'unknown target')
        if qid in needed:continue
        needed.add(qid)
        for inp in by_id[qid]['inputs']:
            if 'derived_query' in inp:stack.append(inp['derived_query'])
            else:leaves.add(inp['publication_id'])
    return {**bundle,'entries':[e for e in entries if e['receipt']['publication_id'] in leaves],
            'queries':[q for q in queries if q['id'] in needed]}


def export_packet(bundle_raw,bundle_pin,checkpoint_raw,checkpoint_pin,targets):
    bundle=canonical_parse(bundle_raw,bundle_pin);checkpoint=canonical_parse(checkpoint_raw,checkpoint_pin)
    require(checkpoint.get('schema')=='eapr.historical_numeric_index_result.v1' and checkpoint.get('bundle_sha256')==bundle_pin
            and checkpoint.get('historical_only') is True and checkpoint.get('production_admission') is False
            and checkpoint.get('native_source_admission') is False and digest(checkpoint.get('engine_sha256')),'checkpoint binding')
    subset=closure(bundle,targets);rows=checkpoint.get('results')
    require(type(rows) is list and len(rows)==len(bundle['queries']),'checkpoint inventory')
    pins={}
    for row,q in zip(rows,bundle['queries']):
        require(type(row) is dict and row.get('id')==q['id'] and row.get('historical_only') is True and row.get('production_admission') is False,'checkpoint row')
        pin=row.get('computation_sha256');body={k:v for k,v in row.items() if k!='computation_sha256'}
        require(digest(pin) and sha(canonical_archive(body))==pin,'checkpoint computation')
        pins[q['id']]=pin
    packet=dict(schema='eapr.historical_numeric_subgraph.v1',historical_only=True,production_admission=False,
                parent_bundle_sha256=bundle_pin,parent_checkpoint_sha256=checkpoint_pin,engine_sha256=checkpoint['engine_sha256'],
                targets=targets,bundle=subset,expected=[dict(id=q['id'],computation_sha256=pins[q['id']]) for q in subset['queries']])
    return canonical_archive(packet)


def receive_packet(raw,pin,receiver,*,checkpoint_raw=None,checkpoint_pin=None,include_checkpoint=False):
    p=canonical_parse(raw,pin)
    require(set(p)=={'schema','historical_only','production_admission','parent_bundle_sha256','parent_checkpoint_sha256',
                    'engine_sha256','targets','bundle','expected'} and p['schema']=='eapr.historical_numeric_subgraph.v1'
            and p['historical_only'] is True and p['production_admission'] is False
            and all(digest(p[k]) for k in ('parent_bundle_sha256','parent_checkpoint_sha256','engine_sha256')),'packet scope')
    bundle=p['bundle'];require(closure(bundle,p['targets'])==bundle,'nonminimal dependency closure')
    expected=p['expected'];require(type(expected) is list and len(expected)==len(bundle['queries']),'expected inventory')
    for e,q in zip(expected,bundle['queries']):
        require(type(e) is dict and set(e)=={'id','computation_sha256'} and e['id']==q['id'] and digest(e['computation_sha256']),'expected computation')
    # The trusted caller selects the executable; its identity is bound to the packet.
    path=Path(receiver).resolve(strict=True)
    require(path.is_file() and 0<path.stat().st_size<=64*1024*1024 and sha(path.read_bytes())==p['engine_sha256'],'receiver engine identity')
    b=canonical_archive(bundle)
    if checkpoint_raw is None:
        require(checkpoint_pin is None,'unexpected checkpoint pin')
        args=[str(path),'--index',sha(b)];wire=b
    else:
        checkpoint=canonical_parse(checkpoint_raw,checkpoint_pin)
        require(checkpoint.get('engine_sha256')==p['engine_sha256'],'checkpoint engine mismatch')
        args=[str(path),'--reuse',sha(b),checkpoint_pin];wire=canonical_archive(dict(bundle=bundle,checkpoint=checkpoint))
    result=subprocess.run(args,input=wire,capture_output=True,timeout=15)
    require(result.returncode==0,'native recomputation rejected')
    out=parse(result.stdout,CAP)
    require(type(out) is dict and out.get('engine_sha256')==p['engine_sha256'] and out.get('bundle_sha256')==sha(b)
            and out.get('historical_only') is True and out.get('production_admission') is False
            and out.get('native_source_admission') is False and type(out.get('reused_queries')) is int
            and 0<=out['reused_queries']<=len(expected) and type(out.get('native_dispatches')) is int
            and out['native_dispatches']==4*(len(expected)-out['reused_queries'])
            and (checkpoint_raw is not None or out['reused_queries']==0),'native receiver scope')
    rows=out.get('results');require(type(rows) is list and len(rows)==len(expected),'native result inventory')
    for row,e in zip(rows,expected):
        require(type(row) is dict and row.get('id')==e['id'] and row.get('computation_sha256')==e['computation_sha256']
                and sha(canonical_archive({k:v for k,v in row.items() if k!='computation_sha256'}))==e['computation_sha256'],'recomputed receipt mismatch')
    answer=dict(schema='eapr.historical_numeric_subgraph_received.v1',packet_sha256=pin,historical_only=True,
                production_admission=False,source_receipts=len(bundle['entries']),native_dispatches=out['native_dispatches'],
                reused_queries=out['reused_queries'],results=rows,targets=p['targets'])
    if include_checkpoint:answer['checkpoint']=out
    return answer


def packet_inventory(packet):
    require(packet.get('schema')=='eapr.historical_numeric_subgraph.v1' and packet.get('historical_only') is True
            and packet.get('production_admission') is False and digest(packet.get('engine_sha256')),'delta packet scope')
    bundle=packet['bundle'];require(closure(bundle,packet['targets'])==bundle,'delta closure')
    entries=bundle['entries'];out={e['receipt_sha256']:e for e in entries}
    require(len(out)==len(entries),'duplicate evidence fingerprint')
    return out


def export_delta(base_raw,base_pin,target_raw,target_pin):
    """Send ordered content IDs plus only absent evidence; no source relabeling."""
    base=canonical_parse(base_raw,base_pin);target=canonical_parse(target_raw,target_pin)
    have=packet_inventory(base);want=packet_inventory(target)
    require(base['engine_sha256']==target['engine_sha256'],'delta engine mismatch')
    skeleton={**target,'bundle':{**target['bundle'],'entries':list(want)}}
    return canonical_archive(dict(schema='eapr.historical_numeric_subgraph_delta.v1',historical_only=True,
        production_admission=False,base_packet_sha256=base_pin,target_packet_sha256=target_pin,
        skeleton=skeleton,new_entries=[e for pin,e in want.items() if pin not in have]))


def reconstruct_delta(base_raw,base_pin,delta_raw,delta_pin,target_pin):
    base=canonical_parse(base_raw,base_pin);have=packet_inventory(base);d=canonical_parse(delta_raw,delta_pin)
    require(set(d)=={'schema','historical_only','production_admission','base_packet_sha256','target_packet_sha256','skeleton','new_entries'}
            and d['schema']=='eapr.historical_numeric_subgraph_delta.v1' and d['historical_only'] is True
            and d['production_admission'] is False and d['base_packet_sha256']==base_pin
            and digest(target_pin) and d['target_packet_sha256']==target_pin,'delta authority or scope')
    skeleton=d['skeleton'];require(type(skeleton) is dict and skeleton.get('engine_sha256')==base['engine_sha256'],'delta engine')
    ids=skeleton['bundle']['entries'];require(type(ids) is list and 1<=len(ids)<=128 and all(digest(i) for i in ids)
            and len(set(ids))==len(ids),'delta ordered inventory')
    missing=[i for i in ids if i not in have];new=d['new_entries']
    require(type(new) is list and len(new)==len(missing),'delta missing inventory')
    for i,e in zip(missing,new):
        require(type(e) is dict and set(e)=={'receipt','receipt_sha256'} and e['receipt_sha256']==i
                and sha(canonical_archive(e['receipt']))==i,'delta new evidence pin')
        have[i]=e
    packet={**skeleton,'bundle':{**skeleton['bundle'],'entries':[have[i] for i in ids]}}
    packet_inventory(packet);raw=canonical_archive(packet)
    require(len(raw)<=CAP and sha(raw)==target_pin,'reconstructed packet pin')
    return raw


def validate_base_checkpoint(base_raw,base_pin,checkpoint_raw,checkpoint_pin):
    # Require a retained, independently pinned checkpoint of precisely the
    # receiver's base packet. Never treat the sender's expected hashes as a
    # cache or accept a checkpoint belonging to a different base bundle.
    base=canonical_parse(base_raw,base_pin);checkpoint=canonical_parse(checkpoint_raw,checkpoint_pin)
    packet_inventory(base)
    require(checkpoint.get('schema')=='eapr.historical_numeric_index_result.v1'
            and checkpoint.get('bundle_sha256')==sha(canonical_archive(base['bundle']))
            and checkpoint.get('engine_sha256')==base['engine_sha256']
            and checkpoint.get('historical_only') is True and checkpoint.get('production_admission') is False
            and checkpoint.get('native_source_admission') is False,'base checkpoint binding')
    rows=checkpoint.get('results');expected=base['expected']
    require(type(rows) is list and type(expected) is list and len(rows)==len(expected),'base checkpoint inventory')
    for row,e in zip(rows,expected):
        require(type(row) is dict and type(e) is dict and row.get('id')==e.get('id')
                and row.get('computation_sha256')==e.get('computation_sha256')
                and sha(canonical_archive({k:v for k,v in row.items() if k!='computation_sha256'}))==e.get('computation_sha256'),'base checkpoint result binding')
    return base,checkpoint


def receive_cached_delta(base_raw,base_pin,delta_raw,delta_pin,target_pin,checkpoint_raw,checkpoint_pin,receiver):
    validate_base_checkpoint(base_raw,base_pin,checkpoint_raw,checkpoint_pin)
    target=reconstruct_delta(base_raw,base_pin,delta_raw,delta_pin,target_pin)
    return receive_packet(target,target_pin,receiver,checkpoint_raw=checkpoint_raw,checkpoint_pin=checkpoint_pin,include_checkpoint=True)


def reconcile_checkpoints(target_raw,target_pin,bases,receiver):
    """Use only exact target receipt identities from individually pinned bases.

    The target must already have an independently established packet pin.
    This is a local historical cache reconciliation, not consensus or a
    proof of freshness. Conflicting versions remain in their original bases.
    """
    target=canonical_parse(target_raw,target_pin);packet_inventory(target)
    require(type(bases) is list and 1<=len(bases)<=16,'base inventory')
    expected=target['expected'];require(type(expected) is list and len(expected)==len(target['bundle']['queries']),'target inventory')
    desired={e['id']:e['computation_sha256'] for e in expected}
    require(len(desired)==len(expected),'duplicate target identity')
    selected={};seen_versions={};parents=[]
    for base_raw,base_pin,checkpoint_raw,checkpoint_pin in bases:
        base,checkpoint=validate_base_checkpoint(base_raw,base_pin,checkpoint_raw,checkpoint_pin)
        require(base['engine_sha256']==target['engine_sha256'],'base engine mismatch')
        identity=(base_pin,checkpoint_pin);require(identity not in parents,'duplicate base');parents.append(identity)
        for row in checkpoint['results']:
            id=row['id'];pin=row['computation_sha256'];seen_versions.setdefault(id,set()).add(pin)
            if desired.get(id)!=pin:continue
            if id in selected:require(canonical_archive(selected[id])==canonical_archive(row),'matching identity conflict')
            selected[id]=row
    # The merged object is explicitly a cache, not a fabricated execution
    # checkpoint. Its pin is derived only after validating all input pins.
    cache=dict(schema='eapr.historical_numeric_merged_cache.v1',bundle_sha256=sha(canonical_archive(target['bundle'])),
        engine_sha256=target['engine_sha256'],historical_only=True,production_admission=False,native_source_admission=False,
        parents=[list(x) for x in sorted(parents)],results=[selected[e['id']] for e in expected if e['id'] in selected])
    raw=canonical_archive(cache)
    if selected:
        out=receive_packet(target_raw,target_pin,receiver,checkpoint_raw=raw,checkpoint_pin=sha(raw),include_checkpoint=True)
    else:out=receive_packet(target_raw,target_pin,receiver,include_checkpoint=True)
    out['reconciliation']=dict(cache_sha256=sha(raw),base_count=len(parents),eligible_queries=len(selected),
        conflicting_logical_ids=sorted(k for k,v in seen_versions.items() if len(v)>1),
        nonmatching_versions=sum(1 for k,v in seen_versions.items() for pin in v if k in desired and desired[k]!=pin),
        parent_pins=[list(x) for x in sorted(parents)])
    return out


if __name__=='__main__':
    try:
        if len(sys.argv)==9 and sys.argv[1]=='--cached-delta':
            _,_,receiver,base_path,base_pin,delta_pin,target_pin,checkpoint_path,checkpoint_pin=sys.argv
            with Path(base_path).open('rb') as f:base=f.read(CAP+1)
            with Path(checkpoint_path).open('rb') as f:checkpoint=f.read(CAP+1)
            delta=sys.stdin.buffer.read(CAP+1)
            out=receive_cached_delta(base,base_pin,delta,delta_pin,target_pin,checkpoint,checkpoint_pin,receiver)
            sys.stdout.buffer.write(canonical_archive(out));sys.exit(0)
        if len(sys.argv)==7 and sys.argv[1]=='--delta':
            # Base bytes are local retained evidence, not transferred again.
            _,_,receiver,base_path,base_pin,delta_pin,target_pin=sys.argv
            with Path(base_path).open('rb') as f:base=f.read(CAP+1)
            delta=sys.stdin.buffer.read(CAP+1)
            raw=reconstruct_delta(base,base_pin,delta,delta_pin,target_pin)
            sys.stdout.buffer.write(canonical_archive(receive_packet(raw,target_pin,receiver)))
            sys.exit(0)
        require(len(sys.argv)==3,'usage: historical_numeric_subgraph.py RECEIVER PACKET_SHA256 < packet.json')
        raw=sys.stdin.buffer.read(CAP+1)
        sys.stdout.buffer.write(canonical_archive(receive_packet(raw,sys.argv[2],sys.argv[1])))
    except Exception as exc:
        print('DENIED:',type(exc).__name__,str(exc)[:200],file=sys.stderr);sys.exit(1)
