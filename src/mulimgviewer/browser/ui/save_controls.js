'use strict';

function bindSaveControls() {
 el('out_path_button').onclick=()=>showPicker('output',values().output_directory.trim());
 el('output_directory').onchange=()=>run(()=>setOutputDirectory(el('output_directory').value));
 el('output_directory').onkeydown=event=>{
  if(isSubmitKey(event)){event.preventDefault();run(()=>setOutputDirectory(event.target.value))}
 };
}

let pendingExport=null, submittingSave=false;
let exportSequence=-1, exportCanPress=true, outputDirectoryWrites=Promise.resolve();
let saveShortcutHelp=null, exportResumable=false;
function updateSaveTooltip(){
 if(saveShortcutHelp)el('save').title=exportResumable?saveShortcutHelp.resumeSave:saveShortcutHelp.save;
}
function syncExportButtons(){
 for(const id of ['save','menu_save','contextSave','quickPick']){
  const button=el(id);
  if(button)button.disabled=submittingSave||!exportCanPress;
 }
}
function showExport(text){
 presentStatusPath(el('saveProgress'),text);
}
function displayExportStatus(state){
 if(state.sequence<exportSequence)return;
 exportSequence=state.sequence;
 exportCanPress=state.can_press;
 exportResumable=state.resumable;
 syncExportButtons();
 updateSaveTooltip();
 showExport(state.text);
}
let exportWatch=null;
function watchExport(){
 if(exportWatch)return;
 exportWatch=new AbortController();
 listenForExportChanges(exportWatch.signal);
}
function stopExportWatch(){
 exportWatch?.abort();
 exportWatch=null;
}
async function listenForExportChanges(signal){
 let after=null;
 while(!signal.aborted){
  try{
   const requestHeaders=after===null?headers:{...headers,'X-Export-After':String(after)};
   const response=await fetch('/export-state',{headers:requestHeaders,signal,cache:'no-store'});
   if(response.status===204)return;
   if(!response.ok)throw Error(response.statusText);
   const state=await response.json();
   if(signal.aborted)return;
   displayExportStatus(state);
   after=exportSequence;
  }catch(error){
   if(signal.aborted)return;
   await new Promise(resolve=>setTimeout(resolve,500));
  }
 }
}
window.addEventListener('pagehide',stopExportWatch);
window.addEventListener('pageshow',event=>{if(event.persisted)watchExport()});
async function startExport(selectionOnly){
 if(submittingSave)return;
 const settings=values(), directory=settings.output_directory;
 const submission={settings,directory,output:settings.choice_output,selection_only:selectionOnly};
 if(selectionOnly)submission.selection=contextSelection;
 else submission.presented_revision=revision;
 submittingSave=true;syncExportButtons();
 try{
  await outputDirectoryWrites;
  const {decision,ticket}=await command('export-button',submission);
  if(decision==='choose-directory'){
   if(showPicker('export',directory))pendingExport=ticket;
   else await command('cancel-export-directory',{ticket});
  }
  await readExportStatus();
 }catch(error){
  if(error.name!=='AbortError')showExport(uiText(error.message));
 }finally{submittingSave=false;syncExportButtons();wakePlaybackStatus()}
}
el('save').onclick=()=>startExport(false);
async function setOutputDirectory(value){
 const field=el('output_directory'),directory=value.trim();
 field.value=directory;
 const pending=outputDirectoryWrites.then(()=>command('output-directory',{directory}));
 outputDirectoryWrites=pending.catch(()=>{});
 await pending;
 scheduleDraft();
 await readExportStatus();
}
async function readExportStatus(){
 try{
  const response=await fetch('/export-state',{headers,cache:'no-store'});
  if(!response.ok)return;
  const state=await response.json();
  displayExportStatus(state);
  return state;
 }catch(error){
  // The export watcher retries status reads independently of the completed command.
  if(!isTransientReadError(error))throw error;
 }
}
