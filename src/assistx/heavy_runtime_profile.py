"""Read-only exact launch and slot qualification for owner-pinned llama-server.

The installer supplies the actual effective argv and runtime-owned /slots
response. This module neither starts a model nor grants authority. Configured
capacity is not evidence of a successful long-context task.
"""
from dataclasses import dataclass

@dataclass(frozen=True)
class NativeProfile:
    slots: int
    context_per_slot: int
    cache_k: str
    cache_v: str

_FLAGS={
    'total':('-c','--ctx-size'), 'slots':('-np','--parallel'),
    'cache_k':('-ctk','--cache-type-k'), 'cache_v':('-ctv','--cache-type-v'),
}

def check_launch_profile(argv, profile):
    if not isinstance(profile,NativeProfile) or type(profile.slots) is not int or not 1<=profile.slots<=16 or type(profile.context_per_slot) is not int or not 4096<=profile.context_per_slot<=1048576 or profile.cache_k not in ('q4_0','q8_0','f16') or profile.cache_v not in ('q4_0','q8_0','f16'):
        raise ValueError('invalid owner profile')
    if not isinstance(argv,(tuple,list)) or any(not isinstance(x,str) for x in argv):return {'status':'hold','reasons':['launch_evidence_unavailable']}
    observed={}; reasons=[]
    for name,aliases in _FLAGS.items():
        matches=[]
        for i,arg in enumerate(argv):
            if arg in aliases:
                if i+1==len(argv) or argv[i+1].startswith('-'):return {'status':'hold','reasons':['ambiguous_launch_profile']}
                matches.append(argv[i+1])
            elif any(arg.startswith(a+'=') for a in aliases):matches.append(arg.split('=',1)[1])
        if len(matches)!=1:return {'status':'hold','reasons':['ambiguous_launch_profile']}
        observed[name]=matches[0]
    if not observed['total'].isdigit() or not observed['slots'].isdigit():return {'status':'hold','reasons':['invalid_launch_context']}
    total,slots=int(observed['total']),int(observed['slots'])
    if slots!=profile.slots:reasons.append('slot_count_mismatch')
    if total!=profile.slots*profile.context_per_slot:reasons.append('total_context_mismatch')
    if (observed['cache_k'],observed['cache_v'])!=(profile.cache_k,profile.cache_v):reasons.append('kv_cache_mismatch')
    return {'status':'hold' if reasons else 'pass','reasons':reasons,'configured_total_context':total,'configured_slots':slots,'configured_context_per_slot':total//slots if slots>0 and total%slots==0 else None}

def check_slot_inventory(rows,profile,*,require_idle=False):
    if not isinstance(profile,NativeProfile) or type(profile.slots) is not int or not 1<=profile.slots<=16 or type(profile.context_per_slot) is not int or profile.context_per_slot<=0:raise ValueError('invalid owner profile')
    if not isinstance(rows,list) or len(rows)!=profile.slots:return False
    ids=set()
    for row in rows:
        if not isinstance(row,dict) or type(row.get('id')) is not int or row['id'] in ids or type(row.get('n_ctx')) is not int or row['n_ctx']!=profile.context_per_slot or type(row.get('is_processing')) is not bool or (require_idle and row['is_processing']):return False
        ids.add(row['id'])
    return ids==set(range(profile.slots))
