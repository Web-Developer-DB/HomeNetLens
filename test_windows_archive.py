"""The Windows build may remove only redundant, manifest-verified MSYS2 DLLs."""
from hashlib import sha256
import importlib.util
from pathlib import Path
import tempfile
import unittest

spec = importlib.util.spec_from_file_location('windows_archive', Path(__file__).parent / 'packaging/windows_archive.py')
windows_archive = importlib.util.module_from_spec(spec)
spec.loader.exec_module(windows_archive)


class ArchiveTests(unittest.TestCase):
    def test_exact_duplicates_are_pruned_without_removing_adjacent_tools(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            original = base / 'original.dll'
            identical = base / 'identical.dll'
            different = base / 'different.dll'
            original.write_bytes(b'original tool dependency')
            identical.write_bytes(original.read_bytes())
            different.write_bytes(b'different dependency')
            digest = sha256(original.read_bytes()).hexdigest()
            manifest = {name: {'sha256': digest} for name in ('msys-2.0.dll', 'msys-crypto-4.dll', 'msys-only.dll', 'other.dll')}
            binaries = [('msys-2.0.dll', str(original), 'BINARY'),
                        ('msys-crypto-4.dll', str(different), 'BINARY'),
                        ('msys-only.dll', str(original), 'BINARY'),
                        ('other.dll', str(original), 'BINARY')]
            datas = [(r'tools\windows\MSYS-2.0.dll', str(identical), 'DATA'),
                     ('tools/windows/msys-crypto-4.dll', str(identical), 'DATA'),
                     ('tools/windows/other.dll', str(identical), 'DATA'),
                     ('tools/windows/iperf.exe', str(original), 'DATA')]
            new_binaries, new_datas = windows_archive.prune_duplicate_msys_dlls(binaries, datas, manifest)
            self.assertEqual(new_binaries, binaries[1:])
            self.assertEqual(new_datas, datas)
            self.assertEqual(len(binaries), 4)

    def test_wrong_manifest_hash_never_removes_an_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            dependency = Path(directory) / 'msys-2.0.dll'
            dependency.write_bytes(b'actual')
            binaries = [('msys-2.0.dll', str(dependency), 'BINARY')]
            datas = [('tools/windows/msys-2.0.dll', str(dependency), 'DATA')]
            manifest = {'msys-2.0.dll': {'sha256': sha256(b'expected').hexdigest()}}
            self.assertEqual(windows_archive.prune_duplicate_msys_dlls(binaries, datas, manifest), (binaries, datas))
