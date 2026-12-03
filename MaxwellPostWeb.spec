# -*- mode: python ; coding: utf-8 -*-
"""
MaxwellPostWeb.spec —— MaxwellPost OinkUI 单文件 exe 打包配置

用法：
    py -3.12 -m PyInstaller MaxwellPostWeb.spec --noconfirm --clean
    或直接双击 打包OinkUI_exe.cmd

产物：dist/MaxwellPost_OinkUI.exe
特点：
  * 真正单文件 exe：内嵌 server.py + api/ + web/dist/ + numpy + tkinter + 全部后端脚本 + 图标
  * 双击直接无黑窗后台启动本地服务（127.0.0.1:8771），并以 Edge --app 独立窗口打开
  * 任何 Windows 电脑无需安装 Python / Node.js 即可直接打开与使用 Matrix 等效；
    若需连接 AEDT，只需在「总览 / 扫描 → 环境设置」指向该机带 PyAEDT 的 python.exe
"""

a = Analysis(
    ['server.py'],
    pathex=['.'],
    binaries=[],
    datas=[
        ('web/dist', 'web/dist'),
        ('aedt_gui_backend.py', '.'),
        ('current_integral_pipeline.py', '.'),
        ('aedt_env.py', '.'),
        ('section_cs.py', '.'),
        ('indcalc_core.py', '.'),
        ('maxwell_m.ico', '.'),
    ],
    hiddenimports=[
        'numpy',
        'indcalc_core',
        'tkinter',
        'tkinter.filedialog',
        'api',
        'api.store',
        'api.dialog_service',
        'api.runner_service',
        'api.matrix_service',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'pytest',
        'IPython',
        'tkinter.test',
        'PySide6',
        'PyQt5',
        'PyQt6',
        'matplotlib',
        'PIL',
        'scipy',
        'pandas',
        'unittest',
    ],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='MaxwellPost_OinkUI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon='maxwell_m.ico',
)
