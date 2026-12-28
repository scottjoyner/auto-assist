import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import native_replay_dependencies as deps


def entry(path, raw):
    return path, hashlib.sha1(b'blob %d\0' % len(raw) + raw).hexdigest(), len(raw)


class DependencyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.auto = Path(tmp.name) / 'auto'
        self.video = Path(tmp.name) / 'video'
        self.auto.mkdir()
        (self.video / 'tests').mkdir(parents=True)
        self.a = b'fixture auto\n'
        self.v = b'fixture video\n'
        (self.auto / 'a.py').write_bytes(self.a)
        (self.video / 'tests/v.py').write_bytes(self.v)
        self.ap = entry('a.py', self.a)
        self.vp = entry('tests/v.py', self.v)

    def verify(self):
        with patch.object(deps, 'AUTO', (self.ap,)), patch.object(deps, 'VIDEO', (self.vp,)):
            return deps.verify(self.auto, self.video)

    def test_complete_exact_census(self):
        self.assertEqual(self.verify(), (('auto-assist', *self.ap[:2]),
                                         ('video-automation', *self.vp[:2])))

    def test_missing_dependency(self):
        (self.video / 'tests/v.py').unlink()
        with self.assertRaisesRegex(ValueError, 'missing dependency'):
            self.verify()

    def test_same_size_mutation(self):
        (self.auto / 'a.py').write_bytes(b'x' * len(self.a))
        with self.assertRaisesRegex(ValueError, 'blob mismatch'):
            self.verify()

    def test_oversized_dependency(self):
        (self.auto / 'a.py').write_bytes(self.a + b'x')
        with self.assertRaisesRegex(ValueError, 'size mismatch'):
            self.verify()

    def test_symlink_file(self):
        file = self.auto / 'a.py'
        file.rename(self.auto / 'target')
        file.symlink_to(self.auto / 'target')
        with self.assertRaisesRegex(ValueError, 'symlink refused'):
            self.verify()

    def test_symlink_directory(self):
        (self.video / 'tests').rename(self.video / 'target')
        (self.video / 'tests').symlink_to(self.video / 'target', target_is_directory=True)
        with self.assertRaisesRegex(ValueError, 'symlink refused'):
            self.verify()

    def test_wrong_root(self):
        with self.assertRaisesRegex(ValueError, 'invalid checkout root'):
            deps.verify(self.auto / 'missing', self.video)

    def test_fixed_census_and_empty_checkout_refused(self):
        self.assertEqual((len(deps.AUTO), len(deps.VIDEO)), (7, 10))
        self.assertEqual(len({x[0] for x in deps.AUTO + deps.VIDEO}), 17)
        with self.assertRaisesRegex(ValueError, 'missing dependency: narration_binding.py'):
            deps.verify(self.auto, self.video)
