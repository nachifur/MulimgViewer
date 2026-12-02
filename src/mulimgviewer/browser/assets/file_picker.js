'use strict';

let listing, offset=0, browseSerial=0, pickerInstance=0, pickerPurpose='open', pickerInputMode=0, pickerVideo=false;
function pickerLocation(){
 return {purpose:pickerPurpose,mode:pickerInputMode,video:pickerVideo};
}
const pickedVideos=new Set();
let pickedFile=null,videoSelectionAnchor=null,videoSelectionVersion=0,pendingVideoSelection=null,pickerSubmitting=false;
function folderInput(){
 if(['parallel-list','configuration-import'].includes(pickerPurpose))return false;
 return ['output','export','index-export','configuration-export'].includes(pickerPurpose)
  || pickerInputMode===1 || (pickerInputMode!==3 && !pickerVideo);
}
function saveFilePicker(){
 return pickerPurpose==='index-export'||pickerPurpose==='configuration-export';
}
function pickerKind(){
 if(pickerPurpose==='configuration-import'||pickerPurpose==='configuration-export')return 'config';
 if(pickerPurpose==='index-export')return 'workbook';
 if(!el('pickerFilterRow').hidden)return el('pickerFilter').value;
 return folderInput()?'folder':'video';
}

function clearPickedFile(){
 el('entries').querySelector('[aria-pressed=true]')?.setAttribute('aria-pressed','false');
 pickedFile=null;
}
function pickerFiles(){
 return [...el('entries').querySelectorAll('button[data-path]')];
}
function presentPickedVideos(){
 for(const file of pickerFiles())file.setAttribute('aria-pressed',String(pickedVideos.has(file.dataset.path)));
}
function selectPickerVideos(item,{shiftKey=false,ctrlKey=false,metaKey=false}={}){
 ++videoSelectionVersion;
 const files=pickerFiles();
 const modifier=ctrlKey||metaKey;
 const path=item.dataset.path;
 if(shiftKey&&videoSelectionAnchor){
  const [first,last]=[files.indexOf(videoSelectionAnchor),files.indexOf(item)].sort((a,b)=>a-b);
  if(!modifier)pickedVideos.clear();
  for(const file of files.slice(first,last+1))pickedVideos.add(file.dataset.path);
 }else{
  if(modifier&&pickedVideos.has(path))pickedVideos.delete(path);
  else{
   if(!modifier)pickedVideos.clear();
   pickedVideos.add(path);
  }
  videoSelectionAnchor=item;
 }
 presentPickedVideos();
}

function pickerQuery(path){
 return {path,base:listing?.path,kind:pickerKind(),sort:el('pickerSort').value};
}
function requestVideoSelection(operation){
 let completed=false;
 const selection=run(async()=>{
  await operation();
  completed=true;
 },'pickerStatus').then(()=>completed);
 pendingVideoSelection=selection;
 selection.finally(()=>{if(pendingVideoSelection===selection)pendingVideoSelection=null});
}
async function selectAllPickerVideos(){
 const version=++videoSelectionVersion;
 const {paths}=await request('/files',{...pickerQuery(listing.path),select_files:true});
 if(version!==videoSelectionVersion||!el('picker').open||pickerSubmitting)return;
 pickedVideos.clear();
 for(const path of paths)pickedVideos.add(path);
 presentPickedVideos();
}

