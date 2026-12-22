"""Remove only byte-identical MSYS2 DLL copies outside their intended tool directory."""
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import sys


def normalized(destination):
    return PureWindowsPath(destination).as_posix().lower()


def msys_dll(name):
    return name.startswith('msys-') and name.endswith('.dll') and '/' not in name


def prune_duplicate_msys_dlls(binaries, datas, manifest):
    """Keep every adjacent, manifest-pinned DLL; do not touch unrelated libraries."""
    entries = {normalized(dest): source for dest, source, _ in [*binaries, *datas]}
    redundant = set()
    for name, metadata in manifest.items():
        name = name.lower()
        adjacent = f'tools/windows/{name}'
        if not msys_dll(name) or name not in entries or adjacent not in entries:
            continue
        expected = metadata['sha256']
        if all(sha256(Path(entries[key]).read_bytes()).hexdigest() == expected for key in (name, adjacent)):
            redundant.add(name)
    def keep(toc):
        return [entry for entry in toc if normalized(entry[0]) not in redundant]
    return keep(binaries), keep(datas)


def verify_frozen_tools(exe, manifest):
    """Check the actual one-file archive against the staged signed-package hashes."""
    from PyInstaller.archive.readers import CArchiveReader
    archive = CArchiveReader(str(exe))
    entries = {normalized(name): name for name in archive.toc}
    for name, metadata in manifest.items():
        adjacent = f'tools/windows/{name.lower()}'
        if adjacent not in entries:
            raise RuntimeError(f'Missing bundled tool dependency: {name}')
        if sha256(archive.extract(entries[adjacent])).hexdigest() != metadata['sha256']:
            raise RuntimeError(f'Bundled tool does not match the manifest: {name}')
        if msys_dll(name.lower()) and name.lower() in entries:
            raise RuntimeError(f'Redundant MSYS2 DLL in one-file archive: {name}')
    print(f'Verified {len(manifest)} bundled tool files and no duplicate root MSYS2 DLLs.')


if __name__ == '__main__':
    verify_frozen_tools(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text(encoding='utf-8')))
