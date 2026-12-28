"""MC-014M.4: offline source-closure preflight for native response integration.

Checks exact pinned Git blob identities without importing media code or running
Git. Caller supplies two isolated checkout roots. This is not an import sandbox,
a signature check, or protection against concurrent checkout modification.
"""
from pathlib import Path
import hashlib

AUTO_COMMIT = 'e696710b7603e525a85567133ff56d80faadb4ba'
VIDEO_COMMIT = '0571225e66a6e13be29df792d735aad0fbf1d5d3'
AUTO = (
    ('narration_binding.py', 'd902d3d72825a326ffe7016d5d4852cd37643177', 6304),
    ('review_gate_evidence.py', '1fd173ebd7f00fa61bf70475d87e3e604e8eccba', 5692),
    ('native_delivery_gate.py', 'cbb755a12b16089bf696a66751362be3ab1b4581', 2926),
    ('native_dispatch_response.py', 'fde5428c6491bdb9610bbc1d3b8b7fb64ed13695', 3630),
    ('test_native_dispatch_response.py', '1cdd0d750064648fcdb508547529c1659b354748', 5567),
    ('native_response_journal.py', 'c94b3fa68856d94f2f165d13e291c98f27c98bc8', 5878),
    ('native_response_replay.py', 'bc909fc8d1617f02c2313d90c2d71fac4b8b2289', 2513),
)
VIDEO = (
    ('media_delivery_review_dispatch.py', '3a75fcb4e9dc25536d2ae73e7bbd947be7a39806', 1982),
    ('media_delivery_snapshot.py', 'c4babe798f88fb88b1b9b94c2edaa4f8a4829d37', 1249),
    ('media_delivery_decisions.py', 'f5a4ebf667bda1135d36452c6002dc8d329e149e', 1590),
    ('media_av_delivery.py', '2848b39ee5490a42f6e5ed94b9f9264c75871606', 10537),
    ('media_delivery_review.py', '2c56b71caf582ff2245c54b3874defdf598d074f', 3992),
    ('media_review_decisions.py', 'a93b9bf39483d6351cc3882d079719d655e57fd0', 8495),
    ('media_review_snapshot.py', '6c9287171e5f536da42a2dc6773e4cbe6ad65c46', 4189),
    ('tests/test_media_delivery_snapshot.py', 'bc856b2bc25367a6f07eab134cf54ae071f26e42', 3390),
    ('tests/test_media_delivery_review.py', '210ce54b3f7720929ddceb4a49e5c1bfa9747041', 3901),
    ('tests/test_media_av_delivery.py', '79d2eea34ea86890f11400ca9d55e8088d7704a3', 5591),
)


def _verify_one(root, entry):
    relative, expected, size = entry
    path = root
    for component in Path(relative).parts:
        path = path / component
        if path.is_symlink():
            raise ValueError(f'symlink refused: {relative}')
    if not path.is_file():
        raise ValueError(f'missing dependency: {relative}')
    with path.open('rb') as stream:
        raw = stream.read(size + 1)
    if len(raw) != size:
        raise ValueError(f'dependency size mismatch: {relative}')
    actual = hashlib.sha1(b'blob %d\0' % size + raw).hexdigest()
    if actual != expected:
        raise ValueError(f'dependency blob mismatch: {relative}')
    return relative, actual


def verify(auto_media_root, video_root):
    """Return exact 17-file census only after every fixed dependency matches.

    auto_media_root is the research/media_command directory, video_root the
    Video Automation repository root. No media processing is performed.
    """
    result = []
    for label, root, entries in (('auto-assist', auto_media_root, AUTO),
                                 ('video-automation', video_root, VIDEO)):
        root = Path(root)
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f'invalid checkout root: {label}')
        for entry in entries:
            relative, sha = _verify_one(root, entry)
            result.append((label, relative, sha))
    return tuple(result)