async function browse(path,append=false,{initial=false,keepSelection=false,remaining=false}={}){
 const serial=++browseSerial, nextOffset=append?offset:0;
 if(!append){
  ++videoSelectionVersion;
  el('more').hidden=true;
 }
 const query=pickerQuery(path);
 const picker=initial?pickerLocation():undefined;
 const data=await request('/files',{...query,offset:nextOffset,picker,remaining});
 if(serial!==browseSerial || !el('picker').open)return;
 if(data.directory===false){
  if(folderInput())throw Error(uiText('Choose a folder'));
  return choosePath(data.path);
 }
 listing=data;offset=nextOffset+data.entries.length;el('directory').value=data.path;
 el('locations').replaceChildren(...data.locations.map(p=>new Option(p,p)));
 el('locations').value=data.path;
 const entries=el('entries'),active=document.activeElement;
 const focusIndex=append&&active===el('more')?entries.childElementCount:
                  !append&&entries.contains(active)?0:null;
 if(!append){
  ++videoSelectionVersion;
  if(!keepSelection){
   pickedFile=null;
   pickedVideos.clear();
  }
  videoSelectionAnchor=null;
  entries.replaceChildren();
  entries.parentElement.scrollTop=0;
 }
 const page=document.createDocumentFragment();
 for(const entry of data.entries){
  const b=document.createElement('button');b.textContent=entry.name+(entry.directory?'/':'');
  if(entry.directory){
   b.onclick=()=>run(()=>browse(entry.path),'pickerStatus');
  }else{
   const multiple=pickerPurpose==='manual';
   b.setAttribute('aria-pressed',String(multiple?pickedVideos.has(entry.path):pickedFile===entry.path));
   b.dataset.path=entry.path;
   const selectFile=()=>{
    clearPickedFile();
    pickedFile=entry.path;
    b.setAttribute('aria-pressed','true');
    if(saveFilePicker()){
     ++browseSerial;
     el('directory').value=listing.path;
     el('saveName').value=entry.name;
    }
   };
   b.onclick=event=>{
    if(multiple){
     selectPickerVideos(b,event);
    }else selectFile();
   };
   const open=()=>run(()=>{
    if(!saveFilePicker())return choosePath(entry.path);
    selectFile();
    return confirmAddress();
   },'pickerStatus');
   b.ondblclick=open;
   b.onkeydown=event=>{
    if(!isSubmitKey(event))return;
    event.preventDefault();
    if(multiple&&pickedVideos.size)run(()=>choosePath([...pickedVideos].at(-1)),'pickerStatus');
    else open();
   };
  }
  page.append(b);
 }
 entries.append(page);
 if(focusIndex!==null)(entries.children[focusIndex]||el('directory')).focus();
 el('emptyListing').textContent=uiText(query.kind==='folder'?'No subfolders':'No matching files or folders');
 el('emptyListing').hidden=el('entries').childElementCount>0;
 el('more').hidden=!data.more;
 if(saveFilePicker())el('newFolder').disabled=false;
 return data;
}
async function resolveSaveAddress(name=''){
 const serial=++browseSerial;
 const target=await request('/files',{path:el('directory').value,base:listing?.path,name,save_target:true});
 if(serial===browseSerial&&el('picker').open)return target;
}
async function showSaveAddress(target){
 if(listing?.path!==target.directory&&!await browse(target.directory))return false;
 el('directory').value=target.directory;
 const name=el('saveName');
 if(target.navigate||(target.name&&target.name!==name.value)){
  clearPickedFile();
  name.value=target.name;
 }
 return true;
}
async function goToPickerAddress(){
 if(!saveFilePicker())return browse(el('directory').value);
 const target=await resolveSaveAddress();
 if(target)await showSaveAddress(target);
}
async function confirmAddress(){
 const instance=pickerInstance;
 if(pendingVideoSelection&&!(await pendingVideoSelection))return;
 if(!el('picker').open||instance!==pickerInstance)return;
 if(saveFilePicker()){
  const target=await resolveSaveAddress(el('saveName').value);
  if(!target||!await showSaveAddress(target))return;
  if(target.navigate){
   el('saveName').focus();
   return;
  }
  return choosePath(target.directory);
 }
 const raw=el('directory').value.trim();
 if(raw===listing?.path){
  if(pickedFile)return choosePath(pickedFile);
  if(pickedVideos.size)return choosePath([...pickedVideos][pickedVideos.size-1]);
 }
 if(!raw)throw Error(uiText('Enter a path'));
 const serial=++browseSerial;
 const target=await request('/files',{path:raw,base:listing?.path,resolve_only:true});
 if(serial!==browseSerial || !el('picker').open)return;
 if(target.directory && !folderInput())return browse(target.path);
 if(!target.directory && folderInput())throw Error(uiText('Choose a folder'));
 await choosePath(target.path);
}
async function choosePath(path){
 if(pickerSubmitting||!el('picker').open)return;
 const instance=pickerInstance;
 if(pendingVideoSelection&&!(await pendingVideoSelection))return;
 if(pickerSubmitting||!el('picker').open||instance!==pickerInstance)return;
 pickerSubmitting=true;
 const picker=el('picker'),title=el('pickerTitle'),focus=document.activeElement;
 const controls=Array.from(picker.children).filter(node=>node!==title);
 for(const control of controls)control.inert=true;
 title.focus({preventScroll:true});
 ++browseSerial;
 try{await applyPickerChoice(path)}
 finally{
  for(const control of controls)control.inert=false;
  pickerSubmitting=false;
  if(picker.open&&picker.contains(focus))focus.focus({preventScroll:true});
 }
}
async function withPickerFeedback(title,operation){
 try{return await operation()}
 catch(error){
  if(error.name!=='AbortError')await showViewerMessage(title,uiText(error.message));
  throw error;
 }
}
async function applyPickerChoice(path){
 await command('remember-picker-directory',{path,...pickerLocation()});
 if(pickerPurpose==='index-export')return withPickerFeedback('Export index',()=>saveIndexWorkbook(path));
 if(pickerPurpose==='configuration-export'){
  return withPickerFeedback('Export configuration file',()=>exportConfigurationFile(path));
 }
 if(pickerPurpose==='configuration-import'){
  await withPickerFeedback('Import configuration file',()=>loadConfig('import-file',path));
  el('picker').close();
  return;
 }
 if(pickerPurpose==='export'){
   const {started,retry}=await command('export-directory',{ticket:pendingExport,directory:path});
   const state=await readExportStatus();
   if(retry){
    const message=state?.text||uiText('Choose output dir');
    await showViewerMessage('Choose output dir',message);
    throw Error(message);
   }
   pendingExport=null;
   if(started){
    el('output_directory').value=path;
    scheduleDraft();
   }
   el('picker').close();
   return;
 }
 else if(pickerPurpose==='output'){
  await setOutputDirectory(path);
 }
 else if(pickerPurpose==='manual'){
  appendManualSources([...pickedVideos,path]);
 }else{
  const mode=pickerInputMode, settings={...values(),choice_input_mode:mode,video_mode:pickerVideo};
  const list=pickerPurpose==='parallel-list';
  el('picker').close();
  return run(async()=>{
   const result=await command(list?'open-parallel-list':'open',list?{path,settings}:{paths:[path],settings});
   presentLoadedInput(mode,result.video_mode);
  });
 }
 countSources();el('picker').close();
}
function showPicker(purpose,initialPath='',inputMode=el('inputMode').selectedIndex){
 if(pickerSubmitting||el('picker').open)return false;
 pickerPurpose=purpose;
 pickerInputMode=purpose==='manual'||purpose==='parallel-list'?2:inputMode;
 pickerVideo=purpose==='manual'?manualVideo:values().video_mode;
 pickedVideos.clear();
 pickedFile=null;
 el('entries').replaceChildren();
 el('locations').replaceChildren();
 el('more').hidden=true;
 el('emptyListing').hidden=true;
 const video=pickerVideo,mode=pickerInputMode;
 const list=purpose==='parallel-list'||(purpose==='open'&&mode===3);
 const filter=el('pickerFilter'), filterRow=el('pickerFilterRow');
 const videoFile=video&&(purpose==='manual'||(purpose==='open'&&mode===0));
 filterRow.hidden=!list&&!videoFile;
 filterRow.querySelector('label').textContent=uiText('Format');
 filter.replaceChildren(new Option(list?uiText('Image/Video File List')+' (*.txt;*.csv)':uiText('Video files'),list?'list':'video'),
  new Option(uiText('All files')+' (*.*)','all'));
 const namingFile=saveFilePicker();
 el('saveNameRow').hidden=el('newFolder').hidden=!namingFile;
 el('newFolder').disabled=namingFile;
 el('newFolderForm').hidden=true;
 const configurationTitle={'configuration-import':'Import configuration file','configuration-export':'Export configuration file'}[purpose];
 const title=configurationTitle||(purpose==='index-export'?'Export index':purpose==='output'||purpose==='export'?'Choose output dir':mode===3||purpose==='parallel-list'?'Choose the File List':mode===2?(video?'Add video sources':'Add image folder'):mode===1?(video?'Select folder containing videos':'Parallel auto choose input dir'):(video?'Choose video file':'Choose input dir'));
 el('pickerTitle').textContent=uiText(title);el('useDir').textContent=uiText(namingFile?'Save':folderInput()?'Select folder':'Open');
 el('up').title=uiText('Parent folder');el('up').setAttribute('aria-label',el('up').title);el('locations').setAttribute('aria-label',uiText('Locations'));
 ++browseSerial;++pickerInstance;++videoSelectionVersion;pendingVideoSelection=null;listing=null;
 el('directory').value=initialPath;
 el('pickerStatus').textContent='';el('picker').showModal();
 run(()=>browse(initialPath,false,{initial:true}),'pickerStatus');
 return true;
}

