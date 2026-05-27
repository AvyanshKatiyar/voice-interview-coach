// Electron main — bridges UI ↔ Python coach.
//
// IPC channels exposed to the renderer:
//   list-sessions   → scans sessions/, returns array of {id, mode, started_at,
//                     ended_at, has_feedback, has_transcript, has_live_feedback}
//   read-session    → returns {meta, transcript, feedback, liveFeedback} for one id
//   start-session   → spawns python coach.py --electron --mode <mode>; events flow
//                     to the renderer via 'coach-event'
//   end-session     → sends {"cmd":"quit"} to the python proc and waits for exit
//   coach-cmd       → forwards arbitrary command JSON to the python proc stdin

const { app, BrowserWindow, ipcMain } = require('electron');
const path = require('path');
const fs = require('fs');
const { spawn } = require('child_process');
const readline = require('readline');

let mainWindow;
let pyProc = null;

const COACH_DIR = path.resolve(__dirname, '..');
const VENV_PYTHON = path.join(COACH_DIR, '.venv', 'bin', 'python');
const COACH_PY = path.join(COACH_DIR, 'coach.py');
const SESSIONS_DIR = path.join(COACH_DIR, 'sessions');

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 980,
    height: 720,
    minWidth: 720,
    minHeight: 520,
    title: 'Interview Coach',
    backgroundColor: '#0e1116',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
    },
  });
  mainWindow.loadFile(path.join(__dirname, 'renderer', 'index.html'));
  // mainWindow.webContents.openDevTools();
}

// --- Sessions index --------------------------------------------------------

function readJsonSafe(filePath) {
  try {
    return JSON.parse(fs.readFileSync(filePath, 'utf-8'));
  } catch {
    return null;
  }
}

function readTextSafe(filePath) {
  try {
    return fs.readFileSync(filePath, 'utf-8');
  } catch {
    return null;
  }
}

function listSessions() {
  if (!fs.existsSync(SESSIONS_DIR)) return [];
  const dirs = fs.readdirSync(SESSIONS_DIR, { withFileTypes: true })
    .filter(d => d.isDirectory())
    .map(d => d.name);
  const out = [];
  for (const id of dirs) {
    const dir = path.join(SESSIONS_DIR, id);
    const metaPath = path.join(dir, 'meta.json');
    const meta = readJsonSafe(metaPath) || {};
    const hasTranscript = fs.existsSync(path.join(dir, 'transcript.md'));
    const hasFeedback = fs.existsSync(path.join(dir, 'feedback.md'));
    const hasLive = fs.existsSync(path.join(dir, 'live-feedback.md'));
    // Skip sessions that have no transcript and no meta — they're empty shells
    if (!hasTranscript && !meta.mode) continue;
    out.push({
      id,
      mode: meta.mode || null,           // null = pre-v2 session, no mode tag
      started_at: meta.started_at || null,
      ended_at: meta.ended_at || null,
      has_feedback: hasFeedback || meta.has_feedback === true,
      has_transcript: hasTranscript,
      has_live_feedback: hasLive,
    });
  }
  // Newest first by id (which is YYYYMMDD-HHMMSS — string-sortable)
  out.sort((a, b) => (a.id < b.id ? 1 : -1));
  return out;
}

function readSession(id) {
  const dir = path.join(SESSIONS_DIR, id);
  if (!fs.existsSync(dir)) return null;
  return {
    id,
    meta: readJsonSafe(path.join(dir, 'meta.json')),
    transcript: readTextSafe(path.join(dir, 'transcript.md')),
    feedback: readTextSafe(path.join(dir, 'feedback.md')),
    liveFeedback: readTextSafe(path.join(dir, 'live-feedback.md')),
  };
}

// --- Python session lifecycle ----------------------------------------------

function spawnPython(mode) {
  if (pyProc) {
    try { pyProc.kill('SIGTERM'); } catch {}
    pyProc = null;
  }
  const args = [COACH_PY, '--electron', '--mode', mode];
  pyProc = spawn(VENV_PYTHON, args, {
    cwd: COACH_DIR,
    env: { ...process.env, PATH: `${process.env.HOME}/Library/Python/3.9/bin:${process.env.PATH}` },
    stdio: ['pipe', 'pipe', 'pipe'],
  });

  const rl = readline.createInterface({ input: pyProc.stdout });
  rl.on('line', (line) => {
    line = line.trim();
    if (!line) return;
    try {
      const evt = JSON.parse(line);
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('coach-event', evt);
      }
    } catch {
      if (mainWindow && !mainWindow.isDestroyed()) {
        mainWindow.webContents.send('coach-event', { event: 'log', text: line });
      }
    }
  });

  const errRl = readline.createInterface({ input: pyProc.stderr });
  errRl.on('line', (line) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('coach-event', { event: 'log', text: line });
    }
  });

  pyProc.on('exit', (code) => {
    if (mainWindow && !mainWindow.isDestroyed()) {
      mainWindow.webContents.send('coach-event', { event: 'state', state: 'exited', code });
    }
    pyProc = null;
  });
}

function sendCommand(cmd) {
  if (pyProc && pyProc.stdin && !pyProc.stdin.destroyed) {
    pyProc.stdin.write(JSON.stringify(cmd) + '\n');
    return true;
  }
  return false;
}

async function endSession() {
  if (!pyProc) return { ok: true, ended: false };
  sendCommand({ cmd: 'quit' });
  // Wait for the python process to exit cleanly (debrief takes ~30s)
  return new Promise((resolve) => {
    const timeout = setTimeout(() => {
      try { pyProc && pyProc.kill('SIGTERM'); } catch {}
      resolve({ ok: true, ended: true, forced: true });
    }, 90000);
    if (pyProc) {
      pyProc.once('exit', () => {
        clearTimeout(timeout);
        resolve({ ok: true, ended: true });
      });
    } else {
      clearTimeout(timeout);
      resolve({ ok: true, ended: true });
    }
  });
}

// --- App lifecycle + IPC ---------------------------------------------------

app.whenReady().then(() => {
  createWindow();

  ipcMain.handle('list-sessions', () => listSessions());
  ipcMain.handle('read-session', (_evt, id) => readSession(id));
  ipcMain.handle('start-session', (_evt, mode) => {
    spawnPython(mode);
    return { ok: true };
  });
  ipcMain.handle('end-session', async () => {
    return await endSession();
  });
  ipcMain.handle('coach-cmd', (_evt, cmd) => {
    return { ok: sendCommand(cmd) };
  });
});

app.on('window-all-closed', () => {
  if (pyProc) {
    try { pyProc.stdin.end(); } catch {}
    try { pyProc.kill('SIGTERM'); } catch {}
  }
  if (process.platform !== 'darwin') app.quit();
});

app.on('quit', () => {
  if (pyProc) {
    try { pyProc.kill('SIGTERM'); } catch {}
  }
});
