"""Opening an external page as its own desktop window, for the catalog apps.

The embedded desktop client blocks ``target="_blank"`` pop-ups, so a catalog
link cannot simply be a link: the app asks the workspace shell to open the page
instead, over the same ``POST /api/layout/broadcast`` endpoint
the ``workspace-layout`` command uses.

Shared rather than repeated: ``game_finder`` and ``disc_finder`` already depend
on this package (they import :mod:`library_search.catalog`), all three catalog
apps open catalog records exactly the same way, and the shell's contract is a
moving target -- a change to it should be one edit, not three that can drift.
"""

import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any

_LOG = logging.getLogger("library_search.workspace_open")

# The workspace layout server. Read once per process; each app is its own process.
WORKSPACE_URL = os.environ.get("MINDS_WORKSPACE_SERVER_URL", "http://127.0.0.1:8000").rstrip("/")
# The shell opens an external page in the browser on the Screen: the Screen app's
# ``browser`` launch path with the page as its ``url`` param, addressed as ``screen``.
# This is exactly what ``workspace-layout open <https-url>`` posts.
_BROWSER_APP = "screen"
_BROWSER_NEW_LAUNCH = "browser"
_BROWSER_URL_PARAM = "url"
# A shell that cannot settle the target may answer 412. Treat that as an
# ordinary unavailable target rather than logging it as a fault.
_NO_CLIENT_STATUS = 412
# The bound ``workspace-layout`` puts on a document op, because this is the same op: the
# shell settles it by relaying a create to the Screen, and waits up to 150s
# on that app (a cold Chromium, or a fleet still restoring saved browsers).
#
# A shorter bound does not save the user a wait -- it makes the app lie. Giving up
# early does not cancel the op, so the page would say "couldn't open, here is the
# link" while the shell went on to dock the tab anyway, and the user would get
# both. With no connected client the desktop shell can instead create an
# unplaced window, available when the user next visits the desktop.
OPEN_TIMEOUT_SECONDS = 160


def open_request_body(url: str) -> dict[str, Any]:
    """The ``/api/layout/broadcast`` body that opens `url` as its own desktop window.

    Pure, so the shell's contract is unit-testable without a live workspace. The
    empty ``requester`` is what an app with no chat of its own sends; the shell
    then resolves the target client from the one that is connected.
    """
    return {
        "op": "open",
        "args": {
            "app": _BROWSER_APP,
            "launch": _BROWSER_NEW_LAUNCH,
            "params": {_BROWSER_URL_PARAM: url},
        },
        "requester": "",
    }


def open_in_workspace(
    url: str, workspace_url: str = WORKSPACE_URL, timeout: float = OPEN_TIMEOUT_SECONDS
) -> bool:
    """Ask the workspace to open `url` as its own desktop window. Returns True if a
    connected client accepted it.

    The server and the bound are arguments so a test can point the call at a
    socket of its own; production uses the module defaults.
    """
    http_request = urllib.request.Request(
        f"{workspace_url}/api/layout/broadcast",
        data=json.dumps(open_request_body(url)).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(http_request, timeout=timeout) as response:
            return response.status == 200
    except urllib.error.HTTPError as error:
        if error.code != _NO_CLIENT_STATUS:
            _LOG.warning("layout open failed: %s", error)
    # A connect that never lands arrives as URLError; a response that never comes
    # arrives as a bare TimeoutError, which is not a URLError, so it has to be
    # named or it escapes this call and the route answers 500 instead of ok=false.
    except (urllib.error.URLError, TimeoutError) as error:
        _LOG.warning("workspace did not answer the open: %s", error)
    return False
