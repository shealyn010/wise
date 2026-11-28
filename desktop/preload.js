const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('wispWindow', Object.freeze({
  notify: text => { if (typeof text === 'string') ipcRenderer.send('pet-notify', text.slice(0, 200)); },
  menu: action => { if (['menu', 'chat', 'snap', 'bubble', 'unbubble', 'drag-start', 'drag-move'].includes(action)) ipcRenderer.send('pet-menu', action); }
}));
