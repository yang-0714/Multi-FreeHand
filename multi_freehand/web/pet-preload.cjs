const {contextBridge,ipcRenderer}=require('electron');
contextBridge.exposeInMainWorld('petWindow',{
  resize:(height,anchor)=>ipcRenderer.send('pet-height',height,anchor),
  hitArea:(top,bottom)=>ipcRenderer.send('pet-hit-area',top,bottom),
  layout:fn=>ipcRenderer.on('pet-layout',(_e,below,shift)=>fn(below,shift)),
  walk:(dx,dy)=>ipcRenderer.send('pet-walk',dx,dy),
  drag:(phase,x,y)=>ipcRenderer.send('pet-drag',phase,x,y)
});
