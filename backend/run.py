"""Bibliobot, the downloadable edition: Shelf (books), Rewind (movies on disc) and
Game Finder (video games) in one local program.

Started by the double-click launchers next to this folder. It serves the three
apps on this computer only (127.0.0.1), opens the home page in the default
browser, and refreshes Rewind's new-arrivals grid in the background once a day
while it runs. Everything it saves (searches cache, watchlist, settings, the
arrivals feed) lives in ``~/.bibliobot``; deleting that folder resets it.
"""

import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

# When frozen into the desktop app, the bundled files live in sys._MEIPASS.
HERE = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
sys.path.insert(0, str(HERE / "src"))

# A frozen build carries its own copy of OpenSSL, which looks for trusted
# certificates where they sat on the build machine, a folder a user's computer
# does not have. On Mac and Windows, trust what the computer itself trusts (as
# browsers do), so networks that inspect secure traffic with their own
# certificate (common at work) keep working; certifi's bundle is the fallback.
if getattr(sys, "frozen", False):
    import certifi

    os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    if sys.platform in ("darwin", "win32") and os.environ.get("BIBLIOBOT_NO_TRUSTSTORE") != "1":
        try:
            import truststore

            truststore.inject_into_ssl()
        except Exception as exc:  # noqa: BLE001 - fall back to certifi's bundle
            print(f"system certificates unavailable, using the bundled list: {exc!r}", flush=True)

HOME = Path(os.environ.get("BIBLIOBOT_HOME", Path.home() / ".bibliobot"))
PREFERRED_PORT = int(os.environ.get("BIBLIOBOT_PORT", "8765"))
WATCH_EVERY_SECONDS = 24 * 60 * 60

# The three apps read their data locations from the environment when they are
# imported, so these must be set before the imports below.
os.environ.setdefault("LIBRARY_SEARCH_DATA_DIR", str(HOME / "books"))
os.environ.setdefault("GAME_FINDER_DATA_DIR", str(HOME / "games"))
os.environ.setdefault("DISC_FINDER_DATA_DIR", str(HOME / "movies"))
os.environ.setdefault("DISC_WATCH_DATA_DIR", str(HOME / "movies-watch"))
os.environ.setdefault("DISC_FINDER_ARRIVALS_FILE", str(HOME / "movies-watch" / "new_movies.json"))
os.environ.setdefault("OMDB_API_KEY_FILE", str(HOME / "omdb_api_key"))

import http.server  # noqa: E402
import socketserver  # noqa: E402

from flask import Flask, Response, redirect, request  # noqa: E402
from werkzeug.middleware.dispatcher import DispatcherMiddleware  # noqa: E402
from werkzeug.serving import run_simple  # noqa: E402

from disc_finder import disc_movies_watch  # noqa: E402
from disc_finder import runner as movies_app  # noqa: E402
from game_finder import runner as games_app  # noqa: E402
from library_search import runner as books_app  # noqa: E402
from library_search.catalog import HttpFetcher  # noqa: E402

_STATUS_FILE = HOME / "status.json"


def _server_bind_without_name_lookup(self) -> None:
    """Python's web server looks up a name for its own address when it starts
    (a reverse lookup of 127.0.0.1). A Mac may send that lookup over the home
    network, which can make macOS ask for local network access. The name is only
    used in messages, so use the address itself."""
    socketserver.TCPServer.server_bind(self)
    host, port = self.server_address[:2]
    self.server_name = host
    self.server_port = port


http.server.HTTPServer.server_bind = _server_bind_without_name_lookup


def _open_in_browser(url: str) -> bool:
    # In the workspace these apps open a catalog page in a workspace window; here
    # the server runs on the user's own computer, so their browser is the window.
    return webbrowser.open_new_tab(url)


def _install_bundled_key() -> None:
    """Copy a movie-info key shipped inside the download (if the sender chose to
    include one) into the user's data folder, without overwriting their own."""
    bundled = HERE / "omdb_api_key"
    target = Path(os.environ["OMDB_API_KEY_FILE"])
    if bundled.is_file() and not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(bundled.read_text().strip())


def network_check() -> None:
    """Log, for a few sites the finders depend on, whether the finders' own
    fetcher can reach them, and if not, the underlying reason, plus the
    certificate and proxy settings in use."""
    import ssl
    import traceback

    from library_search.catalog import CatalogError

    paths = ssl.get_default_verify_paths()
    cert_file = os.environ.get("SSL_CERT_FILE") or ""
    print(
        f"network check: certificate file {cert_file!r} exists={os.path.isfile(cert_file)}; "
        f"default file {paths.openssl_cafile!r} exists={os.path.isfile(paths.openssl_cafile or '')}; "
        f"system certificates {'on' if 'truststore' in repr(ssl.SSLContext) else 'off'}; "
        f"proxies {urllib.request.getproxies()}",
        flush=True,
    )
    fetcher = HttpFetcher()
    for url in (
        "https://github.com/",
        "https://openlibrary.org/",
        "https://gateway.bibliocommons.com/v2/libraries/paloalto/rss/search?query=dune&searchType=smart",
    ):
        started = time.time()
        try:
            text = fetcher.get_text(url)
            print(f"network check: ok {url} ({len(text)} characters, {time.time() - started:.1f}s)", flush=True)
        except CatalogError as error:
            cause = error.__cause__
            reason = getattr(cause, "reason", None)
            print(
                f"network check: FAILED {url} after {time.time() - started:.1f}s: {cause!r} (reason: {reason!r})",
                flush=True,
            )
            print("".join(traceback.format_exception(cause)).strip()[-1500:], flush=True)


