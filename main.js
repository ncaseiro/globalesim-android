// GlobaleSIM Office for Windows — a small desktop shell around https://globalesim.tel/office.php
// Keeps the phone connected in the system tray so calls ring even when the window is closed,
// starts with Windows, and brings the window forward when a call comes in.
const { app, BrowserWindow, Tray, Menu, shell, session, ipcMain, nativeImage, Notification } = require('electron');
const path = require('path');
const fs = require('fs');

const OFFICE_URL = 'https://globalesim.tel/office.php';
const OK_HOST = /(^|\.)globalesim\.tel$/i;

app.setAppUserModelId('tel.globalesim.office');
app.commandLine.appendSwitch('autoplay-policy', 'no-user-gesture-required');   // ringtone plays while hidden

let win = null, tray = null, quitting = false;
const startHidden = process.argv.includes('--hidden');
const cfgFile = () => path.join(app.getPath('userData'), 'settings.json');
const cfg = () => { try { return JSON.parse(fs.readFileSync(cfgFile(), 'utf8')); } catch { return {}; } };
const saveCfg = (c) => { try { fs.writeFileSync(cfgFile(), JSON.stringify(c)); } catch {} };

if (!app.requestSingleInstanceLock()) { app.quit(); }
app.on('second-instance', () => showWin());

function showWin() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show(); win.focus();
}

const IS_STORE = !!process.windowsStore;
function autoStart(on) {
  if (!IS_STORE) app.setLoginItemSettings({ openAtLogin: on, args: ['--hidden'] });
  const c = cfg(); c.autostart = on; saveCfg(c);
}

function buildTray() {
  tray = new Tray(nativeImage.createFromPath(path.join(__dirname, 'build', 'tray.png')).resize({ width: 16, height: 16 }));
  tray.setToolTip('GlobaleSIM Office — ready for calls');
  const menu = () => Menu.buildFromTemplate([
    { label: 'Open GlobaleSIM Office', click: showWin },
    { label: 'Reload', click: () => win && win.reload() },
    { type: 'separator' },
    ...(IS_STORE ? [] : [{ label: 'Start with Windows', type: 'checkbox', checked: app.getLoginItemSettings().openAtLogin, click: (i) => autoStart(i.checked) }, { type: 'separator' }]),
    { label: 'Quit (stop receiving calls)', click: () => { quitting = true; app.quit(); } },
  ]);
  tray.setContextMenu(menu());
  tray.on('click', showWin);
  tray.on('right-click', () => tray.setContextMenu(menu()));
}

function createWindow() {
  win = new BrowserWindow({
    width: 1200, height: 820, minWidth: 380, minHeight: 560, show: false,
    title: 'GlobaleSIM Office', icon: path.join(__dirname, 'build', 'icon.png'), autoHideMenuBar: true,
    webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, sandbox: false, backgroundThrottling: false },
  });
  win.removeMenu();

  // microphone + notifications only for GlobaleSIM pages
  const ses = win.webContents.session;
  const allowed = (url) => { try { return OK_HOST.test(new URL(url).hostname); } catch { return false; } };
  ses.setPermissionRequestHandler((wc, perm, cb, details) => cb(['media', 'notifications', 'clipboard-sanitized-write', 'audioCapture'].includes(perm) && allowed(details.requestingUrl || wc.getURL())));
  ses.setPermissionCheckHandler((wc, perm, origin) => ['media', 'notifications', 'audioCapture'].includes(perm) && allowed(origin));

  // links to other sites open in the normal browser
  win.webContents.setWindowOpenHandler(({ url }) => { if (!allowed(url)) { shell.openExternal(url); return { action: 'deny' }; } return { action: 'allow' }; });
  win.webContents.on('will-navigate', (e, url) => { if (!allowed(url)) { e.preventDefault(); shell.openExternal(url); } });

  // the page crashed or froze (e.g. after the PC sleeps or the internet drops): reload it so calls keep ringing
  win.webContents.on('render-process-gone', (e, d) => { if (d.reason !== 'clean-exit') setTimeout(() => win && win.loadURL(OFFICE_URL), 2000); });
  let hung = null;
  win.webContents.on('unresponsive', () => { clearTimeout(hung); hung = setTimeout(() => win && win.webContents.forcefullyCrashRenderer(), 20000); });
  win.webContents.on('responsive', () => clearTimeout(hung));

  // no internet / server hiccup: try again
  win.webContents.on('did-fail-load', (e, code) => { if (code !== -3) setTimeout(() => win && win.loadURL(OFFICE_URL), 5000); });

  win.loadURL(OFFICE_URL);
  win.once('ready-to-show', () => { if (!startHidden) win.show(); });

  // closing the window keeps the phone running in the tray
  win.on('close', (e) => {
    if (quitting) return;
    e.preventDefault(); win.hide();
    const c = cfg();
    if (!c.trayTipShown && Notification.isSupported()) {
      new Notification({ title: 'GlobaleSIM Office is still running', body: 'Calls will still ring. Right-click the tray icon by the clock to quit.' }).show();
      c.trayTipShown = true; saveCfg(c);
    }
  });
}

// the page tells us a call is ringing → bring the window to the front
ipcMain.on('gs-incoming', () => { if (!win) return; showWin(); win.flashFrame(true); setTimeout(() => win && win.flashFrame(false), 15000); });

app.whenReady().then(() => {
  if (cfg().autostart === undefined) autoStart(true);   // first run: start with Windows
  createWindow();
  buildTray();
});
app.on('before-quit', () => { quitting = true; });
app.on('window-all-closed', (e) => { /* stay in the tray */ });