el('locations').onchange=e=>{if(e.target.value)run(()=>browse(e.target.value),'pickerStatus')};
el('go').onclick=()=>run(goToPickerAddress,'pickerStatus');

const newFolderForm=el('newFolderForm'),newFolderName=el('newFolderName');
el('newFolder').onclick=()=>{
 newFolderForm.hidden=false;
 newFolderName.value='';
 newFolderName.focus();
};
function closeNewFolder(){
 newFolderForm.hidden=true;
 el('newFolder').focus();
}
el('cancelNewFolder').onclick=closeNewFolder;
newFolderForm.addEventListener('keydown',event=>{
 if(event.key!=='Escape')return;
 event.preventDefault();
 event.stopPropagation();
 closeNewFolder();
});
newFolderForm.onsubmit=event=>{
 event.preventDefault();
 run(async()=>{
  const directory=listing?.path,serial=browseSerial;
  const button=el('createFolder');
  if(!directory||button.disabled)return;
  button.disabled=true;
  try{
   const created=await request('/files',{path:directory,create_folder:newFolderName.value.trim()});
   if(serial!==browseSerial||!el('picker').open)return;
   if(await browse(created.path)){
    newFolderForm.hidden=true;
    el('saveName').focus();
   }
  }finally{button.disabled=false}
 },'pickerStatus');
};
el('entries').addEventListener('keydown',event=>{
 const multiple=pickerPurpose==='manual'&&pickerVideo;
 const primary=event.ctrlKey||event.metaKey;
 if(event.altKey||(!multiple&&(primary||event.shiftKey)))return;
 const key=event.key;
 if(multiple&&primary&&!event.shiftKey&&key.toLowerCase()==='a'&&listing){
  event.preventDefault();
  if(!event.repeat)requestVideoSelection(selectAllPickerVideos);
  return;
 }
 if(!['ArrowUp','ArrowDown','Home','End'].includes(key))return;
 const range=multiple&&event.shiftKey;
 const children=()=>range?pickerFiles():[...el('entries').children];
 const from=event.target;
 const entries=children(), index=entries.indexOf(from);
 if(index<0)return;
 event.preventDefault();
 const finish=(items,{moveFocus=true}={})=>{
  const current=items.indexOf(from);
  if(current<0)return;
  const next=key==='Home'?0:key==='End'?items.length-1:
    Math.max(0,Math.min(items.length-1,current+(key==='ArrowUp'?-1:1)));
  const target=items[next];
  if(moveFocus)target.focus();
  if(!multiple||!target.dataset.path)return;
  if(range){
   videoSelectionAnchor??=from;
   selectPickerVideos(target,event);
  }else if(!primary)selectPickerVideos(target);
 };
 const loadEnd=key==='End'&&multiple;
 const loadNext=multiple&&key==='ArrowDown'&&index===entries.length-1;
 if((loadEnd||loadNext)&&listing?.more){
  const version=++videoSelectionVersion;
  requestVideoSelection(async()=>{
   await appendPickerPage(loadEnd);
   if(version===videoSelectionVersion&&el('picker').open){
    finish(children(),{moveFocus:document.activeElement===from});
   }
  });
 }else finish(entries);
});
el('directory').oninput=()=>{++browseSerial};
el('saveName').oninput=()=>{
 ++browseSerial;
 clearPickedFile();
};
el('directory').onkeydown=e=>{if(isSubmitKey(e)){e.preventDefault();el('go').click()}};
el('up').onclick=()=>run(()=>browse(listing?.parent||''),'pickerStatus');
let pendingPickerPage=null;
async function appendPickerPage(remaining=false){
 const directory=listing?.path, instance=pickerInstance;
 while(pendingPickerPage){
  await pendingPickerPage;
  if(!remaining)return;
 }
 if(!el('picker').open||instance!==pickerInstance||el('more').hidden||!listing
    ||listing.path!==directory||pickerSubmitting)return;
 pendingPickerPage=browse(directory,true,{remaining});
 try{await pendingPickerPage}
 finally{pendingPickerPage=null}
}
function requestPickerPage(){
 return run(()=>appendPickerPage(),'pickerStatus',false);
}
el('more').onclick=requestPickerPage;
el('more').parentElement.addEventListener('scroll',event=>{
 const list=event.currentTarget;
 if(list.scrollHeight-list.scrollTop-list.clientHeight<100)requestPickerPage();
},{passive:true});
const pickerPages=new IntersectionObserver(entries=>{
 if(entries.some(entry=>entry.isIntersecting))requestPickerPage();
},{root:el('more').parentElement,rootMargin:'0px 0px 100px'});
pickerPages.observe(el('more'));
el('pickerFilter').onchange=()=>run(()=>browse(listing?.path||''),'pickerStatus');
el('pickerSort').onchange=()=>run(()=>browse(listing?.path||'',false,{initial:!listing,keepSelection:true}),'pickerStatus');
el('useDir').onclick=()=>run(confirmAddress,'pickerStatus');
function cancelPicker(){
 if(pickerSubmitting)return;
 if(pickerPurpose==='index-export'){
  indexWorkbook=null;
 }
 el('picker').close();
 if(pickerPurpose==='export' && pendingExport!==null){
  const ticket=pendingExport;pendingExport=null;
  run(()=>command('cancel-export-directory',{ticket}));
 }
 if(pickerPurpose==='open'||pickerPurpose==='parallel-list'){
  run(()=>command('cancel-input',{mode:pickerInputMode,video:pickerVideo}));
 }
}
el('pickerClose').onclick=cancelPicker;
el('picker').addEventListener('cancel',e=>{e.preventDefault();cancelPicker()});
el('picker').addEventListener('keydown',e=>{
 if(pickerSubmitting&&e.key==='Escape'){e.preventDefault();e.stopPropagation()}
});
