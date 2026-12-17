'use strict';

function sourceLines(){
 return el('paths').value.split(/\r\n|[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/)
  .map(path=>path.replace(/^[\s\u001f]+|[\s\u001f]+$/g, '').replace(/^(["'])(.*)\1$/, '$2')).filter(Boolean);
}
function appendManualSources(added){
 const paths=sourceLines(),existing=new Set(paths);
 for(const path of added)if(!existing.has(path)){paths.push(path);existing.add(path)}
 el('paths').value=paths.join('\n');
 manualPathsChanged();
}
function countSources(){
 const count=sourceLines().length;
 el('sourceCount').textContent=uiText(count===1?'{count} source':'{count} sources').replace('{count}',String(count));
 for(const id of ['load','removeLast','removeAll'])el(id).disabled=count===0;
}
let manualSourceError='';
function manualPathsChanged(){
 manualSourceError='';
 presentManualSourceError();
 countSources();
}
function presentManualSourceError(){
 const failed=Boolean(manualSourceError);
 const error=el('sourceError');
 el('pathHint').hidden=failed;
 error.hidden=!failed;
 error.textContent=failed?uiText(manualSourceError):'';
 el('paths').setAttribute('aria-describedby',failed?'sourceError':'pathHint');
}
el('paths').oninput=manualPathsChanged;
let applyingSources=false, manualVideo=false, manualInputRevision=0, sourceEditorRequest=0;
function presentManualSources(){
 el('sourcesTitle').textContent=uiText(manualVideo?'Parallel video sources':'Parallel image folders');
 el('browse').textContent=uiText(manualVideo?'Add videos...':'Add folders...');
 el('pathHint').textContent=uiText(manualVideo?'One video per line, in display order.':'One folder per line, in display order.');
 presentManualSourceError();
 countSources();
}
async function openSources(mode=el('inputMode').selectedIndex){
 const serial=++sourceEditorRequest;
 if(mode===2){
  if(el('sources').open){
   raiseViewerDialog(el('sources'));
   if(!applyingSources)el('paths').focus();
   return;
  }
  const video=values().video_mode;
  const {paths,input_revision}=await command('manual-sources',{video});
  if(serial!==sourceEditorRequest||el('sources').open||values().video_mode!==video)return;
  manualVideo=video;
  manualInputRevision=input_revision;
  el('paths').value=paths.join('\n');manualSourceError='';
  presentManualSources();
  el('sources').show();el('paths').focus();
 }else showPicker('open','',mode);
}
function presentLoadedInput(mode,video){
 el('inputMode').selectedIndex=mode;
 el('video_mode').checked=video;
 syncControls();
}
el('open').onclick=()=>run(openSources);
el('inputMode').addEventListener('change',()=>run(()=>command('input-mode',{mode:el('inputMode').selectedIndex})));
el('browse').onclick=()=>showPicker('manual');

function acceptsDroppedSource(event){
 const types=event.dataTransfer?.types||[];
 return types.includes('Files')||el('stage').contains(event.target)&&
  (types.includes('text/uri-list')||types.includes('text/plain'));
}
function canOpenDroppedSource(event){
 return !el('open').disabled&&!applyingConfiguration&&!applyingSources&&
  !document.querySelector('dialog:modal')&&!event.target.closest?.('dialog[open]');
}
document.addEventListener('dragover',event=>{
 if(!acceptsDroppedSource(event))return;
 event.preventDefault();
 event.dataTransfer.dropEffect=canOpenDroppedSource(event)?'copy':'none';
});
document.addEventListener('drop',event=>{
 if(!acceptsDroppedSource(event))return;
 event.preventDefault();
 if(!canOpenDroppedSource(event))return;
 const transfer=event.dataTransfer,uris=transfer.getData('text/uri-list');
 const text=uris||transfer.getData('text/plain');
 if(!text&&transfer.types.includes('Files')){
  showCommandError('Use Open to select local files, or drop their full paths.');
  return;
 }
 run(async()=>{
  const result=await command('open-dropped',{text,uri_list:Boolean(uris),settings:values()});
  presentLoadedInput(result.input_mode,result.video_mode);
 });
});

el('removeLast').onclick=()=>{el('paths').value=sourceLines().slice(0,-1).join('\n');manualPathsChanged()};
el('removeAll').onclick=()=>{el('paths').value='';manualPathsChanged()};

function cancelManualSources(event){
 event.preventDefault();
 const editor=el('sources');
 if(applyingSources||!editor.open)return;
 const video=manualVideo,input_revision=manualInputRevision;
 editor.close();
 run(()=>command('cancel-input',{mode:2,video,input_revision}));
}
el('sources').addEventListener('cancel',cancelManualSources);
el('sources').addEventListener('submit',cancelManualSources);
el('sources').addEventListener('keydown',e=>{
 if(e.isComposing||e.defaultPrevented)return;
 if(e.key==='Escape'&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!e.shiftKey){cancelManualSources(e);return}
 const primary=(e.ctrlKey||e.metaKey)&&!e.altKey;
 if(primary&&!e.shiftKey&&isSubmitKey(e)){e.preventDefault();el('load').click()}
 if(primary&&e.shiftKey&&['Delete','Backspace'].includes(e.key)){e.preventDefault();el(e.key==='Delete'?'removeAll':'removeLast').click()}
});
el('load').onclick=()=>run(async()=>{
 if(applyingSources)return;
 applyingSources=true;
 manualSourceError='';
 presentManualSourceError();
 const editor=el('sources').querySelector('form');
 editor.inert=true;
 try{
  const result=await command('open',{manual_text:el('paths').value,
   settings:{...values(),choice_input_mode:2,video_mode:manualVideo}});
  presentLoadedInput(2,result.video_mode);
  el('sources').close();
 }catch(error){
  if(error.name!=='AbortError'){
   manualSourceError=error.message;
   presentManualSourceError();
  }
 }finally{editor.inert=false;applyingSources=false}
},'sourceError');
