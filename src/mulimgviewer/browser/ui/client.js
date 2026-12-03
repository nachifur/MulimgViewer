'use strict';

// Shared DOM access and transport for the viewer backend.

const standaloneWindow=location.pathname==='/window';
document.documentElement.classList.toggle('standalone-window',standaloneWindow);

const el=id=>document.getElementById(id), headers={'X-Viewer':'1','X-Viewer-Tab':crypto.randomUUID()};

let messages={},initial={},prefs={},currentLanguage="en",pageCount=0;
let revision=0,url=null,playing=false,fields=[],inputs=new Map(),defaults={};
let viewportSteps=null, staticMenuShortcuts={}, indexProbeSettings=null, indexCopyError='', saveControlConditions={};
let pageEdited=false,pageEditVersion=0,failedRevision=0,displayedInputRevision=0;
let controlCommands=Promise.resolve(),pageCommandsPending=0,queuedSliderSeek=null;
function queueControlCommand(operation){
 const result=controlCommands.then(operation);
 controlCommands=result.catch(()=>{});
 return result;
}
function queuePageCommand(operation){
 ++pageCommandsPending;
 return queueControlCommand(operation).finally(()=>{--pageCommandsPending;wakePlaybackStatus()});
}
async function command(action,data={}){
 if(['seek','index-jump','previous','next'].includes(action)){
  queuedSliderSeek=null;
  const pageVersion=++pageEditVersion;
  return queuePageCommand(()=>sendCommand(action,data,pageVersion));
 }
 if(['input-mode','video-mode','power-mode','cache-settings','interval','play','pause','cancel-input',
    'box-selection','canvas-press','canvas-drag','clear','delete-box','nudge-box',
    'move-box','create-box','delete-context-box','clear-context-boxes','recolour-box','inject'].includes(action)){
  const submittedCanvasEdits={...canvasSettingEdits};
  return queueControlCommand(async()=>{
   const result=await sendCommand(action,data);
   if(result)presentCanvasSettingFeedback(result,submittedCanvasEdits);
   return result;
  });
 }
 if(['open','open-parallel-list','refresh','zoom-display'].includes(action)){
  queuedSliderSeek=null;
  const priorControls=controlCommands, submittedInterval=intervalEditVersion;
  await flushDraft();
  await priorControls;
  const opening=action==='open'||action==='open-parallel-list';
  const result=await sendCommand(action,opening?{...data,input_feedback:true}:data);
  if(opening)presentInterval(result,submittedInterval);
  return result;
 }
 return sendCommand(action,data);
}
async function sendCommand(action,data,pageVersion){
 const {manual_text,...metadata}=data;
 const sourceMetadata=action==='open'&&typeof manual_text==='string'
  ? new Blob([JSON.stringify(metadata),'\n']):null;
 const sourceList=sourceMetadata!==null&&sourceMetadata.size<=64*1024;
 const type=sourceList?'text/plain; charset=utf-8':'application/json';
 const body=sourceList?new Blob([sourceMetadata,manual_text],{type}):JSON.stringify({action,...data});
 const res=await fetch(sourceList?'/open-sources':'/command',{
  method:'POST',headers:{...headers,'Content-Type':type,'X-Viewer-Action':action},body
 });
 if(!res.ok){
  const error=Error((await res.text())||res.statusText);
  error.inStatus=res.headers.get('X-Viewer-Status')==='1';
  if(error.inStatus)wakePlaybackStatus();
  throw error;
 }
 if(['open','open-parallel-list'].includes(action) ||
    (['seek','index-jump'].includes(action) && pageEditVersion===pageVersion))pageEdited=false;
 wakePlaybackStatus();
 if(res.status===200){
  const result=await res.json();
  if(result.row_col && data.settings?.row_col===el('row_col').value)el('row_col').value=result.row_col;
  if(['open','open-parallel-list','refresh','zoom-display'].includes(action))scheduleCachePolicy(true);
  return result;
 }
}
let commandErrorTimer,commandErrorDuration;
function showCommandError(message){
 clearTimeout(commandErrorTimer);
 presentStatusPath(el('error'),uiText(message));
 commandErrorTimer=setTimeout(()=>presentStatusPath(el('error'),''),commandErrorDuration??3000);
}
async function run(fn,target='error',clear=true){
 if(clear&&target!=='error')el(target).textContent='';
 try{await fn()}catch(error){
  if(error.name==='AbortError')return;
  if(target!=='error')el(target).textContent=uiText(error.message);
  else if(!error.inStatus)showCommandError(error.message);
 }
}

async function request(path,data){
 const requestHeaders={...headers,'Content-Type':'application/json'};
 if(typeof data.action==='string')requestHeaders['X-Viewer-Action']=data.action;
 const response=await fetch(path,{method:'POST',headers:requestHeaders,body:JSON.stringify(data)});
 if(!response.ok){
  const error=Error(await response.text()||response.statusText);
  error.inStatus=response.headers.get('X-Viewer-Status')==='1';
  if(error.inStatus)wakePlaybackStatus();
  throw error;
 }
 return response.json();
}

function isSubmitKey(event){return event.key==='Enter'&&!event.isComposing&&!event.defaultPrevented}
