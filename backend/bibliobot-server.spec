# PyInstaller recipe for the Bibliobot server that the desktop window starts.
# Build from this folder:  pyinstaller --noconfirm bibliobot-server.spec
# Output: dist/bibliobot-server/ (a folder holding the program and its libraries).
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [("home.html", ".")]
for app in ("library_search", "disc_finder", "game_finder"):
    datas.append((f"src/{app}/assets", f"{app}/assets"))
datas += collect_data_files("tzdata")
datas += collect_data_files("certifi")

hidden = []
for app in ("library_search", "disc_finder", "game_finder"):
    hidden += collect_submodules(app)

a = Analysis(
    ["run.py"],
    pathex=["src"],
    datas=datas,
    hiddenimports=hidden + collect_submodules("tzdata") + ["certifi"],
    excludes=["tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="bibliobot-server", console=True)
coll = COLLECT(exe, a.binaries, a.datas, name="bibliobot-server")
