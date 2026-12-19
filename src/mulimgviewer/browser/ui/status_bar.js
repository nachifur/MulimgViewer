'use strict';

const statusPathText=new Map();
const pendingStatusPaths=new Set();
const statusMeasure=document.createElement('canvas').getContext('2d');
const statusFooter=el('status').closest('footer');
let statusWidthPolicy;

function statusTextWidth(node,text){
 const font=getComputedStyle(node);
 statusMeasure.font=[font.fontStyle,font.fontWeight,font.fontSize,font.fontFamily].join(' ');
 return statusMeasure.measureText(text).width;
}

function updateStatusColumns(){
 if(!statusWidthPolicy)return;
 const style=getComputedStyle(statusFooter);
 const width=Math.floor(statusFooter.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight));
 if(width<4)return;
 const {mode,page,source,output,padding,source_share}=statusWidthPolicy;
 const preferred=(node,[min,max])=>Math.max(min,Math.min(max,statusTextWidth(node,statusPathText.get(node)||'')+padding));
 const widths=[preferred(el('mode'),mode),preferred(el('pageStatus'),page),source,output];
 const total=widths.reduce((sum,value)=>sum+value,0);
 let fitted;
 if(total>width){
  fitted=widths.map(value=>Math.max(1,Math.floor(value*width/total)));
 }else{
  const sourceSpare=Math.floor((width-total)*source_share);
  fitted=[Math.floor(widths[0]),Math.floor(widths[1]),source+sourceSpare,output];
 }
 fitted[3]=width-fitted[0]-fitted[1]-fitted[2];
 const columns=fitted.map(value=>value+'px').join(' ');
 if(statusFooter.style.gridTemplateColumns===columns)return false;
 statusFooter.style.gridTemplateColumns=columns;
 return true;
}
function fittedStatusText(node){
 const text=statusPathText.get(node);
 if(!text)return '';
 const container=node.id==='status'||node.id==='error'?node.parentElement:node;
 const style=getComputedStyle(container);
 const available=container.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);
 if(available<=0)return text;
 const font=getComputedStyle(node);
 statusMeasure.font=[font.fontStyle,font.fontWeight,font.fontSize,font.fontFamily].join(' ');
 const fits=value=>statusMeasure.measureText(value).width<=available;
 let visible=text;
 if(!fits(text)){
  const characters=Array.from(text);
  const clip=count=>{
   const head=Math.ceil(count/2),tail=count-head;
   return characters.slice(0,head).join('')+'…'+(tail?characters.slice(-tail).join(''):'');
  };
  let lower=0,upper=characters.length-1;
  while(lower<upper){
   const middle=Math.ceil((lower+upper)/2);
   if(fits(clip(middle)))lower=middle;
   else upper=middle-1;
  }
  visible=clip(lower);
 }
 return visible;
}
function fitStatusFields(resize=true){
 const checkColumns=resize||pendingStatusPaths.has(el('mode'))||pendingStatusPaths.has(el('pageStatus'));
 const changed=checkColumns&&updateStatusColumns();
 const nodes=resize||changed?statusPathText.keys():pendingStatusPaths;
 // Read all widths before changing any text to avoid a layout per field.
 const updates=[];
 for(const node of nodes){
  const text=fittedStatusText(node);
  if(node.textContent!==text)updates.push([node,text]);
 }
 pendingStatusPaths.clear();
 for(const [node,text] of updates)node.textContent=text;
}
function presentStatusPath(node,text,tip=text){
 if(node.title!==tip)node.title=tip;
 if(statusPathText.get(node)===text)return;
 statusPathText.set(node,text);
 if(text)node.setAttribute('aria-label',text);
 else node.removeAttribute('aria-label');
 if(!pendingStatusPaths.size)queueMicrotask(()=>fitStatusFields(false));
 pendingStatusPaths.add(node);
}
const statusWidthObserver=new ResizeObserver(()=>fitStatusFields());
statusWidthObserver.observe(statusFooter);

function presentPlaybackControls(state,pageVersion){
 const play=el('play'),icon=play.querySelector('use');
 const href=state.playing?'#icon-pause':'#icon-play',label=uiText(state.playing?'Playing':'Paused');
 if(icon.getAttribute('href')!==href)icon.setAttribute('href',href);
 if(play.getAttribute('aria-label')!==label)play.setAttribute('aria-label',label);
 const total=String(state.total||1),disabled=!state.total;
 if(el('total').textContent!==total)el('total').textContent=total;
 if(pageSlider.max!==total)pageSlider.max=total;
 presentPlaybackPage(state,pageVersion);
 for(const id of ['previous','next','page','play','slider','menu_last','menu_next','contextPrevious','contextNext']){
  const control=el(id);
  if(control&&control.disabled!==disabled)control.disabled=disabled;
 }
}

function presentPlaybackPage(state,pageVersion){
 // Manual navigation can show its target while a frame loads. During
 // automatic playback, keep the controls on the last displayed frame.
 if(state.automatic_page&&(state.revision!==revision||state.presented_page!==state.page))return;
 const page=String(state.page);
 if(!pageCommandsPending&&pageEditVersion===pageVersion){
  if(pageSliderPointer===null&&pageSlider.value!==page)pageSlider.value=page;
  if(!pageEdited&&el('page').value!==page)el('page').value=page;
 }
}

