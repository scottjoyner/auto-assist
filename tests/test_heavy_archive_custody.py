import hashlib
import os
import pytest
from assistx.heavy_archive_custody import open_custodied_reader, open_custodied_inbox_identity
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


def inbox_fixture(queue, bad=None):
    from test_heavy_graph_archive import setup as setup_graph_archive, open_archive
    from assistx.heavy_graph_restore import GraphArchiveReader
    from assistx.heavy_graph_delivery import _canonical as delivery_canonical

    inbox, delivery, sink, archive_root = setup_graph_archive(queue)
    archive = open_archive(sink, archive_root)
    archive.tick()
    anchor = archive.audit()
    reader = GraphArchiveReader(
        archive_root, source_binding=sink.binding, source_key=sink.key,
        key=b"z" * 32, authorize=ALLOW, expected_cursor=anchor["cursor"],
        expected_head=anchor["head"],
    )
    custody = archive_root.parent / "inbox-source-custody"
    custody.mkdir(mode=0o700)
    key = sink.key if bad == "same_key" else inbox.key
    (custody / "inbox.key").write_bytes(key)
    (custody / "inbox.key").chmod(0o600)
    identity = {
        "schema": "heavy-inbox-custody.v1",
        "source_id": "source1",
        "owner": "a",
        "binding": inbox.binding,
        "key_epoch": "cd" * 32,
    }
    if bad == "wrong_source":
        identity["source_id"] = "other-source"
    elif bad == "owner_case":
        identity["owner"] = "A"
    elif bad == "wrong_epoch":
        identity["key_epoch"] = "ef" * 32
    raw = delivery_canonical(identity).encode()
    if bad == "duplicate":
        raw = (
            b'{"schema":"heavy-inbox-custody.v1","schema":"heavy-inbox-custody.v1",'
            b'"source_id":"source1","owner":"a","binding":"' + inbox.binding.encode() + b'"}'
        )
    (custody / "inbox.identity.json").write_bytes(raw)
    (custody / "inbox.identity.json").chmod(0o600)
    if bad == "permissions":
        (custody / "inbox.key").chmod(0o644)
    elif bad == "symlink":
        (custody / "inbox.key").unlink()
        (custody / "inbox.key").symlink_to(custody / "inbox.identity.json")
    return inbox, reader, custody


def test_open_owner_bound_inbox_identity_from_separate_custody(queue):
    inbox, reader, custody = inbox_fixture(queue)
    identity = open_custodied_inbox_identity(
        custody, expected_binding=inbox.binding, expected_key_epoch="cd" * 32,
        archive_reader=reader,
        authorize=lambda source_id, owner, binding: (
            source_id == "source1" and owner == "a" and binding == inbox.binding
        ),
    )
    assert identity.source_id == "source1"
    assert identity.owner == "a"
    assert identity.binding == inbox.binding
    assert identity.key == inbox.key
    assert "xxxxxxxx" not in repr(identity)


@pytest.mark.parametrize(
    "bad",
    ["permissions", "symlink", "wrong_binding", "same_key", "denied", "duplicate", "wrong_source", "owner_case", "wrong_epoch"],
)
def test_open_owner_bound_inbox_identity_rejects_custody_substitution(queue, bad):
    inbox, reader, custody = inbox_fixture(queue, bad)
    expected = "a" * 64 if bad == "wrong_binding" else inbox.binding
    authorize = (
        (lambda source_id, owner, binding: False)
        if bad == "denied"
        else (lambda source_id, owner, binding: True)
    )
    with pytest.raises((QueueUnavailable, ValueError)):
        open_custodied_inbox_identity(
            custody, expected_binding=expected, expected_key_epoch="cd" * 32,
            archive_reader=reader,
            authorize=authorize,
        )
