# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['server.py'],
    pathex=[],
    binaries=[],
    datas=[('index.html', '.'), ('modeltrace/unified_bank.json', 'modeltrace'), ('modeltrace/fingerprint-core.js', 'modeltrace'), ('modeltrace/LICENSE', 'modeltrace')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
# Some Python distributions load this file from beside ssl.py for every TLS context.
import sysconfig
from pathlib import Path
ssl_dir = Path(sysconfig.get_path("stdlib"))
pem = ssl_dir / "codex-rejected-cas.pem"
ssl_py = ssl_dir / "ssl.py"
if pem.is_file():
    a.datas.append((pem.name, str(pem), "DATA"))
elif ssl_py.is_file() and "codex-rejected-cas.pem" in ssl_py.read_text(encoding="utf-8"):
    raise FileNotFoundError(pem)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='ccswitch-sniffer',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
