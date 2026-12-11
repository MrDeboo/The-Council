# Build on Windows with Python 3.13 and the versions in requirements-build.txt.
from pathlib import Path

root = Path(SPECPATH)
assets = ['index.html', 'style.css', 'ui.js', 'settings.js', 'markdown-it.min.js', 'markdown-it-LICENSE.txt', 'council.ico']
a = Analysis([str(root / 'app.py')], pathex=[str(root)],
             datas=[(str(root / item), '.') for item in assets],
             hiddenimports=['webview.platforms.winforms', 'webview.platforms.edgechromium'],
             excludes=['playwright', 'tkinter', 'PIL', 'pytest', 'PyQt5', 'PyQt6', 'PySide6', 'gi'])
exe = EXE(PYZ(a.pure), a.scripts, a.binaries, a.datas, [], name='Council',
          console=False, icon=str(root / 'council.ico'), upx=False)
