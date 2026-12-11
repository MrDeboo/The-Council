# Build on Windows with Python 3.13 and the versions in requirements-build.txt.
from pathlib import Path

root = Path(SPECPATH)
icon = str(root / "assets" / "council.ico")
a = Analysis(
    [str(root / "council" / "__main__.py")],
    pathex=[str(root)],
    datas=[(str(root / "council" / "ui"), "council/ui"), (icon, "assets")],
    hiddenimports=["webview.platforms.winforms", "webview.platforms.edgechromium"],
    excludes=["playwright", "tkinter", "PIL", "pytest", "PyQt5", "PyQt6", "PySide6", "gi"],
)
exe = EXE(
    PYZ(a.pure), a.scripts, a.binaries, a.datas, [],
    name="Council", console=False, icon=icon, upx=False,
)
