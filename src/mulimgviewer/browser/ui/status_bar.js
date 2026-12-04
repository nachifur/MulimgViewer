'use strict';

const statusPathText=new Map();
const statusMeasure=document.createElement('canvas').getContext('2d');
const statusFooter=el('status').closest('footer');
let statusWidthPolicy;

function statusTextWidth(node,text){
 const font=getComputedStyle(node);
 statusMeasure.font=[font.fontStyle,font.fontWeight,font.fontSize,font.fontFamily].join(' ');
 return statusMeasure.measureText(text).width;
}

function fitStatusFields(){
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
 if(statusFooter.style.gridTemplateColumns!==columns)statusFooter.style.gridTemplateColumns=columns;
 statusPathText.forEach((_,node)=>fitStatusPath(node));
}
function fitStatusPath(node){
 const text=statusPathText.get(node);
 if(text===undefined)return;
 const container=node.id==='status'||node.id==='error'?node.parentElement:node;
 const style=getComputedStyle(container);
 const available=container.clientWidth-parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);
 if(available<=0){
  if(node.textContent!==text)node.textContent=text;
  return;
 }
 const font=getComputedStyle(node);
 statusMeasure.font=[font.fontStyle,font.fontWeight,font.fontSize,font.fontFamily].join(' ');
 const fits=value=>statusMeasure.measureText(value).width<=available;
 let visible=text;
 if(text&&!fits(text)){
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
 if(node.textContent!==visible)node.textContent=visible;
}
function presentStatusPath(node,text,tip=text){
 if(node.title!==tip)node.title=tip;
 if(statusPathText.get(node)===text)return;
 statusPathText.set(node,text);
 if(text)node.setAttribute('aria-label',text);
 else node.removeAttribute('aria-label');
 if(!text)node.textContent='';
 if(statusWidthPolicy&&(node.id==='mode'||node.id==='pageStatus'))fitStatusFields();
 else if(text)fitStatusPath(node);
}
const statusWidthObserver=new ResizeObserver(fitStatusFields);
statusWidthObserver.observe(statusFooter);

let statusTimer, updatingStatus=false, statusRequested=false, displaySeconds, canvasRetry=null;
function wakePlaybackStatus(){
 if(updatingStatus){statusRequested=true;return}
 clearTimeout(statusTimer);
 statusTimer=setTimeout(update,0);
}
async function update(){
 updatingStatus=true;
 let delay=0,waitingForPage=false;
 const pageVersion=pageEditVersion;
 try{
 if(document.hidden)return;
 if(submittingSave){delay=32;return}
 const stateHeaders={...headers,'X-Presented':String(revision),'X-Wait-Frame':'1'};
 if(displaySeconds!==undefined)stateHeaders['X-Display-Seconds']=String(displaySeconds);
 const response=await fetch('/state',{headers:stateHeaders});
 if(!response.ok)throw Error(response.statusText);
 displaySeconds=undefined;
 const s=await response.json();playing=s.playing;pageCount=s.total;waitingForPage=s.waiting;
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
   showAbout();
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
 el('play').querySelector('use').setAttribute('href',s.playing?'#icon-pause':'#icon-play');el('play').setAttribute('aria-label',uiText(s.playing?'Playing':'Paused'));el('total').textContent=s.total||1;el('slider').max=s.total||1;
 if(!pageCommandsPending&&pageEditVersion===pageVersion&&pageSliderPointer===null)pageSlider.value=s.page;
 for(const id of ['previous','next','page','play','slider','menu_last','menu_next','contextPrevious','contextNext']){
  if(el(id))el(id).disabled=!s.total;
 }
 if(!pageCommandsPending&&pageEditVersion===pageVersion&&!pageEdited&&el('page').value!==String(s.page))el('page').value=s.page;
  if(s.revision!==revision && s.revision!==failedRevision){
   if(canvasRetry?.revision===s.revision&&received<canvasRetry.at){
    delay=canvasRetry.at-received;
    return;
   }
   if(drag)cancelCanvasDrag();
   publishingCanvas=true;
   const displayStarted=performance.now();
   try{
    canvasPublication=publishCanvas(s);
    await canvasPublication;
    canvasRetry=null;
    if(revision===s.revision && s.awaiting_presentation){
     displaySeconds=(performance.now()-displayStarted)/1000;
     wakePlaybackStatus();
    }
   }catch(error){
    if(error.status===404)return;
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
