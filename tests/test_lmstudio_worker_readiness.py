from dataclasses import replace
import json
import pytest
from assistx.lmstudio_worker_readiness import WorkerPin,worker_configuration,inspect_worker,readiness,WorkerReadinessHold
from assistx.heavy_agent_resource_guard import Sample,Process,GIB,MIB
from test_bound_loop_lmstudio_transport import ROSTER,MODEL

BOOT="a"*8+"-"+"a"*4+"-"+"a"*4+"-"+"a"*4+"-"+"a"*12
PIN=WorkerPin(MODEL,"fixture.gguf",123,456,BOOT,"0000:c7:00.0")
ARGV=["/bin/llama-server","--model","/models/fixture.gguf","--host","127.0.0.1",
      "--port","12345","--ctx-size","376000","--parallel","6","--api-key","synthetic-secret"]
WORKER=worker_configuration(ARGV,PIN.artifact_basename)
FIRST=Sample(BOOT,PIN.device,1000000000,22*GIB,8*GIB,3*MIB,32*GIB,31*GIB,
             0.0,100,100,(Process(123,456,80*MIB,20),))
SECOND=replace(FIRST,monotonic_ns=3000000000,swap_in_pages=101)


def test_worker_output_redacts_credentials():
    assert WORKER["worker_port"]==12345
    assert "synthetic-secret" not in json.dumps(WORKER)
    assert "api-key" not in json.dumps(WORKER)
    for a in (ARGV+["--port","3333"],ARGV[:-2]+["--host","0.0.0.0"],
              [x if x!="/models/fixture.gguf" else "/models/other.gguf" for x in ARGV]):
        with pytest.raises(WorkerReadinessHold):
            worker_configuration(a,PIN.artifact_basename)


def test_process_start_and_boot_pin(tmp_path):
    root=tmp_path/"proc"
    p=root/"123";p.mkdir(parents=True)
    boot=root/"sys/kernel/random/boot_id";boot.parent.mkdir(parents=True)
    boot.write_text(BOOT)
    stat=p/"stat";stat.write_text("123 (llama-server) "+" ".join(["S"]+["0"]*18+["456"]))
    (p/"cmdline").write_bytes(b"\0".join(x.encode() for x in ARGV)+b"\0")
    assert inspect_worker(PIN,proc=root)==WORKER
    stat.write_text("123 (llama-server) "+" ".join(["S"]+["0"]*18+["457"]))
    with pytest.raises(WorkerReadinessHold):inspect_worker(PIN,proc=root)


def test_resource_and_native_slot_blockers_are_explicit():
    row=readiness(PIN,ROSTER,ROSTER,FIRST,SECOND,worker_before=WORKER,
                  worker_after=WORKER,native_slots_status=401,now_ns=3000000000)
    assert set(row["blockers"])=={"host_active_swap","runtime_swap_resident","swap_headroom_low",
        "vram_headroom_low","native_slot_authority_unavailable","independent_physical_custody_unverified"}
    assert row["admission_granted"] is False
    assert row["per_slot_context_verified"] is False
    assert row["configured_parallel"]==6


@pytest.mark.parametrize("status,doc,blocker",[(200,{"error":"unsupported"},"native_slot_observation_unavailable"),
    (200,[{"id":0}],"independent_physical_custody_unverified")])
def test_http_status_is_not_slot_custody(status,doc,blocker):
    row=readiness(PIN,ROSTER,ROSTER,FIRST,SECOND,worker_before=WORKER,worker_after=WORKER,
                  native_slots_status=status,native_slots_document=doc,now_ns=3000000000)
    assert blocker in row["blockers"] and not row["admission_granted"]


def test_worker_drift_is_not_admitted():
    row=readiness(PIN,ROSTER,ROSTER,FIRST,SECOND,worker_before=WORKER,
        worker_after={**WORKER,"worker_parallel_argument":5},native_slots_status=200,
        native_slots_document=[{"id":0}],now_ns=3000000000)
    assert "runtime_configuration_drift" in row["blockers"]
    assert "worker_configuration_mismatch" in row["blockers"]
    assert not row["admission_granted"]
