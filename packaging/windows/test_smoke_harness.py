"""Pure stdlib guard checks, independent of the frozen application build."""
import os
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from smoke_portable import child_environment, extract_new


class SmokeHarnessTests(unittest.TestCase):
    def test_extract_real_file_no_overwrite(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / 'a.zip'
            with zipfile.ZipFile(archive, 'w') as z:
                z.writestr('CreditDSS/тест.txt', b'fixture')
            target = root / 'кириллица и пробел'
            extract_new(archive, target, {'CreditDSS'})
            self.assertEqual((target / 'CreditDSS/тест.txt').read_bytes(), b'fixture')
            with self.assertRaises(RuntimeError):
                extract_new(archive, target, {'CreditDSS'})

    def test_reject_unsafe_archive_before_extraction(self):
        for names in [('CreditDSS/../escape',), ('elsewhere/foo',), ('CreditDSS/a', 'CreditDSS/A'), ('CreditDSS/a:b',), ('CreditDSS\\escape',)]:
            with self.subTest(names=names), tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                archive = root / 'a.zip'
                with zipfile.ZipFile(archive, 'w') as z:
                    for name in names:
                        z.writestr(name, b'fixture')
                with self.assertRaises(RuntimeError):
                    extract_new(archive, root / 'output', {'CreditDSS'})
                self.assertFalse((root / 'output').exists())

    def test_reject_link(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / 'a.zip'
            with zipfile.ZipFile(archive, 'w') as z:
                item = zipfile.ZipInfo('CreditDSS/link')
                item.create_system = 3
                item.external_attr = (stat.S_IFLNK | 0o777) << 16
                z.writestr(item, '../outside')
            with self.assertRaises(RuntimeError):
                extract_new(archive, root / 'output', {'CreditDSS'})
            self.assertFalse((root / 'output').exists())

    def test_child_does_not_inherit_config_or_builder_paths(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {'CREDITDSS_DATABASE_URL': 'forbidden', 'PYTHONPATH': 'builder', 'VIRTUAL_ENV': 'builder', 'PATH': 'builder'}):
            env = child_environment(Path(temp), 18001)
            for k in ('CREDITDSS_DATABASE_URL', 'PYTHONPATH', 'VIRTUAL_ENV'):
                self.assertNotIn(k, env)
            self.assertNotIn('builder', env['PATH'])
            self.assertEqual(env['CREDITDSS_PORT'], '18001')
            self.assertEqual(env['CREDITDSS_HOST'], '127.0.0.1')


if __name__ == '__main__':
    unittest.main()
