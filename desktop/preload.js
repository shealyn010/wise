const { contextBridge, ipcRenderer } = require('electron');
contextBridge.exposeInMainWorld('wispWindow', Object.freeze({
  drag: (x, y) => ipcRenderer.send('pet-drag', { x, y }),
  menu: action => { if (['menu', 'chat', 'snap'].includes(action)) ipcRenderer.send('pet-menu', action); }
}));
