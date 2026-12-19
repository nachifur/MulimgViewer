'use strict';

function buildAbout(about) {
 for(const [name,value] of about.details){
  const dt=document.createElement('dt'),dd=document.createElement('dd');
  dt.textContent=name;
  if(name==='Contact'){
   const link=document.createElement('a');
   link.href='mailto:'+value;
   link.textContent=value;
   dd.append(link);
  }else dd.textContent=value;
  el('aboutDetails').append(dt,dd);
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
el('aboutInfo').addEventListener('keydown',event=>{
 if(event.altKey||event.shiftKey||!(event.ctrlKey||event.metaKey)||event.key.toLowerCase()!=='a')return;
 event.preventDefault();
 window.getSelection()?.selectAllChildren(event.currentTarget);
});
