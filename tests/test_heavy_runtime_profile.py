from assistx.heavy_runtime_profile import NativeProfile,check_launch_profile,check_slot_inventory
P=NativeProfile(2,131072,'q4_0','q4_0')
GOOD=['llama-server','-c','262144','-np','2','-ctk','q4_0','-ctv','q4_0']
def test_context_is_total_not_per_slot():
    assert check_launch_profile(GOOD,P)['status']=='pass'
    old=['llama-server','-c','131072','-np','2','-ctk','q8_0','-ctv','q8_0']
    r=check_launch_profile(old,P);assert r['configured_context_per_slot']==65536 and r['reasons']==['total_context_mismatch','kv_cache_mismatch']
def test_ambiguous_aliases_fail_closed():
    assert check_launch_profile(GOOD+['--ctx-size=131072'],P)['status']=='hold'
    assert check_launch_profile(GOOD[:-1],P)['status']=='hold'
def test_live_slot_inventory_is_distinct_from_launch_profile():
    rows=[{'id':0,'n_ctx':131072,'is_processing':False},{'id':1,'n_ctx':131072,'is_processing':False}]
    assert check_slot_inventory(rows,P,require_idle=True)
    assert not check_slot_inventory([rows[0],rows[0]],P)
    rows[1]['n_ctx']=65536;assert not check_slot_inventory(rows,P)
