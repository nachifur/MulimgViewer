'use strict';

const imageMenu=el('imageActions'),contextBox=el('contextBox');
const contextBoxCaption=contextBox.querySelector('summary');
let imageMenuAnchor=null,canvasMenuLabels={},imageMenuInvocation=0;
let canvasPublication=null;
imageMenu.addEventListener('close',()=>{if(!imageMenu.open)++imageMenuInvocation});
function placeImageMenu(){
 if(!imageMenu.open||!imageMenuAnchor)return;
 const [x,y]=imageMenuAnchor;
 imageMenu.style.left=Math.max(0,Math.min(x,innerWidth-imageMenu.offsetWidth))+'px';
 imageMenu.style.top=Math.max(0,Math.min(y,innerHeight-imageMenu.offsetHeight))+'px';
}
contextBox.addEventListener('toggle',placeImageMenu);
imageMenu.addEventListener('keydown',event=>{
 const focused=document.activeElement;
 const inSubmenu=contextBox.contains(focused)&&focused!==contextBoxCaption;
 if(['ArrowRight','Enter'].includes(event.key)&&focused===contextBoxCaption){
  event.preventDefault();
  contextBox.open=true;
  el('moveHere').focus();
  return;
 }
 if(event.key==='Enter'&&focused.matches('button')){
  event.preventDefault();
  if(!event.repeat)focused.click();
  return;
 }
 if(event.key==='ArrowLeft'&&contextBox.contains(focused)&&contextBox.open){
  event.preventDefault();
  contextBox.open=false;
  contextBoxCaption.focus();
  return;
 }
 if(!['ArrowUp','ArrowDown','Home','End'].includes(event.key))return;
 event.preventDefault();
 const selector=inSubmenu?'#contextBox button':
  ':scope > button, :scope > .actions > button, :scope > details:not([hidden]) > summary';
 const items=Array.from(imageMenu.querySelectorAll(selector)).filter(item=>!item.hidden&&!item.disabled);
 const index=items.indexOf(focused);
 const next=event.key==='Home'?0:event.key==='End'?items.length-1:
  event.key==='ArrowDown'?(index+1)%items.length:(index>0?index-1:items.length-1);
 items[next]?.focus();
});
imageMenu.addEventListener('cancel',event=>{
 if(!contextBox.open)return;
 event.preventDefault();
 contextBox.open=false;
 contextBoxCaption.focus();
});
imageMenu.addEventListener('pointerdown',event=>{
 if(event.target!==imageMenu)return;
 const {left,right,top,bottom}=imageMenu.getBoundingClientRect();
 if(event.clientX<left||event.clientX>=right||event.clientY<top||event.clientY>=bottom)imageMenu.close();
});
for(const [button,target] of [['contextRefresh','apply'],['contextPrevious','previous'],['contextNext','next'],['contextSave','save']])el(button).onclick=()=>{el('imageActions').close();el(target).click()};
let contextSelection=null,contextBoxTarget=null,contextTitle="",displayVideo=false;
el('quickPick').onclick=()=>{el('imageActions').close();startExport(true)};
for(const [id,action] of [['createHere','create-box'],['moveHere','move-box'],['deleteHere','delete-context-box'],
                          ['clearHere','clear-context-boxes']]){
 el(id).onclick=()=>run(async()=>{
  el('imageActions').close();
  const target={...contextBoxTarget};
  if(action==='create-box')target.colour=values().colourPicker_draw;
  await command(action,target);
 });
}
async function openCanvasMenu(x,y){
 if(document.querySelector('dialog:modal'))return;
 const invocation=++imageMenuInvocation,clickedRevision=revision;
 let opened=false;
 const current=()=>imageMenuInvocation===invocation&&
  (opened?imageMenu.open:!document.querySelector('dialog:modal'));
 const publication=canvasPublication;
 if(publication){
  const {available}=await command('canvas-menu-available');
  if(!available||!current())return;
  for(const id of ['quickPick','createHere','contextBox','clearHere','inject'])el(id).hidden=true;
  contextSelection=contextBoxTarget=null;
  contextBox.open=false;
  imageMenuAnchor=[x,y];
  imageMenu.showModal();
  opened=true;
  placeImageMenu();
  await publication.catch(()=>{});
 }
 if(!current())return;
 const rect=surface.getBoundingClientRect();
 const onCanvas=clickedRevision&&revision===clickedRevision&&x>=rect.left&&x<rect.right&&y>=rect.top&&y<rect.bottom;
 const points=onCanvas?point({clientX:x,clientY:y}):[-1,-1];
 const tool=surface.dataset.tool==='magnifier'?'magnifier':null;
 const state=await command('canvas-press',{revision:clickedRevision,points,
  context:true,tool,select_box:el('select_img_box').checked});
 if(!current())return;
 if(!state){
  if(opened)imageMenu.close();
  return;
 }
 const sameFrame=state.revision===clickedRevision&&state.revision===revision;
 const hasImage=sameFrame&&state.slot!==null;
 contextSelection=hasImage?[state.revision,state.slot,state.grid]:null;
 contextBoxTarget=sameFrame?{revision:state.revision,selection_revision:state.selection_revision}:null;
 contextTitle=values().title_rename_text.trim();
 el('quickPick').hidden=!hasImage;
 el('createHere').hidden=!sameFrame||!state.can_create_box;
 contextBox.hidden=!sameFrame||!state.can_edit_box;
 contextBox.open=false;
 el('clearHere').hidden=!sameFrame||!state.boxes;
 el('inject').hidden=!hasImage||!contextTitle;
 const box=state.selected_box+1;
 contextBoxCaption.textContent=canvasMenuLabels.box+' ('+box+')';
 el('moveHere').textContent=canvasMenuLabels.move.replace('{box}',String(box));
 el('deleteHere').textContent=canvasMenuLabels.delete.replace('{box}',String(box));
 const titleCharacters=Array.from(contextTitle);
 const title=titleCharacters.length>20?titleCharacters.slice(0,20).join('')+'...':contextTitle;
 el('inject').textContent=canvasMenuLabels.inject.replace('{title}',()=>title);
 if(!opened){
  imageMenuAnchor=[x,y];
  imageMenu.showModal();
 }
 placeImageMenu();
}
el('stage').oncontextmenu=event=>{
 event.preventDefault();
 run(()=>openCanvasMenu(event.clientX,event.clientY));
};
el('stage').addEventListener('keydown',event=>{
 if(event.key!=='ContextMenu'&&!(event.shiftKey&&event.key==='F10'))return;
 event.preventDefault();
 const frame=surface.getBoundingClientRect(),viewport=stage.getBoundingClientRect();
 const left=Math.max(frame.left,viewport.left),right=Math.min(frame.right,viewport.right);
 const top=Math.max(frame.top,viewport.top),bottom=Math.min(frame.bottom,viewport.bottom);
 const visible=right>left&&bottom>top&&el('empty').hidden;
 const x=visible?(left+right)/2:(viewport.left+viewport.right)/2;
 const y=visible?(top+bottom)/2:(viewport.top+viewport.bottom)/2;
 run(()=>openCanvasMenu(x,y));
});
el('inject').onclick=()=>run(async()=>{
 const [selectedRevision,slot]=contextSelection;
 el('imageActions').close();
 await command('inject',{revision:selectedRevision,slot,title:contextTitle});
});
