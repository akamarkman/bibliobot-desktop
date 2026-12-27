# PyInstaller recipe for the Bibliobot desktop app. Build from this folder:
#   pyinstaller --noconfirm bibliobot.spec
# Mac: dist/Bibliobot.app. Windows: dist/Bibliobot/ (packed by installer/windows.iss).
# Linux: dist/bibliobot/, which opens in the web browser (no built-in engine to borrow).
import sys

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

sys.path.insert(0, ".")
from version import VERSION  # noqa: E402

MAC = sys.platform == "darwin"
WINDOWS = sys.platform == "win32"
LINUX = not (MAC or WINDOWS)

datas = [("home.html", ".")]
for app in ("library_search", "disc_finder", "game_finder"):
    datas.append((f"src/{app}/assets", f"{app}/assets"))
datas += collect_data_files("tzdata")
datas += collect_data_files("certifi")

hidden = ["run", "version", "certifi"] + collect_submodules("tzdata")
if not LINUX:
    hidden += collect_submodules("truststore")
for app in ("library_search", "disc_finder", "game_finder"):
    hidden += collect_submodules(app)

a = Analysis(
    ["bibliobot_window.py"],
    pathex=["src", "."],
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "webview"] if LINUX else ["tkinter"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="bibliobot" if LINUX else "Bibliobot",
    console=LINUX,
    icon="icon.png",
)
coll = COLLECT(exe, a.binaries, a.datas, name="bibliobot" if LINUX else "Bibliobot")

if MAC:
    app = BUNDLE(
        coll,
        name="Bibliobot.app",
        icon="icon.png",
        bundle_identifier="com.akamarkman.bibliobot",
        version=VERSION,
        info_plist={
            "CFBundleDisplayName": "Bibliobot",
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "LSApplicationCategoryType": "public.app-category.reference",
            # The window shows pages served by Bibliobot itself on this computer.
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        },
    )
