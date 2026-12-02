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

function buildAbout(about) {
 for(const [name,value] of about.details){
  const dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=name;dd.textContent=value;el('aboutDetails').append(dt,dd);
 }
 for(const {label,url} of about.links){
  const link=document.createElement('a');link.textContent=label;link.target='_blank';link.rel='noopener';
  if(url)link.href=url;
  if(label==='Releases')link.id='releasesLink';
  if(label==='Documentation')link.id='documentationLink';
  el('aboutClose').before(link);
 }
}

let announcedUpdate=null;
function presentUpdateNotice(){
 const version=announcedUpdate;
 const notice=el('updateNotice'),releases=el('releasesLink');
 notice.hidden=!version;
 notice.textContent=version?formatMessage('New version available: {version}',{version}):'';
 if(releases)releases.textContent=uiText(version?'Get new version':'Releases');
}
function showAbout(){
 presentUpdateNotice();
 const dialog=el('about');
 if(!dialog.open)dialog.show();
 raiseViewerDialog(dialog);
 el('aboutClose').focus();
}
el('aboutClose').onclick=()=>el('about').close();

let viewerMessageDone=null;
function showViewerMessage(title,message,action=null){
 if(viewerMessageDone)return Promise.resolve(false);
 const dialog=el('viewerMessage'),confirmButton=el('viewerMessageConfirm');
 el('viewerMessageTitle').textContent=uiText(title);
 el('viewerMessageBody').textContent=message;
 el('viewerMessageDismiss').textContent=uiText(action?'Cancel':'Close');
 confirmButton.textContent=action?uiText(action):'';
 confirmButton.hidden=!action;
 const answer=new Promise(resolve=>{viewerMessageDone=resolve});
 dialog.showModal();
 return answer;
}
function finishViewerMessage(confirmed){
 const dialog=el('viewerMessage'),done=viewerMessageDone;
 viewerMessageDone=null;
 if(dialog.open)dialog.close();
 done?.(confirmed);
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
