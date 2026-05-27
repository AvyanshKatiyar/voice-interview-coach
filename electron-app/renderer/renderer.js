// ─────────── Renderer state ───────────
const screens = {
  home:    document.getElementById('home'),
  session: document.getElementById('session'),
  viewer:  document.getElementById('viewer'),
};
let currentScreen = 'home';

const dot         = document.getElementById('status-dot');
const stateLabel  = document.getElementById('state-label');
const timing      = document.getElementById('timing');
const sessionTag  = document.getElementById('session-mode-tag');
const transcriptEl= document.getElementById('transcript');
const recordBtn   = document.getElementById('record-btn');
const feedbackBtn = document.getElementById('feedback-btn');
const quitBtn     = document.getElementById('quit-btn');
const meter       = document.getElementById('meter');
const logEl       = document.getElementById('log');

const sessionsList    = document.getElementById('sessions-list');
const modeCards       = document.querySelectorAll('.mode-card');

const backBtn         = document.getElementById('back-btn');
const viewerTitle     = document.getElementById('viewer-title');
const viewerMeta      = document.getElementById('viewer-meta');
const tabButtons      = document.querySelectorAll('.tab');
const tabPanes = {
  feedback:   document.getElementById('tab-feedback'),
  transcript: document.getElementById('tab-transcript'),
  live:       document.getElementById('tab-live'),
};

let state = 'init';
let recordTimer = null;
let recordStart = 0;
let currentInterviewerTurn = null;
let lastTtft = null, lastTotal = null;
let activeMode = null;

// ─────────── Screen routing ───────────
function showScreen(name) {
  Object.values(screens).forEach(s => s.classList.remove('visible'));
  screens[name].classList.add('visible');
  currentScreen = name;
}

// ─────────── HOME / PICKER ───────────
async function refreshSessionsList() {
  const sessions = await window.coach.listSessions();
  sessionsList.innerHTML = '';
  if (!sessions.length) {
    const li = document.createElement('li');
    li.className = 'sessions-empty';
    li.textContent = 'No past rehearsals yet — pick a mode above to start.';
    sessionsList.appendChild(li);
    return;
  }
  for (const s of sessions) {
    const li = document.createElement('li');
    li.dataset.id = s.id;

    const when = document.createElement('span');
    when.className = 'session-when';
    when.textContent = formatSessionTime(s.id);

    const mode = document.createElement('span');
    const modeName = (s.mode || 'unknown').toLowerCase();
    mode.className = `session-mode ${modeName}`;
    mode.textContent = modeName === 'unknown' ? 'legacy' : modeName;

    const status = document.createElement('span');
    status.className = 'session-status';
    if (s.has_feedback) {
      status.textContent = '✓ debriefed';
      status.classList.add('has-feedback');
    } else if (s.has_transcript) {
      status.textContent = '· no debrief';
      status.classList.add('incomplete');
    } else {
      status.textContent = '· empty';
    }

    const arrow = document.createElement('span');
    arrow.className = 'session-arrow';
    arrow.textContent = '→';

    li.append(when, mode, status, arrow);
    li.addEventListener('click', () => openViewer(s.id));
    sessionsList.appendChild(li);
  }
}

function formatSessionTime(id) {
  // id is YYYYMMDD-HHMMSS — format as YYYY-MM-DD HH:MM
  const m = id.match(/^(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})$/);
  if (!m) return id;
  return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
}

modeCards.forEach(card => {
  card.addEventListener('click', () => startNewSession(card.dataset.mode));
});

async function startNewSession(mode) {
  activeMode = mode;
  // Reset session UI
  transcriptEl.innerHTML = '';
  currentInterviewerTurn = null;
  lastTtft = null; lastTotal = null;
  sessionTag.textContent = `· ${modeLabel(mode)}`;
  setState('init');
  showScreen('session');
  await window.coach.startSession(mode);
}

function modeLabel(mode) {
  return ({cv:'CV-focused', full:'Full interview', deck:'Deck-focused', culture:'Culture-fit'})[mode] || mode;
}

// ─────────── VIEWER ───────────
async function openViewer(id) {
  const data = await window.coach.readSession(id);
  if (!data) return;
  const meta = data.meta || {};
  viewerTitle.textContent = `Session ${formatSessionTime(id)}`;
  const modeName = meta.mode ? modeLabel(meta.mode) : 'Legacy session';
  const status = data.feedback ? '✓ debriefed' : (data.transcript ? '· no debrief' : '· empty');
  viewerMeta.textContent = `· ${modeName} · ${status}`;
  tabPanes.feedback.textContent   = data.feedback   || '';
  tabPanes.transcript.textContent = data.transcript || '';
  tabPanes.live.textContent       = data.liveFeedback || '';
  // Default to feedback tab if present, else transcript
  switchTab(data.feedback ? 'feedback' : (data.transcript ? 'transcript' : 'feedback'));
  showScreen('viewer');
}

function switchTab(name) {
  tabButtons.forEach(b => b.classList.toggle('active', b.dataset.tab === name));
  Object.entries(tabPanes).forEach(([k, el]) => el.classList.toggle('active', k === name));
}
tabButtons.forEach(b => b.addEventListener('click', () => switchTab(b.dataset.tab)));
backBtn.addEventListener('click', () => {
  showScreen('home');
  refreshSessionsList();
});

