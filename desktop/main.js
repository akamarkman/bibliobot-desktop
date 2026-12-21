// Bibliobot desktop window. Starts the bundled Bibliobot server (Shelf, Rewind and
// Game Finder) on this computer only, then shows it in a window. Closing the window
// quits both. Searches and settings stay in ~/.bibliobot, shared with the older
// double-click edition.
const { app, BrowserWindow, shell, Menu } = require("electron");
const { spawn } = require("child_process");
const fs = require("fs");
const path = require("path");
const { startUpdates } = require("./updates");

let server = null;
let win = null;
let quitting = false;
let checkForUpdates = () => {};

function serverPath() {
  const exe = process.platform === "win32" ? "bibliobot-server.exe" : "bibliobot-server";
  const base = app.isPackaged
    ? path.join(process.resourcesPath, "server")
    : path.join(__dirname, "..", "backend", "dist", "bibliobot-server");
  return path.join(base, exe);
}

function showError(message) {
  if (!win) return;
  const html = `<body style="font-family:system-ui;padding:40px;background:#eceee7;color:#181d15">
    <h2>Bibliobot could not start</h2><p>${message}</p>
    <p>The details are in <code>${logFile().replace(/</g, "&lt;")}</code>.</p></body>`;
  win.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(html));
}

function logFile() {
  return path.join(app.getPath("userData"), "server.log");
}

function startServer() {
  fs.mkdirSync(app.getPath("userData"), { recursive: true });
  const log = fs.createWriteStream(logFile(), { flags: "w" });
  server = spawn(serverPath(), [], {
    env: { ...process.env, BIBLIOBOT_DESKTOP: "1" },
    stdio: ["pipe", "pipe", "pipe"],
    windowsHide: true,
  });
  let buffered = "";
  let found = false;
  server.stdout.on("data", (chunk) => {
    log.write(chunk);
    if (found) return;
    buffered += chunk.toString();
    const match = buffered.match(/BIBLIOBOT_URL=(\S+)/);
    if (match) {
      found = true;
      win.loadURL(match[1]);
    }
  });
  server.stderr.on("data", (chunk) => log.write(chunk));
  server.on("error", (err) => showError(`The search engine inside Bibliobot would not run (${err.message}).`));
  server.on("exit", (code) => {
    server = null;
    if (!quitting) showError(`The search engine inside Bibliobot stopped unexpectedly (code ${code}).`);
  });
}

function stopServer() {
  if (!server) return;
  try { server.stdin.end(); } catch (e) { /* already gone */ }
  try { server.kill(); } catch (e) { /* already gone */ }
}

function isLocal(url) {
  return /^http:\/\/127\.0\.0\.1:\d+\//.test(url) || url.startsWith("data:") || url.startsWith("file:");
}

function createWindow() {
  win = new BrowserWindow({
    width: 1240,
    height: 860,
    minWidth: 720,
    minHeight: 520,
    title: "Bibliobot",
    backgroundColor: "#eceee7",
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
  });
  win.loadFile(path.join(__dirname, "loading.html"));
  // Library catalog pages and other outside links open in the user's own browser.
  win.webContents.setWindowOpenHandler(({ url }) => {
    if (!isLocal(url)) shell.openExternal(url);
    return { action: "deny" };
  });
  win.webContents.on("will-navigate", (event, url) => {
    if (!isLocal(url)) {
      event.preventDefault();
      shell.openExternal(url);
    }
  });
  win.on("closed", () => { win = null; });
}

function buildMenu() {
  const template = [
    ...(process.platform === "darwin"
      ? [{
          label: app.name,
          submenu: [
            { role: "about" },
            { label: "Check for Updates...", click: () => checkForUpdates(true) },
            { type: "separator" },
            { role: "services" },
            { type: "separator" },
            { role: "hide" },
            { role: "hideOthers" },
            { role: "unhide" },
            { type: "separator" },
            { role: "quit" },
          ],
        }]
      : []),
    { role: "fileMenu" },
    { role: "editMenu" },
    {
      label: "Go",
      submenu: [
        { label: "Home", accelerator: "CmdOrCtrl+Shift+H", click: () => win && goTo("/") },
        { label: "Shelf (books)", accelerator: "CmdOrCtrl+1", click: () => win && goTo("/books/") },
        { label: "Rewind (movies)", accelerator: "CmdOrCtrl+2", click: () => win && goTo("/movies/") },
        { label: "Game Finder", accelerator: "CmdOrCtrl+3", click: () => win && goTo("/games/") },
        { type: "separator" },
        { label: "Back", accelerator: "CmdOrCtrl+[", click: () => win && win.webContents.navigationHistory.goBack() },
        { label: "Forward", accelerator: "CmdOrCtrl+]", click: () => win && win.webContents.navigationHistory.goForward() },
        { role: "reload" },
      ],
    },
    { role: "viewMenu" },
    { role: "windowMenu" },
    ...(process.platform === "darwin"
      ? []
      : [{ label: "Help", submenu: [{ label: "Check for Updates...", click: () => checkForUpdates(true) }] }]),
  ];
  Menu.setApplicationMenu(Menu.buildFromTemplate(template));
}

function goTo(route) {
  const current = win.webContents.getURL();
  const match = current.match(/^(http:\/\/127\.0\.0\.1:\d+)/);
  if (match) win.loadURL(match[1] + route);
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  app.on("second-instance", () => {
    if (win) {
      if (win.isMinimized()) win.restore();
      win.focus();
    }
  });
  app.whenReady().then(() => {
    buildMenu();
    createWindow();
    startServer();
    checkForUpdates = startUpdates(() => win);
  });
  app.on("window-all-closed", () => app.quit());
  app.on("before-quit", () => { quitting = true; stopServer(); });
}
