# Bibliobot

Search every Bay Area BiblioCommons library at once for books (Shelf), movies on disc (Rewind) and video games (Game Finder).

Download page: https://akamarkman.github.io/bibliobot-desktop/

## How it is put together

- `backend/` the search server (Python). `run.py` serves the three finders on this computer only.
- `desktop/` the app window (Electron). It starts the bundled server and shows it.
- `docs/` the download page, published with GitHub Pages.
- `legacy/` the original double-click edition, attached to the release as-is.
- `.github/workflows/build.yml` builds the Mac, Windows and Linux installers. Push a tag (`git tag v1.0.1 && git push --tags`) to build them and attach them to a release.

## Building locally

```
cd backend && pip install -r requirements.txt pyinstaller && pyinstaller --noconfirm bibliobot-server.spec
cd ../desktop && npm ci && npm run dist
```