// ─────────── ACTIVE SESSION (state machine) ───────────
function setState(s) {
  state = s;
  dot.className = 'dot';
  if (s !== 'init') dot.classList.add(s);
  meter.classList.remove('recording');
  recordBtn.classList.remove('recording', 'disabled');
  switch (s) {
    case 'init':
      stateLabel.textContent = 'Booting…';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Warming up Interviewer (~10s on first run)';
      recordBtn.classList.add('disabled');
      break;
    case 'idle':
      stateLabel.textContent = 'Ready';
      recordBtn.disabled = false;
      recordBtn.textContent = 'Press SPACE to start speaking';
      stopRecordTimer();
      break;
    case 'recording':
      stateLabel.textContent = 'Recording';
      recordBtn.disabled = false;
      recordBtn.textContent = 'Press SPACE again to stop';
      recordBtn.classList.add('recording');
      meter.classList.add('recording');
      startRecordTimer();
      break;
    case 'transcribing':
      stateLabel.textContent = 'Transcribing…';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Transcribing your answer';
      recordBtn.classList.add('disabled');
      stopRecordTimer();
      break;
    case 'thinking':
      stateLabel.textContent = 'Interviewer is thinking…';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Interviewer is thinking';
      recordBtn.classList.add('disabled');
      break;
    case 'speaking':
      stateLabel.textContent = 'Interviewer speaking';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Listening to Interviewer';
      recordBtn.classList.add('disabled');
      break;
    case 'debriefing':
      stateLabel.textContent = 'Coach drafting debrief…';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Coach is reading the transcript';
      recordBtn.classList.add('disabled');
      break;
    case 'done':
      stateLabel.textContent = 'Session ended';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Session ended — back to home';
      recordBtn.classList.add('disabled');
      stopRecordTimer();
      // After a short delay, return to home (so debrief is visible briefly)
      setTimeout(async () => {
        showScreen('home');
        await refreshSessionsList();
      }, 4000);
      break;
    case 'exited':
      stateLabel.textContent = 'Process exited';
      recordBtn.disabled = true;
      recordBtn.textContent = 'Process exited';
      recordBtn.classList.add('disabled');
      stopRecordTimer();
      break;
  }
}

function startRecordTimer() {
  recordStart = Date.now();
  recordTimer = setInterval(() => {
    const elapsed = (Date.now() - recordStart) / 1000;
    const m = Math.floor(elapsed / 60).toString().padStart(2, '0');
    const s = Math.floor(elapsed % 60).toString().padStart(2, '0');
    const t = Math.floor((elapsed * 10) % 10);
    timing.textContent = `⏱ ${m}:${s}.${t}`;
  }, 100);
}
function stopRecordTimer() {
  if (recordTimer) { clearInterval(recordTimer); recordTimer = null; }
  if (lastTtft !== null && lastTotal !== null) {
    timing.textContent = `ttft ${lastTtft}ms · total ${lastTotal}ms`;
  } else {
    timing.textContent = '';
  }
}

function appendTurn(role, text) {
  const div = document.createElement('div');
  div.className = `turn ${role}`;
  div.textContent = text;
  transcriptEl.appendChild(div);
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
  return div;
}
function appendSentenceToCurrentInterviewer(text) {
  if (!currentInterviewerTurn) currentInterviewerTurn = appendTurn('interviewer', '');
  currentInterviewerTurn.textContent = currentInterviewerTurn.textContent
    ? currentInterviewerTurn.textContent + ' ' + text
    : text;
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
}
function setLog(text) { logEl.textContent = text; }

// ─────────── Coach event ingest ───────────
window.coach.on((evt) => {
  if (!evt) return;
  if (evt.event === 'state') {
    setState(evt.state);
    if (evt.state === 'idle') currentInterviewerTurn = null;
    return;
  }
  if (evt.event === 'transcript') { appendTurn('user', evt.text); return; }
  if (evt.event === 'sentence')   { appendSentenceToCurrentInterviewer(evt.text); return; }
  if (evt.event === 'timing')     {
    lastTtft = evt.ttft_ms; lastTotal = evt.total_ms;
    timing.textContent = `ttft ${lastTtft}ms · total ${lastTotal}ms`;
    return;
  }
  if (evt.event === 'feedback')   { appendTurn('coach', evt.text); return; }
  if (evt.event === 'system')     { appendTurn('system', evt.text); return; }
  if (evt.event === 'log')        { setLog(evt.text); return; }
  if (evt.event === 'error')      { setLog('error: ' + (evt.message || JSON.stringify(evt))); return; }
});

// ─────────── Controls ───────────
function toggleRecording() {
  if (state === 'idle')          window.coach.cmd({ cmd: 'start_recording' });
  else if (state === 'recording') window.coach.cmd({ cmd: 'stop_recording' });
}
recordBtn.addEventListener('click', toggleRecording);
feedbackBtn.addEventListener('click', () => window.coach.cmd({ cmd: 'feedback' }));
quitBtn.addEventListener('click', async () => {
  await window.coach.endSession();
});

// Spacebar / F / Q only active on session screen
document.addEventListener('keydown', (e) => {
  if (currentScreen !== 'session') return;
  if (e.target && (e.target.tagName === 'INPUT' || e.target.tagName === 'TEXTAREA')) return;
  if (e.code === 'Space') {
    e.preventDefault();
    toggleRecording();
  } else if (e.key.toLowerCase() === 'f') {
    e.preventDefault();
    window.coach.cmd({ cmd: 'feedback' });
  } else if (e.key.toLowerCase() === 'q') {
    e.preventDefault();
    window.coach.endSession();
  }
});

// ─────────── Boot ───────────
showScreen('home');
refreshSessionsList();
