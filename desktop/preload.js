const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('wispWindow', Object.freeze({
  menu: action => { if (['menu', 'chat', 'snap', 'bubble', 'unbubble', 'drag-start', 'drag-move'].includes(action)) ipcRenderer.send('pet-menu', action); }
}));