def _read_status() -> dict:
    try:
        return json.loads(_STATUS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def _write_status(status: dict) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    _STATUS_FILE.write_text(json.dumps(status, indent=2))


def _refresh_arrivals_once() -> None:
    status = _read_status()
    status["arrivals_state"] = "checking"
    _write_status(status)
    fetcher = HttpFetcher()
    try:
        if not status.get("arrivals_seeded"):
            # First run: fill the arrivals grid with what the libraries added
            # recently, rather than starting empty and waiting a day.
            disc_movies_watch.backfill(fetcher)
            status["arrivals_seeded"] = True
        else:
            disc_movies_watch.run_once(fetcher, deliver=False, persist=True)
        status["arrivals_checked_at"] = time.time()
        status["arrivals_state"] = "ok"
    except Exception as exc:  # noqa: BLE001 - a failed check must never take the app down
        status["arrivals_state"] = "failed"
        status["arrivals_error"] = str(exc)[:300]
    _write_status(status)


def _arrivals_loop() -> None:
    while True:  # noqa: daemon loop, ends with the program
        last = _read_status().get("arrivals_checked_at") or 0
        wait = last + WATCH_EVERY_SECONDS - time.time()
        if wait > 0:
            time.sleep(min(wait, 3600))
            continue
        _refresh_arrivals_once()


def build_app() -> DispatcherMiddleware:
    for flask_app, key in (
        (books_app.app, "library_search_opener"),
        (games_app.app, "game_finder_opener"),
        (movies_app.app, "disc_finder_opener"),
    ):
        flask_app.config[key] = _open_in_browser

    hub = Flask("bibliobot_hub", static_folder=None)

    @hub.route("/")
    def home() -> Response:
        return Response((HERE / "home.html").read_text(encoding="utf-8"), mimetype="text/html")

    # The finders' pages load two modules from the workspace they were built in,
    # which connect them to its window manager. Here there is no workspace, so the
    # same names serve modules that do nothing and links stay plain links.
    shell_stubs = {
        "app_contract.js": "export function connectToShell() { return { location() {} }; }\n",
        "context_menu.js": "export function installElementContextMenu() {}\n",
    }

    @hub.route("/_static/<name>")
    def shell_stub(name: str) -> Response:
        if name not in shell_stubs:
            return Response("not found", status=404)
        return Response(shell_stubs[name], mimetype="text/javascript")

    @hub.route("/health")
    def health() -> Response:
        return Response('{"status": "ok", "app": "bibliobot"}', mimetype="application/json")

    key_file = Path(os.environ["OMDB_API_KEY_FILE"])

    @hub.route("/api/status")
    def status() -> Response:
        payload = dict(_read_status())
        payload["has_movie_key"] = key_file.is_file() and bool(key_file.read_text().strip())
        return Response(json.dumps(payload), mimetype="application/json")

    @hub.route("/api/movie-key", methods=["POST"])
    def movie_key() -> Response:
        key = "".join(ch for ch in (request.get_json(silent=True) or {}).get("key", "") if ch.isalnum())
        if not key:
            return Response('{"ok": false}', status=400, mimetype="application/json")
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_text(key)
        return Response('{"ok": true}', mimetype="application/json")

    # Each app's page uses relative links ("api/search"), so it must be served
    # with a trailing slash for them to resolve under its prefix.
    for prefix in ("books", "movies", "games"):
        hub.add_url_rule(f"/{prefix}", f"{prefix}_slash", lambda p=prefix: redirect(f"/{p}/"))

    return DispatcherMiddleware(
        hub, {"/books": books_app.app, "/movies": movies_app.app, "/games": games_app.app}
    )


def _already_running(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1) as resp:
            return b"bibliobot" in resp.read()
    except OSError:
        return False


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        return sock.connect_ex(("127.0.0.1", port)) != 0


def _pick_port() -> int:
    for port in range(PREFERRED_PORT, PREFERRED_PORT + 50):
        if _port_free(port):
            return port
    raise SystemExit("Bibliobot could not find a free port to run on.")


def _exit_when_parent_closes() -> None:
    """In the desktop app, the window holds this program's input open. When the
    window goes away (even by crashing), input ends and the server quits with it."""
    try:
        while sys.stdin.read(1024):
            pass
    finally:
        os._exit(0)


def main() -> None:
    desktop = os.environ.get("BIBLIOBOT_DESKTOP") == "1"
    if desktop:
        threading.Thread(target=_exit_when_parent_closes, name="parent-watch", daemon=True).start()
    elif _already_running(PREFERRED_PORT):
        url = f"http://127.0.0.1:{PREFERRED_PORT}/"
        print(f"Bibliobot is already running. Opening {url}")
        webbrowser.open_new_tab(url)
        return

    HOME.mkdir(parents=True, exist_ok=True)
    _install_bundled_key()
    port = _pick_port()
    url = f"http://127.0.0.1:{port}/"

    threading.Thread(target=_arrivals_loop, name="arrivals", daemon=True).start()
    threading.Thread(target=network_check, name="network-check", daemon=True).start()
    if not desktop and os.environ.get("BIBLIOBOT_NO_BROWSER") != "1":
        threading.Timer(1.0, lambda: webbrowser.open_new_tab(url)).start()

    if desktop:
        # The desktop window reads this line to learn where to point itself.
        print(f"BIBLIOBOT_URL={url}", flush=True)
    print("", flush=True)
    print("  Bibliobot is running.")
    print(f"  Open {url} in your browser if it did not open by itself.")
    print("  Keep this window open while you use it. Close it to quit.")
    print("", flush=True)
    # Hide the web server's developer warning and per-request lines from the window.
    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    run_simple("127.0.0.1", port, build_app(), threaded=True, use_reloader=False, use_debugger=False)


if __name__ == "__main__":
    main()
