# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['menubar.py'],
    pathex=[],
    binaries=[],
    datas=[('ui', 'ui'), ('helm.icns', '.'), ('helm_icon.png', '.'), ('HelmFrame.apk', '.'), ('samsung_ca', 'samsung_ca')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='Helm',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['helm.icns'],
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='Helm',
)
app = BUNDLE(
    coll,
    name='Helm.app',
    icon='helm.icns',
    bundle_identifier=None,
)