let statusTimer, updatingStatus=false, statusRequested=false, displaySeconds, canvasRetry=null;
function wakePlaybackStatus(){
 if(updatingStatus){statusRequested=true;return}
 clearTimeout(statusTimer);
 statusTimer=setTimeout(update,0);
}
async function update(){
 updatingStatus=true;
 let delay=0,waitingForPage=false;
 const pageVersion=pageEditVersion,navigation=navigationVersion;
 try{
 if(document.hidden)return;
 if(canvasPaint?.restoring){
  await waitForCanvasPaint();
  if(document.hidden||navigation!==navigationVersion)return;
 }
 if(submittingSave){delay=32;return}
 const stateHeaders={...headers,'X-Presented':String(revision),'X-Wait-Frame':'1'};
 // The DOM handoff permits prefetch. Only a completed rendering opportunity
 // counts towards playback FPS. Report its age to exclude download latency.
 if(displayVideo)stateHeaders['X-Viewer-Paint']=paintedRevision+','+(performance.now()-paintedAt)/1000;
 if(playing&&!canvasRetry)stateHeaders['X-Viewer-Frame']='1';
 if(displaySeconds!==undefined)stateHeaders['X-Display-Seconds']=String(displaySeconds);
 const response=await fetch('/state',{headers:stateHeaders});
 if(!response.ok)throw Error(response.statusText);
 displaySeconds=undefined;
 const bundled=response.headers.get('X-Viewer-State');
 const s=bundled?JSON.parse(bundled):await response.json();
 if(navigation!==navigationVersion){
  if(bundled)await response.body?.cancel();
  return;
 }
 playing=s.playing;pageCount=s.total;waitingForPage=s.waiting;
 if(startupControlsPending&&!s.startup_pending){
  startupControlsPending=false;
  if(s.startup_controls&&el('inputMode').selectedIndex===initial.choice_input_mode
      &&el('video_mode').checked===initial.video_mode){
   presentLoadedInput(s.startup_controls.choice_input_mode,s.startup_controls.video_mode);
  }
 }
 const about=el('about');
 if(s.available_update && s.available_update!==announcedUpdate && el('releasesLink')
     && el('languageChoices').childElementCount){
  if(about.open){
   announcedUpdate=s.available_update;
   presentUpdateNotice();
  }else if(!document.querySelector('dialog[open]')){
   announcedUpdate=s.available_update;
   presentUpdateNotice();
   if(window.confirm(el('updateNotice').textContent+'\n\n'+uiText('Get new version')+'?')){
    el('releasesLink').click();
   }
  }
 }
 const video=s.mode==='Video';
 if(video!==displayVideo){
  displayVideo=video;
  if(inputs.has('move_file')){syncControls();scheduleCachePolicy(true)}
 }
 if(s.revision>0&&!cachePolicySourceSeen&&inputs.has('cache_save_format')){
  cachePolicySourceSeen=true;
  scheduleCachePolicy(true);
 }
 if(followSystemScale!==s.follow_system_scale){followSystemScale=s.follow_system_scale;applyDisplayScale()}
 const received=performance.now();
 if(inputs.has('interval')){
  appliedManualInterval=s.manual_interval;
  intervalText=s.interval_text;
  if(!intervalEdited){
   manualInterval=appliedManualInterval;
   if(document.activeElement!==el('interval')&&el('interval').value!==intervalText)el('interval').value=intervalText;
  }
 }
  presentPlaybackControls(s,pageVersion);
  // A long-poll timeout can repeat a superseded publication while the
  // requested page is still rendering. Leave the old canvas in place.
  if(s.waiting && s.presented_page!==s.page && s.revision!==revision){
   if(bundled)await response.body?.cancel();
   delay=1;
   return;
  }
  if(s.revision!==revision && s.revision!==failedRevision){
   if(canvasRetry?.revision===s.revision&&received<canvasRetry.at){
    delay=canvasRetry.at-received;
    return;
   }
   if(drag)cancelCanvasDrag();
   publishingCanvas=true;
   const displayStarted=performance.now();
   try{
    canvasPublication=publishCanvas(s,bundled?response:null);
    await canvasPublication;
    if(navigation!==navigationVersion)return;
    if(s.automatic_page)presentPlaybackPage(s,pageVersion);
    canvasRetry=null;
    if(revision===s.revision && s.awaiting_presentation){
     displaySeconds=(performance.now()-displayStarted)/1000;
     wakePlaybackStatus();
    }
   }catch(error){
    if(navigation!==navigationVersion||error.status===404)return;
    if(canRetryCanvasTransfer(error)){
     delay=canvasRetryDelay;
     canvasRetry={revision:s.revision,at:performance.now()+delay};
     return;
    }
    failedRevision=s.revision;
    await command('display-failed',{revision:failedRevision});
    return;
   }finally{
    publishingCanvas=false;
    canvasPublication=null;
    queueTileRefresh();
   }
  }
 if(!drag && (revision===s.revision || failedRevision===s.revision)){
  fitViewer(s);
  const [mode,tip]=s.status_fields[0];
  modeText=mode;
  modeDetail=tip.startsWith(mode+'\n')?tip.slice(mode.length+1):'';
  showModeText(hoverPoint?modeStatusText:modeText);
  presentStatusPath(el('pageStatus'),...s.status_fields[1]);
  presentStatusPath(el('status'),...s.status_fields[2]);
 }
 delay=s.waiting?1:s.awaiting_presentation?16:Math.max(0,Math.min(100,s.wait*1000-(performance.now()-received)));
 }catch(error){presentStatusPath(el('status'),error.message);delay=160}finally{
  updatingStatus=false;
  // A freshly committed canvas can acknowledge immediately. Repeated zero
  // timers are clamped by browsers and cost part of every playback interval.
  if(statusRequested&&!document.hidden)queueMicrotask(update);
  else statusTimer=setTimeout(update,document.hidden?900:(playing||waitingForPage)?delay:160);
  statusRequested=false;
 }
}
document.addEventListener('visibilitychange',()=>{
 if(!document.hidden)wakePlaybackStatus();
});
