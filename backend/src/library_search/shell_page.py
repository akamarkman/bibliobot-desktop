"""Connecting a catalog app's page to the workspace shell that frames it.

Every catalog app (library_search, game_finder, disc_finder, sidequest) serves one
HTML page whose "Open in catalog" links point at a library's catalog site. Once
the page is connected to the shell, a click on such an external link is handed to
the shell, which opens it outside the workspace, in the user's own browser. The
page script also reports where the page is and installs the element context menu,
as every workspace app's page does.

Shared rather than repeated: the four apps already depend on this package, and the
shell's contract is a moving target -- a change to it should be one edit, not four.
"""

from pathlib import Path

from flask import Flask, Response, abort, send_file

# Where the shell builds the two browser-side modules every app serves from its
# own origin (a module import is a fetch without cookies, which the forwarder
# refuses across origins). Relative to the workspace root, where the app runs.
SHELL_STATIC_MODULES_DIR = Path("system/apps/system_interface/imbue/system_interface/static/_static")
SHELL_STATIC_MODULE_NAMES = frozenset({"app_contract.js", "context_menu.js"})

# A page visited outside the shell runs it harmlessly: nothing arrives, and its
# links behave as plain links.
SHELL_PAGE_SCRIPT = """<script type="module">
  import { connectToShell } from "/_static/app_contract.js";
  import { installElementContextMenu } from "/_static/context_menu.js";
  let handshake = null;
  const connection = connectToShell({
    onHandshake: (received) => {
      handshake = received;
      connection.location(location.pathname + location.search, document.title);
    },
  });
  installElementContextMenu({ connection, handshake: () => handshake });
</script>"""


def with_shell_page_script(page: str) -> str:
    """The page with the shell page script added just before its closing body tag."""
    return page.replace("</body>", f"{SHELL_PAGE_SCRIPT}\n</body>", 1)


def register_shell_module_routes(app: Flask) -> None:
    """Serve the shell's two browser-side modules at ``/_static/<name>`` from this app's origin."""

    def shell_module(basename: str) -> Response:
        # The two shell-built modules and nothing else: any other name is a 404,
        # so this route can never read outside that directory.
        if basename not in SHELL_STATIC_MODULE_NAMES:
            abort(404)
        module_path = SHELL_STATIC_MODULES_DIR / basename
        if not module_path.is_file():
            abort(404)
        # Flask resolves a relative path against the app's own directory, not the cwd.
        return send_file(module_path.absolute(), mimetype="text/javascript")

    app.add_url_rule("/_static/<basename>", endpoint="shell_module", view_func=shell_module)
