"""Bibliobot desktop app: runs the Bibliobot server (Shelf, Rewind and Game Finder)
inside this program and shows it in a window drawn by the computer's own web
engine (Safari's on a Mac, Edge's on Windows), so the download carries no browser
of its own. Closing the window quits. Searches and settings stay in ~/.bibliobot,
shared with the older editions.

On Linux there is no built-in engine to borrow, so it opens in the user's web
browser instead, like the classic edition.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from pathlib import Path

from version import VERSION

HOME = Path(os.environ.get("BIBLIOBOT_HOME", Path.home() / ".bibliobot"))
LOCK_FILE = HOME / "window.json"
LOG_FILE = HOME / "desktop.log"
RELEASES_PAGE = "https://github.com/akamarkman/bibliobot-desktop/releases"
LATEST_PAGE = RELEASES_PAGE + "/latest"
DOWNLOAD_PAGE = "https://akamarkman.github.io/bibliobot-desktop/"
FIRST_CHECK_SECONDS = 10
CHECK_EVERY_SECONDS = 6 * 60 * 60

# Catches clicks on links that leave this computer and hands them to the user's
# browser, so the window only ever shows Bibliobot's own pages.
_LINK_JS = """
(function(){
  if (window.__bibliobotLinks) return; window.__bibliobotLinks = true;
  document.addEventListener('click', function(e){
    var a = e.target && e.target.closest ? e.target.closest('a[href]') : null;
    if (!a) return;
    var url = new URL(a.getAttribute('href'), location.href);
    if (url.origin === location.origin || !/^https?:$/.test(url.protocol)) return;
    e.preventDefault();
    window.pywebview.api.open_external(url.href);
  }, true);
})();
"""


def _send_output_to_log() -> None:
    """A windowed program has no console (on Windows, nowhere to print at all), so
    everything printed goes to ~/.bibliobot/desktop.log instead."""
    HOME.mkdir(parents=True, exist_ok=True)
    log = open(LOG_FILE, "w", buffering=1, encoding="utf-8", errors="replace")  # noqa: SIM115 - lives for the program
    sys.stdout = log
    sys.stderr = log
    logging.basicConfig(stream=log, level=logging.INFO)


def _trace_network() -> None:
    """Diagnostic mode (BIBLIOBOT_TRACE_NET=1): log every address lookup and
    connection with where in the code it came from, to find what macOS counts as
    use of the local network."""
    import socket
    import traceback

    def where() -> str:
        frames = traceback.extract_stack()[:-2]
        return " < ".join(f"{Path(f.filename).name}:{f.lineno}:{f.name}" for f in frames[-6:])

    def wrap(owner, name):
        original = getattr(owner, name)

        def wrapper(*args, **kwargs):
            shown = args[1:] if owner is socket.socket else args
            print(f"NET {name} {shown!r:.120} from {where()}", flush=True)
            return original(*args, **kwargs)

        setattr(owner, name, wrapper)

    for name in ("connect", "connect_ex", "sendto", "bind"):
        wrap(socket.socket, name)
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr", "gethostname", "getfqdn"):
        wrap(socket, name)


def version_tuple(text: str) -> tuple[int, ...]:
    parts = []
    for piece in text.strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def is_newer(latest: str, current: str) -> bool:
    return version_tuple(latest) > version_tuple(current)


# -- one window at a time -------------------------------------------------------


def _focus_running_copy() -> bool:
    """If Bibliobot is already open, bring its window forward and return True."""
    try:
        port = int(json.loads(LOCK_FILE.read_text())["port"])
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/desktop/focus", timeout=2) as resp:
            return b"bibliobot" in resp.read()
    except (OSError, ValueError, KeyError, TypeError):
        return False


class _FocusRoute:
    """Wraps the Bibliobot web app with /desktop/focus, which a second launch
    calls to bring this window forward instead of opening another."""

    def __init__(self, app, on_focus):
        self.app = app
        self.on_focus = on_focus

    def __call__(self, environ, start_response):
        if environ.get("PATH_INFO") == "/desktop/focus":
            threading.Thread(target=self.on_focus, daemon=True).start()
            start_response("200 OK", [("Content-Type", "application/json")])
            return [b'{"app": "bibliobot"}']
        return self.app(environ, start_response)


# -- updates --------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # noqa: ANN002, ANN003 - urllib's signature
        return None


def latest_version() -> tuple[str | None, str]:
    """The newest published version, and if it could not be found, why (for the log).

    Reads where github.com/<repo>/releases/latest redirects to (.../tag/v1.2.3)
    rather than calling GitHub's API, which allows a computer only 60 calls an
    hour without an account and then refuses."""
    request = urllib.request.Request(LATEST_PAGE, method="HEAD", headers={"User-Agent": f"Bibliobot-desktop/{VERSION}"})
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=20) as resp:
            return None, f"expected a redirect, got HTTP {resp.status}"
    except urllib.error.HTTPError as error:
        location = error.headers.get("Location", "") if error.code in (301, 302, 303, 307, 308) else ""
        if "/releases/tag/" not in location:
            return None, f"HTTP {error.code} {location!r}"
        return location.rsplit("/releases/tag/", 1)[1].strip("/").lstrip("vV"), ""
    except (OSError, ValueError) as error:
        return None, f"{type(error).__name__}: {error}"


def windows_installer_url(version: str) -> str:
    return f"{RELEASES_PAGE}/download/v{version}/Bibliobot-{version}-windows-setup.exe"


class Updates:
    """Checks GitHub for a newer release. Windows downloads the new installer and
    runs it (Bibliobot closes and reopens); a Mac has no developer ID to install
    updates with, so it offers the download page instead."""

    def __init__(self, window):
        self.window = window
        self.offered: set[str] = set()
        self.lock = threading.Lock()

    def start(self) -> None:
        def loop():
            time.sleep(FIRST_CHECK_SECONDS)
            while True:
                self.check(manual=False)
                time.sleep(CHECK_EVERY_SECONDS)

        threading.Thread(target=loop, name="updates", daemon=True).start()

    def check_from_menu(self) -> None:
        # Menu actions run on the window's own thread; a dialog shown from there
        # would wait on itself, so the check runs on a thread of its own.
        threading.Thread(target=self.check, kwargs={"manual": True}, daemon=True).start()

    def check(self, manual: bool) -> None:
        if not self.lock.acquire(blocking=False):
            return
        try:
            self._check(manual)
        except Exception:  # noqa: BLE001 - a failed check must never take the app down
            logging.exception("update check failed")
        finally:
            self.lock.release()

    def _check(self, manual: bool) -> None:
        latest, problem = latest_version()
        if not latest:
            logging.warning("update check: could not find the latest version (%s)", problem)
            if manual:
                self.window.create_confirmation_dialog(
                    "Could not check for updates",
                    "Bibliobot could not reach its download page on GitHub. Check your internet connection and try again.",
                )
            return
        logging.info("update check: newest is %s, this is %s", latest, VERSION)
        if not is_newer(latest, VERSION):
            if manual:
                self.window.create_confirmation_dialog(
                    "Bibliobot is up to date", f"You have the newest version, {VERSION}."
                )
            return
        if latest in self.offered and not manual:
            return
        self.offered.add(latest)
        if sys.platform == "win32" and getattr(sys, "frozen", False):
            if self.window.create_confirmation_dialog(
                f"Bibliobot {latest} is available",
                f"You have {VERSION}. Install the new version now? Bibliobot will close and reopen by itself.",
            ):
                self._install_windows(windows_installer_url(latest), f"Bibliobot-{latest}-windows-setup.exe")
            return
        if self.window.create_confirmation_dialog(
            f"Bibliobot {latest} is available",
            f"You have {VERSION}. Open the download page to get the new version?",
        ):
            webbrowser.open(DOWNLOAD_PAGE)

    def _install_windows(self, url: str, name: str) -> None:
        target = Path(tempfile.gettempdir()) / name
        request = urllib.request.Request(url, headers={"User-Agent": f"Bibliobot-desktop/{VERSION}"})
        with urllib.request.urlopen(request, timeout=300) as resp, open(target, "wb") as out:
            while chunk := resp.read(1 << 16):
                out.write(chunk)
        # The installer waits for this window to close, replaces the app and
        # starts it again.
        subprocess.Popen(  # noqa: S603 - our own installer from our own release  # process-ok: runs the downloaded installer
            [str(target), "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART"],
            close_fds=True,
        )
        self.window.destroy()


# -- the window -----------------------------------------------------------------


class Api:
    """Functions the pages can call through window.pywebview.api."""

    def open_external(self, url: str) -> None:
        if url.startswith(("http://", "https://")):
            webbrowser.open(url)


def _windows_engine_missing() -> None:
    import ctypes

    message = (
        "Bibliobot needs Microsoft Edge WebView2, which comes with Windows 11 and up-to-date "
        "Windows 10. Install it from the page that opens next, then start Bibliobot again."
    )
    ctypes.windll.user32.MessageBoxW(None, message, "Bibliobot", 0x40)
    webbrowser.open("https://developer.microsoft.com/microsoft-edge/webview2/")


def main() -> None:
    if sys.platform.startswith("linux"):
        import run

        run.main()
        return

    _send_output_to_log()
    if os.environ.get("BIBLIOBOT_TRACE_NET") == "1":
        _trace_network()
    if _focus_running_copy():
        return

    import webview
    from webview.menu import Menu, MenuAction, MenuSeparator
    from werkzeug.serving import make_server

    import run

    HOME.mkdir(parents=True, exist_ok=True)
    run._install_bundled_key()  # noqa: SLF001 - shared start-up step
    port = run._pick_port()  # noqa: SLF001
    base = f"http://127.0.0.1:{port}"
    windows: list = []

    def focus() -> None:
        if windows:
            windows[0].restore()
            windows[0].show()

    logging.getLogger("werkzeug").setLevel(logging.ERROR)
    server = make_server("127.0.0.1", port, _FocusRoute(run.build_app(), focus), threaded=True)
    threading.Thread(target=server.serve_forever, name="server", daemon=True).start()
    threading.Thread(target=run._arrivals_loop, name="arrivals", daemon=True).start()  # noqa: SLF001
    threading.Thread(target=run.network_check, name="network-check", daemon=True).start()
    LOCK_FILE.write_text(json.dumps({"port": port, "pid": os.getpid()}))

    window = webview.create_window(
        "Bibliobot",
        f"{base}/",
        js_api=Api(),
        width=1240,
        height=860,
        min_size=(720, 520),
        background_color="#eceee7",
        text_select=True,
        zoomable=True,
    )
    windows.append(window)
    window.events.loaded += lambda: window.run_js(_LINK_JS)
    updates = Updates(window)

    def go(route: str):
        return lambda: window.load_url(base + route)

    menu = [
        Menu(
            "Go",
            [
                MenuAction("Home", go("/")),
                MenuAction("Shelf (books)", go("/books/")),
                MenuAction("Rewind (movies)", go("/movies/")),
                MenuAction("Game Finder", go("/games/")),
                MenuSeparator(),
                MenuAction("Back", lambda: window.run_js("history.back()")),
                MenuAction("Forward", lambda: window.run_js("history.forward()")),
                MenuAction("Reload", lambda: window.run_js("location.reload()")),
            ],
        ),
        Menu(
            "Help",
            [
                MenuAction("Check for Updates...", updates.check_from_menu),
                MenuAction("Bibliobot Download Page", lambda: webbrowser.open(DOWNLOAD_PAGE)),
            ],
        ),
    ]

    try:
        webview.start(
            updates.start,
            gui="edgechromium" if sys.platform == "win32" else None,
            menu=menu,
            private_mode=False,  # keep each app's saved ZIP code and lists between launches
            storage_path=str(HOME / "window-data"),
        )
    except Exception:
        logging.exception("the window could not start")
        if sys.platform == "win32":
            _windows_engine_missing()
        else:
            raise
    finally:
        try:
            LOCK_FILE.unlink()
        except OSError:
            pass
        server.shutdown()


if __name__ == "__main__":
    main()
