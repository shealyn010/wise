const { contextBridge, ipcRenderer } = require('electron');
// The to-do board can only ask for these window actions; main.js also checks the sender is the board window.
contextBridge.exposeInMainWorld('wispTodo', Object.freeze({
  send: action => { if (['pin', 'unpin', 'hide', 'open'].includes(action)) ipcRenderer.send('todo-window', action); },
  onPinned: callback => ipcRenderer.on('todo-pinned', (_e, on) => callback(!!on)),
}));
