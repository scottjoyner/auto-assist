"""Local cross-repository fixture; explicit path to reviewed producer checkout."""
import hashlib
import importlib.util
from pathlib import Path
import sys
import tempfile

from acquisition_reference import decode_acquisition
from handoff_reference import Source, produce
from provenance_reference import ProvenanceStore, audit, reconstruct
from snapshot_reference import export_snapshot, restore_snapshot
from test_acquisition_reference import wav
from wav_fixture import Plan, run_fixture


def check(producer_path):
    spec = importlib.util.spec_from_file_location('isolated_acquisition_producer', producer_path)
    producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(producer)
    key = bytes(range(32))
    sources = [('wav', wav(b'\x00\x80\xff\x7f')), ('pgm', Source(2, 2, b'\x00\x01\xfe\xff').pgm())]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'fixture.sqlite'
        store = ProvenanceStore.create(path, 100)
        try:
            jobs = {}
            for kind, source in sources:
                pin = hashlib.sha256(source).hexdigest()
                packet = producer.encode_acquisition(kind, source, expected_sha256=pin)
                acquired = decode_acquisition(packet, expected_sha256=pin)
                if acquired.source_sha256 != pin:
                    raise RuntimeError('source pin mismatch')
                plan = acquired.plan
                if type(plan) is Plan:
                    job = plan.job
                    result = run_fixture(plan, 'worker-a', 0, key)
                else:
                    job = plan.job()
                    h = produce(plan, 'worker-a', 0, key)
                    result = (h.receipt, h.signature, h.artifact)
                store.claim_worker(0, job, 120, 'worker-a')
                if store.complete_media(plan, *result, key_for_worker=lambda _: key, sample_tick=lambda: 110) != 'COMMITTED':
                    raise RuntimeError('completion failed')
                jobs[job] = (source, result)
            history = audit(path, lambda _: key)
            archive = export_snapshot(path, expected_digest=history.digest, key_for_worker=lambda _: key)
        finally:
            store.close()
        restored = restore_snapshot(archive, expected_digest=history.digest, key_for_worker=lambda _: key)
        if history.count != 2 or sorted(jobs) != sorted(x.receipt.job for x in restored) or any(x.publication != 'HOLD' for x in restored):
            raise RuntimeError('restored history mismatch')
        for item in restored:
            source, result = jobs[item.receipt.job]
            plan = reconstruct(item.recipe, item.source)
            raw = wav(plan.pcm) if type(plan) is Plan else plan.pgm()
            if raw != source or (item.receipt, item.signature, item.artifact) != result:
                raise RuntimeError('restored source or custody mismatch')
        print(f'2/2 synthetic cross-repository jobs restored; history={history.digest}; archive_bytes={len(archive)}; HOLD')


if __name__ == '__main__':
    check(Path(sys.argv[1]))
