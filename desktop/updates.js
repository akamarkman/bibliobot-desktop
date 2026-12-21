// Keeps Bibliobot up to date from its GitHub releases.
// Windows and Linux: downloads a new version quietly, then offers to restart into it.
// Mac: macOS only lets an app replace itself when its maker is registered with Apple,
// which Bibliobot is not, so on a Mac it says a new version is out and opens the
// download page instead.
const { app, dialog, shell, net } = require("electron");

const REPO = "akamarkman/bibliobot-desktop";
const DOWNLOAD_PAGE = "https://akamarkman.github.io/bibliobot-desktop/";
const CHECK_EVERY_MS = 6 * 60 * 60 * 1000;

function newer(a, b) {
  // True when version string a is newer than b ("1.0.10" > "1.0.9").
  const pa = a.replace(/^v/, "").split(".").map(Number);
  const pb = b.replace(/^v/, "").split(".").map(Number);
  for (let i = 0; i < Math.max(pa.length, pb.length); i++) {
    const x = pa[i] || 0, y = pb[i] || 0;
    if (x !== y) return x > y;
  }
  return false;
}

async function latestRelease() {
  const response = await net.fetch(`https://api.github.com/repos/${REPO}/releases/latest`, {
    headers: { Accept: "application/vnd.github+json" },
  });
  if (!response.ok) throw new Error(`GitHub answered ${response.status}`);
  return response.json();
}

let macNotified = null;

async function checkMac(win, manual) {
  try {
    const release = await latestRelease();
    const version = release.tag_name.replace(/^v/, "");
    if (!newer(version, app.getVersion())) {
      if (manual) dialog.showMessageBox(win, { message: "Bibliobot is up to date.", detail: `You have version ${app.getVersion()}.` });
      return;
    }
    if (macNotified === version && !manual) return;
    macNotified = version;
    const { response } = await dialog.showMessageBox(win, {
      type: "info",
      message: `Bibliobot ${version} is available.`,
      detail: `You have version ${app.getVersion()}. Download the new one and drag it into Applications to replace this one.`,
      buttons: ["Download", "Later"],
      defaultId: 0,
      cancelId: 1,
    });
    if (response === 0) shell.openExternal(DOWNLOAD_PAGE);
  } catch (err) {
    if (manual) dialog.showMessageBox(win, { type: "warning", message: "Couldn't check for updates.", detail: String(err.message || err) });
  }
}

function setupAutoUpdater(getWindow) {
  const { autoUpdater } = require("electron-updater");
  autoUpdater.autoDownload = true;
  autoUpdater.autoInstallOnAppQuit = true;
  let manual = false;
  let offered = false;
  autoUpdater.on("update-not-available", () => {
    if (manual) dialog.showMessageBox(getWindow(), { message: "Bibliobot is up to date.", detail: `You have version ${app.getVersion()}.` });
    manual = false;
  });
  autoUpdater.on("error", (err) => {
    if (manual) dialog.showMessageBox(getWindow(), { type: "warning", message: "Couldn't check for updates.", detail: String(err.message || err) });
    manual = false;
  });
  autoUpdater.on("update-downloaded", async (info) => {
    manual = false;
    if (offered) return;
    offered = true;
    const { response } = await dialog.showMessageBox(getWindow(), {
      type: "info",
      message: `Bibliobot ${info.version} is ready.`,
      detail: "Restart now to use it, or it will be installed the next time you quit.",
      buttons: ["Restart now", "Later"],
      defaultId: 0,
      cancelId: 1,
    });
    if (response === 0) autoUpdater.quitAndInstall();
  });
  return (isManual) => {
    manual = isManual;
    autoUpdater.checkForUpdates().catch(() => {});
  };
}

// Returns a function the menu calls for "Check for Updates...".
function startUpdates(getWindow) {
  if (!app.isPackaged) return () => dialog.showMessageBox(getWindow(), { message: "Updates only work in the installed app." });
  // A Linux AppImage can update itself; other Linux packages cannot.
  const selfUpdating = process.platform === "win32" || (process.platform === "linux" && process.env.APPIMAGE);
  const check = selfUpdating
    ? setupAutoUpdater(getWindow)
    : (manual) => checkMac(getWindow(), manual);
  setTimeout(() => check(false), 10 * 1000);
  setInterval(() => check(false), CHECK_EVERY_MS);
  return check;
}

module.exports = { startUpdates, newer };
