const {app, BrowserWindow, ipcMain, shell, screen} = require('electron');
const path = require('node:path');
const page = new URL(process.argv.at(-1));
if (page.protocol !== 'http:' || !['localhost','127.0.0.1','[::1]'].includes(page.hostname) || page.pathname !== '/pet') throw Error('Expected a local pet URL');
app.setPath('userData',path.join(app.getPath('appData'),'Multi-FreeHand','desktop-pet'));
let win;
function reveal(){
  if (!win || win.isDestroyed()) return;
  const area=screen.getDisplayNearestPoint(screen.getCursorScreenPoint()).workArea;
  const {width,height}=win.getBounds();
  if(win.isMinimized())win.restore();
  if(screen.getDisplayMatching(win.getBounds()).id!==screen.getDisplayNearestPoint(screen.getCursorScreenPoint()).id)
    win.setPosition(Math.max(area.x,area.x+area.width-width-24),Math.max(area.y,area.y+area.height-height-24));
  if(process.platform==='darwin')win.setVisibleOnAllWorkspaces(true,{visibleOnFullScreen:true});
  // 普通悬浮层足以盖住应用窗口；屏保层会挡住 macOS 输入法候选栏。
  win.setAlwaysOnTop(true,'floating');
  win.show();
  win.focus();
}
if (!app.requestSingleInstanceLock({url:page.href})) {
  app.quit();
} else {
let requested=page.href;
app.on('second-instance',(_event,_argv,_cwd,data)=>{
  const next=new URL(data?.url || requested);
  if(next.protocol!=='http:' || !['localhost','127.0.0.1','[::1]'].includes(next.hostname) || next.pathname!=='/pet')return;
  requested=next.href;
  if(win && !win.isDestroyed()){
    if(win.webContents.getURL()!==requested)win.loadURL(requested);
    reveal();
  }
});
app.whenReady().then(()=>{
  const area=screen.getDisplayNearestPoint(screen.getCursorScreenPoint()).workArea;
  win=new BrowserWindow({width:360,height:240,x:area.x+area.width-384,y:area.y+area.height-270,
    show:false,frame:false,transparent:true,alwaysOnTop:true,resizable:false,hasShadow:false,
    webPreferences:{preload:path.join(__dirname,'pet-preload.cjs'),sandbox:true,contextIsolation:true,nodeIntegration:false}});
  win.webContents.on('will-navigate',(e)=>e.preventDefault());
  win.webContents.setWindowOpenHandler(({url})=>{
    const dest=new URL(url);
    if ((dest.origin===new URL(requested).origin && dest.pathname==='/') || dest.href==='https://github.com/PC2005-cloud/dsh-pet') shell.openExternal(dest.href);
    return {action:'deny'};
  });
  let dragOrigin;
  let stageTop=0,stageBottom=Infinity,ignoring=false;
  function updateHitArea(){
    const y=screen.getCursorScreenPoint().y-win.getBounds().y;
    const ignore=!dragOrigin && (y<stageTop || y>stageBottom);
    if(ignore!==ignoring){
      ignoring=ignore;
      win.setIgnoreMouseEvents(ignore,ignore?{forward:true}:{});
    }
  }
  ipcMain.on('pet-hit-area',(event,top,bottom)=>{
    if(event.sender!==win.webContents || !Number.isFinite(top) || !Number.isFinite(bottom))return;
    stageTop=top;stageBottom=bottom;updateHitArea();
  });
  win.on('move',updateHitArea);
  ipcMain.on('pet-drag',(event,phase,x,y)=>{
    if(event.sender!==win.webContents)return;
    if(phase==='start'){const [x,y]=win.getPosition();dragOrigin=[x,y+anchor]}
    else if(phase==='end'){dragOrigin=null;updateHitArea()}
    else if(phase==='move' && dragOrigin && Number.isFinite(x) && Number.isFinite(y))
      place(dragOrigin[0]+Math.round(x),dragOrigin[1]+Math.round(y),win.getBounds().height,
            screen.getDisplayNearestPoint(screen.getCursorScreenPoint()).workArea);
  });
  ipcMain.on('pet-walk',(event,dx,dy)=>{
    if(event.sender!==win.webContents || dragOrigin || !Number.isFinite(dx) || !Number.isFinite(dy))return;
    const b=win.getBounds(),a=screen.getDisplayMatching(b).workArea;
    const x=Math.max(a.x,Math.min(b.x+Math.round(dx),a.x+a.width-b.width));
    if(dy)place(x,b.y+anchor+Math.round(dy),b.height,a);
    else if(x!==b.x)win.setPosition(x,b.y,false);
  });
  let anchor=8,stageHeight=150,layoutKey='';
  function place(x,stageY,height,area){
    const bounds=win.getBounds(), bottom=area.y+area.height;
    stageY=Math.max(area.y+8,Math.min(stageY,bottom-stageHeight-8));
    const above=height-stageHeight-8;
    const below=stageY-area.y<above && bottom-stageY-stageHeight>stageY-area.y;
    const natural=below?8:above;
    const y=Math.max(area.y,Math.min(stageY-natural,bottom-height));
    anchor=stageY-y;
    const shift=anchor-natural,key=`${below}:${shift}`;
    if(layoutKey!==key){layoutKey=key;win.webContents.send('pet-layout',below,shift)}
    if(bounds.x!==x || bounds.y!==y || bounds.height!==height)win.setBounds({...bounds,x,y,height},false);
  }
  ipcMain.on('pet-height',(event,value,nextAnchor)=>{
    if(event.sender!==win.webContents || !Number.isFinite(value))return;
    const bounds=win.getBounds(), area=screen.getDisplayMatching(bounds).workArea;
    const height=Math.min(area.height,Math.max(180,Math.min(760,Math.round(value))));
    if(Number.isFinite(nextAnchor))stageHeight=nextAnchor;
    place(bounds.x,bounds.y+anchor,height,area);
  });
  win.once('ready-to-show',reveal);
  win.loadURL(requested);
});
app.on('window-all-closed',()=>app.quit());
}
