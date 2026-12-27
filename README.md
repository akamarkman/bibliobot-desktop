# Bibliobot

Search every Bay Area BiblioCommons library at once for books (Shelf), movies on disc (Rewind) and video games (Game Finder).

Download page: https://akamarkman.github.io/bibliobot-desktop/

## How it is put together

- `backend/src/` holds the three finders (Shelf, Rewind, Game Finder). They are a copy of the apps in the workspace where they are developed; refresh it there with `system/exports/bibliobot_download/sync_desktop.py` before a release, and never edit them here.
- `backend/run.py` serves the three finders on this computer only.
- `backend/bibliobot_window.py` is the desktop app: it runs that server inside itself and shows it in a window drawn by the computer's own web engine (pywebview: Safari's engine on a Mac, Edge WebView2 on Windows). On Linux it opens in the web browser instead. It also checks GitHub for new versions.
- `backend/bibliobot.spec` packs it with PyInstaller; `backend/installer/windows.iss` makes the Windows installer (Inno Setup).
- `backend/version.py` holds the version; the release tag must match it.
- `docs/` the download page, published with GitHub Pages.
- `legacy/` the original double-click edition, attached to the release as-is.
- `.github/workflows/build.yml` builds the downloads, starts each Mac and Windows build once to run a real search, and attaches them to a release. Push a tag (`git tag v1.1.0 && git push --tags`) to build and release.

Versions up to 1.0.2 were Electron apps; their source is in this history before 1.1.0.

## Building locally

```
cd backend && pip install -r requirements.txt pyinstaller pillow && pyinstaller --noconfirm bibliobot.spec
```
