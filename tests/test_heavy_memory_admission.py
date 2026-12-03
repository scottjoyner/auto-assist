from assistx.heavy_memory_admission import RuntimeProcess,evaluate_memory_admission


def fixture(root,swap=0,free=4096,total=8192,start=99):
    (root/'meminfo').write_text(f'MemAvailable: 65536 kB\nSwapTotal: {total} kB\nSwapFree: {free} kB\n')
    p=root/'42';p.mkdir(exist_ok=True)
    (p/'stat').write_text('42 (llama) S '+'0 '*18+str(start)+' 0\n')
    (p/'status').write_text(f'VmSwap: {swap} kB\n')
    return (RuntimeProcess(42,99),)


def check(root,ps):return evaluate_memory_admission(ps,min_available_kib=32768,min_swap_free_kib=2048,proc_root=root)


def test_abundant_ram_does_not_override_inference_swap(tmp_path):
    ps=fixture(tmp_path,swap=12,free=64)
    assert check(tmp_path,ps)['reasons']==['swap_reserve_low','inference_process_swap_present']


def test_clean_process_and_no_swap_host(tmp_path):
    assert check(tmp_path,fixture(tmp_path))['status']=='pass'
    assert check(tmp_path,fixture(tmp_path,total=0,free=0))['status']=='pass'


def test_pid_reuse_and_missing_counter_fail_closed(tmp_path):
    assert check(tmp_path,fixture(tmp_path,start=100))['reasons']==['memory_evidence_unavailable']
    ps=fixture(tmp_path);(tmp_path/'42'/'status').write_text('Name: llama\n')
    assert check(tmp_path,ps)['status']=='hold'


def test_zero_swap_limit_does_not_clear_residual_pages(tmp_path):
    from assistx.heavy_memory_admission import evaluate_cgroup_swap_controls
    ps=fixture(tmp_path);(tmp_path/'42'/'cgroup').write_text('0::/runtime\n');cg=tmp_path/'cg'/'runtime';cg.mkdir(parents=True)
    (cg/'memory.swap.max').write_text('0\n');(cg/'memory.swap.current').write_text('8192\n')
    def check():return evaluate_cgroup_swap_controls(ps,proc_root=tmp_path,cgroup_root=tmp_path/'cg')
    assert check()['reasons']==['residual_cgroup_swap_present']
    (cg/'memory.swap.current').write_text('0\n');assert check()['status']=='pass'
    (cg/'memory.swap.max').write_text('max\n');assert check()['reasons']==['swap_limit_not_zero']
    (tmp_path/'42'/'cgroup').write_text('0::/../runtime\n');assert check()['status']=='hold'
