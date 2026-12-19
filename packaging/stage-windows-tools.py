"""Copy the two MSYS2 clients and their DLL dependencies from an installed MSYS2."""
from collections import deque
from hashlib import sha256
from pathlib import Path
import json
import shutil
import socket
import subprocess
import sys
from time import sleep

import pefile


def imports(path):
    with pefile.PE(str(path), fast_load=True) as image:
        directories = ['IMAGE_DIRECTORY_ENTRY_IMPORT', 'IMAGE_DIRECTORY_ENTRY_DELAY_IMPORT']
        image.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY[n] for n in directories])
        for attribute in ('DIRECTORY_ENTRY_IMPORT', 'DIRECTORY_ENTRY_DELAY_IMPORT'):
            for entry in getattr(image, attribute, ()):
                yield entry.dll.decode('ascii').lower()


def packages(root, name):
    """Match the signed pacman database to files copied from its installed packages."""
    for description in (root / 'var/lib/pacman/local').glob('*/desc'):
        file_list = description.with_name('files')
        if not file_list.exists() or 'usr/bin/' + name not in file_list.read_text(encoding='utf-8').splitlines():
            continue
        fields = {}
        for lines in description.read_text(encoding='utf-8').split('\n\n'):
            key, _, value = lines.partition('\n')
            if key:
                fields[key.strip('%')] = value.strip()
        return {'name': fields['NAME'], 'version': fields['VERSION'],
                'license': fields.get('LICENSE', ''), 'url': fields.get('URL', ''),
                'package_page': f"https://packages.msys2.org/packages/{fields['NAME']}?variant=x86_64"}
    raise ValueError(f'No MSYS2 package ownership found for {name}')


def stage(root, output):
    binary_dir = root / 'usr/bin'
    source_bins = {p.name.lower(): p for p in binary_dir.iterdir() if p.suffix.lower() in ('.exe', '.dll')}
    notices = output / 'licenses'
    notices.mkdir(parents=True, exist_ok=True)
    pending = deque(['iperf.exe', 'iperf3.exe'])
    manifest = {}
    seen_packages = set()
    while pending:
        name = pending.popleft()
        if name in manifest:
            continue
        source = source_bins[name]
        shutil.copy2(source, output / source.name)
        package = packages(root, source.name)
        manifest[name] = {**package, 'sha256': sha256(source.read_bytes()).hexdigest()}
        pending.extend(dll for dll in imports(source) if dll in source_bins and dll not in manifest)
        package_name = package['name']
        if package_name not in seen_packages:
            licenses = root / 'usr/share/licenses' / package_name
            if licenses.is_dir():
                shutil.copytree(licenses, notices / package_name, dirs_exist_ok=True)
            if package_name.startswith('msys2-runtime'):
                docs = root / 'usr/share/doc/Cygwin'
                (notices / package_name).mkdir(exist_ok=True)
                for name in ('COPYING', 'CYGWIN_LICENSE'):
                    shutil.copy2(docs / name, notices / package_name / name)
            seen_packages.add(package_name)
    if 'msys-2.0.dll' not in manifest:
        raise ValueError('Expected the signed MSYS2 runtime dependency')
    (output / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    for client, version_flag in [('iperf.exe', '-v'), ('iperf3.exe', '--version')]:
        subprocess.run([str((output / client).resolve()), version_flag], check=True, timeout=10)
    for reverse in (False, True):
        verify_iperf3((output / 'iperf3.exe').resolve(), reverse)



def verify_iperf3(client, reverse):
    """Run a local transfer in each direction without a separate network peer."""
    with socket.socket() as port_socket:
        port_socket.bind(('127.0.0.1', 0))
        port = str(port_socket.getsockname()[1])
    with subprocess.Popen([str(client), '-s', '-1', '-B', '127.0.0.1', '-p', port],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as server:
        args = [str(client), '-c', '127.0.0.1', '-B', '127.0.0.1', '-p', port, '-t', '1', '-J']
        if reverse:
            args.append('-R')
        try:
            for _ in range(10):
                sleep(.25)
                result = subprocess.run(args, capture_output=True, timeout=7, check=False)
                if result.returncode == 0:
                    transfer = json.loads(result.stdout)['end']['sum_received']
                    if transfer['bits_per_second'] > 0:
                        return
                    break
                if server.poll() is not None:
                    break
            raise RuntimeError(f'iPerf3 loopback did not complete (reverse={reverse}): {result.stdout!r}')
        finally:
            if server.poll() is None:
                server.terminate()


if __name__ == '__main__':
    stage(Path(sys.argv[1]), Path(sys.argv[2]))
