# -*- mode: python ; coding: utf-8 -*-
# Keep the signed iPerf files together. PyInstaller also discovers their MSYS2
# imports and can duplicate those DLLs at the one-file archive root.
import json
import os
from pathlib import Path
import sys

root = Path(SPECPATH).parent.resolve()
sys.path.insert(0, str(root / 'packaging'))
from windows_archive import prune_duplicate_msys_dlls

tools = root / 'tools' / 'windows'
a = Analysis([str(root / 'homenetlens.py')], pathex=[str(root)],
             binaries=[], datas=[(str(tools), 'tools/windows')],
             hiddenimports=[], hookspath=[], hooksconfig={}, runtime_hooks=[],
             excludes=[], noarchive=False)
manifest = json.loads((tools / 'manifest.json').read_text(encoding='utf-8'))
a.binaries, a.datas = prune_duplicate_msys_dlls(a.binaries, a.datas, manifest)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [],
          name=os.environ['HOMENETLENS_BUILD_NAME'], debug=False,
          bootloader_ignore_signals=False, strip=False, upx=False,
          runtime_tmpdir=None, console=False, disable_windowed_traceback=False,
          icon=str(root / 'packaging' / 'homenetlens.ico'))
