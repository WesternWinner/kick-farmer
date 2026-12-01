# PyInstaller build for the desktop app:  .venv/bin/pyinstaller kickfarmer.spec --noconfirm
# macOS -> dist/Kick Farmer.app      Windows -> dist/Kick Farmer/Kick Farmer.exe
import sys
from PyInstaller.utils.hooks import collect_all, collect_submodules

import re
VERSION = re.search(r'__version__ = "([^"]+)"', open("kickfarm/__init__.py").read()).group(1)
datas = [("kickfarm/static", "kickfarm/static")]
binaries = []
hidden = collect_submodules("kickfarm") + collect_submodules("pystray")
pkgs = ["curl_cffi", "webview"]
if sys.platform == "win32":  # pywebview's Windows backend (Edge WebView2 via .NET)
    pkgs += ["clr_loader", "pythonnet"]
for pkg in pkgs:
    d, b, h = collect_all(pkg)
    datas += d; binaries += b; hidden += h

a = Analysis(["launcher.py"], datas=datas, binaries=binaries, hiddenimports=hidden,
             excludes=["tkinter", "PyQt5", "PyQt6", "PySide2", "PySide6", "gi"])
pyz = PYZ(a.pure)
icon = "build_assets/icon.icns" if sys.platform == "darwin" else "build_assets/icon.ico"
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="Kick Farmer", console=False,
          icon=icon, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="Kick Farmer", upx=False)

if sys.platform == "darwin":
    app = BUNDLE(coll, name="Kick Farmer.app", icon=icon, bundle_identifier="com.kickfarmer.app",
                 version=VERSION,
                 # a normal app: the dashboard window has a Dock icon; the menu-bar part
                 # hides itself from the Dock when it starts (see kickfarm/app.py)
                 info_plist={"CFBundleShortVersionString": VERSION,
                             "NSHighResolutionCapable": True,
                             "LSMinimumSystemVersion": "11.0"})
