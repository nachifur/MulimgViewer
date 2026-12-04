'use strict';

let draftTimer, draftDelay, draftWrites=Promise.resolve(), draftDirty=false;
let draftRevision=0, pendingDraft=null, failedDraft=null;
const keepaliveBodyLimit=64*1024;
function scheduleDraft(){
 draftDirty=true;
 updateDraftCloseGuard();
 clearTimeout(draftTimer);
 draftTimer=setTimeout(flushDraft,draftDelay);
}
function draftSnapshot(revision){
 return {action:'draft',output:values(),revision,...settingsLayout()};
}
function takeDraft(){
 stageSectionLayout();
 clearTimeout(draftTimer);
 if(!draftDirty)return null;
 draftDirty=false;
 return draftSnapshot(++draftRevision);
}
function flushDraft(){
 const data=takeDraft()||failedDraft?.data;
 if(!data)return draftWrites;
 pendingDraft=data;
 failedDraft=null;
 draftWrites=draftWrites.then(async()=>{
  try{
   await request('/configuration',data);
   if(pendingDraft===data)pendingDraft=null;
   wakePlaybackStatus();
  }catch(error){
   if(pendingDraft===data)failedDraft={data,error};
   const status=el('error');
   if(!error.inStatus&&!status.textContent)showCommandError(error.message);
  }finally{updateDraftCloseGuard()}
 });
 return draftWrites;
}
async function persistPendingDraft(){
 await flushDraft();
 if(failedDraft)throw failedDraft.error;
}
document.addEventListener('input',event=>{if(inputs.has(event.target.id))scheduleDraft()});

let browserGeometryRevision=0, lastBrowserBounds=null, browserBoundsWriting=false;
function isBrowserWindowMaximized(){
 // Chromium reports outer bounds rather than the native maximize flag.
 // Allow for invisible resize borders around the work area.
 const near=(value,target)=>Math.abs(value-target)<=16;
 return near(outerWidth,screen.availWidth)&&near(outerHeight,screen.availHeight)
  &&(!Number.isFinite(screen.availLeft)||near(screenX,screen.availLeft))
  &&(!Number.isFinite(screen.availTop)||near(screenY,screen.availTop));
}
function browserWindowGeometry(){
 if(!standaloneWindow||document.fullscreenElement||outerWidth<100||outerHeight<100)return null;
 const maximized=isBrowserWindowMaximized();
 const bounds=maximized?null:{x:Math.round(screenX),y:Math.round(screenY),w:Math.round(outerWidth),h:Math.round(outerHeight)};
 return {revision:++browserGeometryRevision,maximized,bounds};
}
async function saveBrowserGeometry(){
 if(browserBoundsWriting||document.hidden)return;
 const geometry=browserWindowGeometry();
 if(!geometry)return;
 const bounds=JSON.stringify([geometry.maximized,geometry.bounds]);
 if(bounds===lastBrowserBounds)return;
 browserBoundsWriting=true;
 try{
  await request('/configuration',{action:'browser-window',...geometry});
  lastBrowserBounds=bounds;
 }catch(error){/* Retry on the next geometry check. */}
 finally{browserBoundsWriting=false}
}
if(standaloneWindow)setInterval(saveBrowserGeometry,1000);

function draftFitsKeepalive(body){
 return new Blob([body]).size<=keepaliveBodyLimit;
}
function protectOversizedDraft(event){
 const draft=draftDirty?draftSnapshot(draftRevision+1):pendingDraft;
 if(!draft||draftFitsKeepalive(JSON.stringify({draft,geometry:browserWindowGeometry()})))return;
 // Chromium cannot carry a large request after the page has gone away.
 void flushDraft();
 event.preventDefault();
 event.returnValue=true;
}
function updateDraftCloseGuard(){
 if(draftDirty||pendingDraft)window.addEventListener('beforeunload',protectOversizedDraft);
 else window.removeEventListener('beforeunload',protectOversizedDraft);
}
window.addEventListener('pagehide',event=>{
 const draft=takeDraft()||pendingDraft;
 if(event.persisted&&!draft)return;
 const geometry=event.persisted?null:browserWindowGeometry();
 let body=JSON.stringify(event.persisted?draft:{draft,geometry});
 if(!draftFitsKeepalive(body)){
  if(event.persisted){scheduleDraft();return}
  body=JSON.stringify({geometry});
 }
 fetch(event.persisted?'/configuration':'/tab-close',{
  method:'POST',headers:{...headers,'Content-Type':'application/json'},body,keepalive:true
 }).catch(()=>{});
});

function bindConfigurationControls() {
 const preferences=el('preferences_button');
 preferences.disabled=true;
 preferences.onclick=openPreferences;
 el('import_config_button').onclick=()=>showPicker('configuration-import');
 el('export_config_button').onclick=()=>{
  el('saveName').value='mulimgviewer-settings.json';
  showPicker('configuration-export',values().output_directory.trim());
 };
 for(const [id,fn] of Object.entries(configActions))el(id).onclick=fn;
}

