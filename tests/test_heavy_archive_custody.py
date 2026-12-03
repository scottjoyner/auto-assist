import hashlib
import os
import pytest
from assistx.heavy_archive_custody import open_custodied_reader
from assistx.heavy_graph_delivery import _canonical,_mac
from assistx.heavy_task_queue import QueueUnavailable
from test_heavy_graph_archive import setup,open_archive
from test_heavy_task_queue import queue,ALLOW


def fixture(queue):
    _,_,s,root=setup(queue);a=open_archive(s,root);a.tick();anchor=a.audit();custody=root.parent/'custody';custody.mkdir(mode=0o700)
    p={'schema':'heavy-archive-anchor.v1','source_binding':s.binding,'cursor':anchor['cursor'],'head':anchor['head']};raw=_canonical({'payload':p,'mac':_mac(b'z'*32,'heavy-archive-anchor.v1',p)}).encode()
    for name,data in [('transport.key',s.key),('archive.key',b'z'*32),('anchor.json',raw)]:
        f=custody/name;f.write_bytes(data);f.chmod(0o600)
    return s,root,custody,hashlib.sha256(raw).hexdigest()


def test_reopen_from_independent_custody_without_source(queue):
    s,root,custody,digest=fixture(queue);s.path.rename(s.path.with_suffix('.offline'))
    r=open_custodied_reader(root,custody,source_binding=s.binding,expected_anchor_sha256=digest,authorize=ALLOW);assert r.audit()['cursor']==3

@pytest.mark.parametrize('bad',['permissions','symlink','wrong_digest','same_key','rollback','denied'])
def test_reject_custody_and_anchor_changes(queue,bad):
    s,root,custody,digest=fixture(queue);auth=ALLOW
    if bad=='permissions':(custody/'archive.key').chmod(0o644)
    elif bad=='symlink':(custody/'archive.key').unlink();(custody/'archive.key').symlink_to(custody/'transport.key')
    elif bad=='wrong_digest':digest='a'*64
    elif bad=='same_key':(custody/'archive.key').write_bytes(s.key)
    elif bad=='rollback':
        p={'schema':'heavy-archive-anchor.v1','source_binding':s.binding,'cursor':0,'head':'0'*64};(custody/'anchor.json').write_bytes(_canonical({'payload':p,'mac':_mac(b'z'*32,'heavy-archive-anchor.v1',p)}).encode())
    elif bad=='denied':auth=lambda _:False
    with pytest.raises(QueueUnavailable):open_custodied_reader(root,custody,source_binding=s.binding,expected_anchor_sha256=digest,authorize=auth)
