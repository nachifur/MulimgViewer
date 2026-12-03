'use strict';

function moveDialog(dialog,x,y){
 const left=Math.max(0,Math.min(innerWidth-dialog.offsetWidth,x));
 const top=Math.max(0,Math.min(innerHeight-dialog.offsetHeight,y));
 dialog.style.inset=`${top}px auto auto ${left}px`;
}
function keepDialogVisible(dialog){
 if(!dialog.open||!dialog.style.inset)return;
 const {left,top}=dialog.getBoundingClientRect();
 moveDialog(dialog,left,top);
}
const movableDialogs=document.querySelectorAll('dialog[data-movable]');
const dialogResizeObserver=new ResizeObserver(entries=>{
 for(const {target} of entries)keepDialogVisible(target);
});
const floatingDialogs=[el('catalog'),el('about'),el('sources')];
function raiseViewerDialog(dialog){
 floatingDialogs.splice(floatingDialogs.indexOf(dialog),1);
 floatingDialogs.push(dialog);
 floatingDialogs.forEach((item,index)=>{item.style.zIndex=String(5+index)});
}
for(const dialog of floatingDialogs){
 dialog.addEventListener('focusin',()=>raiseViewerDialog(dialog));
 dialog.addEventListener('pointerdown',()=>raiseViewerDialog(dialog));
 dialog.addEventListener('keydown',event=>{
  if(event.defaultPrevented||!dialog.open||event.key!=='Tab'||event.ctrlKey||event.metaKey||event.altKey)return;
  const controls=[...dialog.querySelectorAll('button,a[href],input,select,textarea,[tabindex]')].filter(node=>
   node.tabIndex>=0&&!node.matches(':disabled')&&!node.closest('[inert]')&&
   node.getClientRects().length&&getComputedStyle(node).visibility==='visible');
  const active=document.activeElement;
  if(controls.includes(active)&&active!==(event.shiftKey?controls[0]:controls.at(-1)))return;
  event.preventDefault();
  (event.shiftKey?controls.at(-1):controls[0])?.focus();
 });
}
for(const dialog of movableDialogs){
 const handle=dialog.querySelector('[data-dialog-handle]');
 let dragOffset=null;
 handle.addEventListener('pointerdown',event=>{
  if(!event.isPrimary||event.button!==0||event.target.closest('button,a,input,select,textarea'))return;
  const {left,top}=dialog.getBoundingClientRect();
  dragOffset={id:event.pointerId,x:event.clientX-left,y:event.clientY-top};
  handle.setPointerCapture(event.pointerId);
  event.preventDefault();
 });
 handle.addEventListener('pointermove',event=>{
  if(dragOffset?.id!==event.pointerId)return;
  dialog.style.position='fixed';
  dialog.style.margin='0';
  moveDialog(dialog,event.clientX-dragOffset.x,event.clientY-dragOffset.y);
 });
 handle.addEventListener('lostpointercapture',()=>{dragOffset=null});
 dialog.addEventListener('close',()=>{
  if(dialog.open)return;
  for(const name of ['position','margin','inset','width','height'])dialog.style.removeProperty(name);
 });
 dialogResizeObserver.observe(dialog);
}
window.addEventListener('resize',()=>movableDialogs.forEach(keepDialogVisible));

let viewerMessageDone=null;
const viewerMessages=[];
function showViewerMessage(title,message,action=null){
 return new Promise(resolve=>{
  viewerMessages.push({title,message,action,resolve});
  openNextViewerMessage();
 });
}
function openNextViewerMessage(){
 if(viewerMessageDone||!viewerMessages.length)return;
 const {title,message,action,resolve}=viewerMessages.shift();
 const dialog=el('viewerMessage'),confirmButton=el('viewerMessageConfirm');
 el('viewerMessageTitle').textContent=uiText(title);
 el('viewerMessageBody').textContent=message;
 el('viewerMessageDismiss').textContent=uiText(action?'Cancel':'Close');
 confirmButton.textContent=action?uiText(action):'';
 confirmButton.hidden=!action;
 viewerMessageDone=resolve;
 dialog.showModal();
}
function finishViewerMessage(confirmed){
 const dialog=el('viewerMessage'),done=viewerMessageDone;
 viewerMessageDone=null;
 if(dialog.open)dialog.close();
 done?.(confirmed);
 openNextViewerMessage();
}
el('viewerMessage').addEventListener('submit',event=>{
 event.preventDefault();
 finishViewerMessage(event.submitter===el('viewerMessageConfirm'));
});
el('viewerMessage').addEventListener('keydown',event=>{
 if(event.key!=='Escape')return;
 event.preventDefault();
 event.stopPropagation();
 finishViewerMessage(false);
});
el('viewerMessage').addEventListener('close',event=>{
 if(!event.currentTarget.open)finishViewerMessage(false);
});
function confirmFileReplacement(destination){
 return showViewerMessage('Export',formatMessage('Replace existing file {path}?',destination),'Export');
}