function openPreferences(){
 const area=el('prefFields'),tabs=document.createElement('div');
 const actionLabels=Object.fromEntries(Object.values(prefs.edit_menu).map(item=>[item.action,item.label]));
 const panels=[],buttons=[];
 tabs.className='actions';
 tabs.setAttribute('role','tablist');
 area.replaceChildren(tabs);
 function selectTab(index){
  buttons.forEach((button,i)=>{
   button.setAttribute('aria-selected',String(i===index));
   button.tabIndex=i===index?0:-1;
   panels[i].hidden=i!==index;
  });
 }
 for(const section of ['hotkeys','exif_display']){
  const shortcuts=section==='hotkeys',group=document.createElement('div'),tab=document.createElement('button');
  const index=buttons.length;
  tab.id='pref-tab-'+section;group.id='pref-panel-'+section;
  tab.textContent=uiText(shortcuts?'Shortcuts':'EXIF');
  tab.type='button';
  tab.setAttribute('role','tab');tab.setAttribute('aria-controls',group.id);
  group.setAttribute('role','tabpanel');group.setAttribute('aria-labelledby',tab.id);
  buttons.push(tab);panels.push(group);tabs.append(tab);area.append(group);
  tab.onclick=()=>selectTab(index);
  tab.onkeydown=event=>{
   if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
   event.preventDefault();
   const target=event.key==='Home'?0:event.key==='End'?buttons.length-1:(index+1)%buttons.length;
   selectTab(target);buttons[target].focus();
  };
  for(const [name,value] of Object.entries(prefs[section])){
   const label=document.createElement('label'),input=document.createElement('input');
   label.className='field';
   label.append(document.createTextNode(shortcuts?uiText(actionLabels[name]):name),input);
   input.dataset.section=section;input.dataset.key=name;
   if(shortcuts)input.value=value;
   else{input.type='checkbox';input.checked=value}
   group.append(label);
  }
 }
 selectTab(0);
 el('preferences').showModal();
}
el('prefOK').onclick=async()=>{
 const data={hotkeys:{},exif_display:{}};
 for(const input of el('prefFields').querySelectorAll('input')){
  data[input.dataset.section][input.dataset.key]=input.type==='checkbox'?input.checked:input.value.trim().toUpperCase();
 }
 const button=el('prefOK'),close=el('prefClose'),fields=el('prefFields');
 button.disabled=close.disabled=fields.inert=true;
 try{
  await persistPendingDraft();
  await applyPreferences(data);
  el('preferences').close();
 }
 catch(error){
  if(!error.inStatus)showCommandError(error.message);
  await showViewerMessage('Shortcuts / EXIF',uiText(error.message));
 }
 finally{button.disabled=close.disabled=fields.inert=false}
};
el('prefClose').onclick=()=>el('preferences').close();
el('prefFields').addEventListener('keydown',event=>{
 if(!event.target.matches('input[data-section]')||!isSubmitKey(event))return;
 event.preventDefault();
 if(!event.repeat)el('prefOK').click();
});
el('preferences').addEventListener('cancel',event=>{
 if(el('prefOK').disabled)event.preventDefault();
});

async function restoreConfig(config){
 if(!config.output)throw Error('Expected a MulimgViewer configuration');
 const [translation,preferences]=await Promise.all([
  readWithRetry(()=>request('/language',{})),
  readWithRetry(()=>request('/preferences',{}))
 ]);
 setValues({...defaults,...config.output});
 await presentLanguage(translation);
 presentPreferences(preferences,{restoreLayout:true});
}
let applyingConfiguration=false;
async function withConfigurationControls(operation){
 if(applyingConfiguration)return;
 const panels=document.querySelectorAll('header,nav,main,#sources,#catalog,#about');
 const activePanels=Array.from(panels).filter(panel=>!panel.inert);
 const focus=document.activeElement;
 applyingConfiguration=true;
 for(const panel of activePanels)panel.inert=true;
 try{return await operation()}
 finally{
  for(const panel of activePanels)panel.inert=false;
  applyingConfiguration=false;
  if(focus?.isConnected&&focus!==document.body)focus.focus({preventScroll:true});
 }
}
async function loadConfig(action,path){
 return withConfigurationControls(async()=>{
  await Promise.all([flushDraft(),outputDirectoryWrites,languageWrites,controlCommands]);
  const data={action,path,revision:++draftRevision};
  let config;
  try{config=await request('/configuration',data)}
  catch(error){
   if(!isTransientReadError(error))throw error;
   const receipt=await readWithRetry(()=>request('/configuration',{action:'restore-status',revision:data.revision}));
   if(!receipt.applied)throw error;
   config=receipt.configuration;
  }
  pendingDraft=failedDraft=null;
  updateDraftCloseGuard();
  await restoreConfig(config);
 });
}
const configActions={
 reset_config_button:()=>run(()=>loadConfig('reset')),
 save_config_button:()=>run(()=>withConfigurationControls(async()=>{
  await languageWrites;
  await request('/configuration',{action:'save',output:values(),...settingsLayout()});
 })),
 load_config_button:()=>run(()=>loadConfig('load'))
};
async function exportConfigurationFile(directory){
 const button=el('useDir');
 if(button.disabled)return;
 button.disabled=true;
 const data={action:'export-file',directory,name:el('saveName').value.trim(),
  output:values(),...settingsLayout()};
 try{
  let result=await request('/configuration',data);
  if(!el('picker').open||pickerPurpose!=='configuration-export')return;
  if(result.exists){
   if(!await confirmFileReplacement(result))return;
   if(!el('picker').open||pickerPurpose!=='configuration-export')return;
   result=await request('/configuration',{...data,overwrite:true});
   if(!el('picker').open||pickerPurpose!=='configuration-export')return;
  }
  wakePlaybackStatus();
  el('picker').close();
 }finally{button.disabled=false}
}
