// Bridges Electron main ↔ renderer.
const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('coach', {
  listSessions: () => ipcRenderer.invoke('list-sessions'),
  readSession:  (id)   => ipcRenderer.invoke('read-session', id),
  startSession: (mode) => ipcRenderer.invoke('start-session', mode),
  endSession:   ()     => ipcRenderer.invoke('end-session'),
  cmd:          (cmd)  => ipcRenderer.invoke('coach-cmd', cmd),
  on: (handler) => {
    ipcRenderer.on('coach-event', (_evt, data) => handler(data));
  },
});
