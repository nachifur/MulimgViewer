'use strict';

// Shared DOM access and transport for the viewer backend.

const standaloneWindow=location.pathname==='/window';
document.documentElement.classList.toggle('standalone-window',standaloneWindow);

const el=id=>document.getElementById(id), headers={'X-Viewer':'1','X-Viewer-Tab':crypto.randomUUID()};

let messages={},initial={},prefs={},currentLanguage="en",pageCount=0;
let revision=0,url=null,playing=false,fields=[],inputs=new Map(),defaults={};
let viewportSteps=null, staticMenuShortcuts={}, indexProbeSettings=null, indexCopyError='', saveControlConditions={};
let pageEdited=false,pageEditVersion=0,failedRevision=0,displayedInputRevision=0;
let navigationVersion=0;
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
 if(['open','open-dropped','open-parallel-list','refresh','zoom-display'].includes(action)){
  queuedSliderSeek=null;
  const priorControls=controlCommands, submittedInterval=intervalEditVersion;
  await flushDraft();
  await priorControls;
  const opening=['open','open-dropped','open-parallel-list'].includes(action);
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
 const {response:res,text}=await transferCommand(sourceList?'/open-sources':'/command',{
  method:'POST',headers:{...headers,'Content-Type':type,'X-Viewer-Action':action},body
 });
 if(!res.ok){
  const error=Error(text||res.statusText);
  error.inStatus=res.headers.get('X-Viewer-Status')==='1';
  if(error.inStatus)wakePlaybackStatus();
  throw error;
 }
 if(['open','open-dropped','open-parallel-list'].includes(action) ||
    (['seek','index-jump'].includes(action) && pageEditVersion===pageVersion))pageEdited=false;
 // Invalidate in-flight state reads and decodes only after successful
 // navigation. Editing a page number or a rejected command leaves them valid.
 if(['open','open-dropped','open-parallel-list','seek','index-jump','previous','next'].includes(action)){
  ++navigationVersion;
  finishCanvasPaint();
 }
 wakePlaybackStatus();
 if(res.status===200){
  if(action==='zoom-display'&&data.input_revision!==undefined&&data.input_revision!==displayedInputRevision)return;
  const result=JSON.parse(text);
  if(result.row_col && data.settings?.row_col===el('row_col').value)el('row_col').value=result.row_col;
  if(['open','open-dropped','open-parallel-list','refresh','zoom-display'].includes(action))scheduleCachePolicy(true);
  return result;
 }
}
async function transferCommand(path,options){
 const identifier=crypto.randomUUID();
 options.headers={...options.headers,'X-Viewer-Command':identifier};
 const receive=async(url,settings)=>{
  const response=await fetch(url,settings);
  return {response,text:await response.text()};
 };
 const replyError=({response,text})=>{
  const error=Error(text||response.statusText);
  error.status=response.status;
  error.inStatus=response.headers.get('X-Viewer-Status')==='1';
  return error;
 };
 let failure;
 try{
  const reply=await receive(path,options);
  if(!reply.response.ok&&isTransientReadError(replyError(reply)))throw replyError(reply);
  return reply;
 }catch(error){
  if(!isTransientReadError(error))throw error;
  failure=error;
 }
 // Query the original reply. Never replay the command, including next/save/rotate.
 for(;;){
  const reply=await readWithRetry(async()=>{
   const receipt=await receive('/command-result',{method:'POST',
    headers:{...headers,'Content-Type':'application/json'},body:JSON.stringify({id:identifier})});
   if(!receipt.response.headers.has('X-Viewer-Command-State'))throw replyError(receipt);
   return receipt;
  });
  const state=reply.response.headers.get('X-Viewer-Command-State');
  if(state==='complete')return reply;
  if(state!=='pending')throw failure;
  await new Promise(resolve=>setTimeout(resolve,500));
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
  error.status=response.status;
  error.inStatus=response.headers.get('X-Viewer-Status')==='1';
  if(error.inStatus)wakePlaybackStatus();
  throw error;
 }
 return response.json();
}

function isTransientReadError(error){
 return error instanceof TypeError||error.status===408||error.status===429||error.status>=500;
}

// Use only for reads: replaying a failed write could repeat an export or import.
async function readWithRetry(operation){
 for(;;){
  try{return await operation()}catch(error){
   if(!isTransientReadError(error))throw error;
   showCommandError(error.message);
   await new Promise(resolve=>setTimeout(resolve,500));
  }
 }
}

function isSubmitKey(event){return event.key==='Enter'&&!event.isComposing&&!event.defaultPrevented}
