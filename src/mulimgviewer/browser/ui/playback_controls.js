'use strict';

let manualInterval='1',appliedManualInterval='1',intervalText='1',intervalEdited=false,intervalEditVersion=0;
let appliedPowerMode;
let pendingIntervalVersion=null;

const cacheEditVersions={cache_frames:0,cache_multiplier:0};
let cacheErrorTemplates={};
async function submitInterval(action){
 const committing=action==='interval';
 if(committing&&!intervalEdited){
  el('interval').value=intervalText;
  wakePlaybackStatus();
  return;
 }
 const version=intervalEditVersion;
 if(committing&&pendingIntervalVersion===version)return;
 if(committing)pendingIntervalVersion=version;
 try{
  const result=await command(action,intervalEdited?{interval:manualInterval}:{});
  presentInterval(result,version);
 }catch(error){
  if(committing&&version===intervalEditVersion){
   intervalEdited=false;
   manualInterval=appliedManualInterval;
   el('interval').value=intervalText;
   scheduleDraft();
  }
  throw error;
 }finally{
  if(committing&&pendingIntervalVersion===version)pendingIntervalVersion=null;
 }
}
function presentInterval(result,version){
 if(intervalEditVersion===version&&result?.manual_interval){
  intervalEdited=false;
  manualInterval=appliedManualInterval=result.manual_interval;
  intervalText=result.interval_text;
  el('interval').value=intervalText;
 }
}

function bindPlaybackSettings() {
 const interval=el('interval');
 interval.oninput=()=>{manualInterval=interval.value;intervalEdited=true;++intervalEditVersion};
 interval.onblur=()=>{
  if(intervalEdited)run(()=>submitInterval('interval'));
  else interval.value=intervalText;
 };
 interval.onfocus=()=>{interval.value=manualInterval};
 interval.onkeydown=event=>{
  if(isSubmitKey(event)){event.preventDefault();run(()=>submitInterval('interval'))}
 };
 for(const id of Object.keys(cacheEditVersions)){
  const field=el(id);
  field.addEventListener('input',()=>{++cacheEditVersions[id]});
  let committingOnEnter=false;
  field.onchange=()=>{
   if(!committingOnEnter)run(submitCacheSettings);
  };
  field.onkeydown=event=>{
   if(!isSubmitKey(event))return;
   event.preventDefault();
   committingOnEnter=true;
   el('apply').focus({preventScroll:true});
   committingOnEnter=false;
   run(submitCacheSettings);
  };
 }
 const power=el('power_mode');
 const tip=el('powerTip');
 power.removeAttribute('title');
 power.setAttribute('aria-describedby','powerTip');
 let tipWatch=null;
 function hideTip(){
  tipWatch?.abort();
  tipWatch=null;
  tip.hidden=true;
 }
 function positionTip(){
  const rect=power.getBoundingClientRect(),sidebar=el('settingsSidebar').getBoundingClientRect();
  if(!rect.width||!rect.height||rect.bottom<=sidebar.top||rect.top>=sidebar.bottom){
   hideTip();
   return;
  }
  tip.style.left=Math.max(0,Math.min(rect.left,innerWidth-tip.offsetWidth-4))+'px';
  tip.style.top=(rect.bottom+tip.offsetHeight+4<=innerHeight?rect.bottom+4:Math.max(0,rect.top-tip.offsetHeight-4))+'px';
 }
 async function watchTip(signal){
  let sequence=-1;
  while(!signal.aborted){
   try{
    const response=await fetch('/power-tooltip',{headers:{...headers,'X-Performance-After':String(sequence)},signal});
    if(response.status===204||(response.status>=400&&response.status<500&&![408,429].includes(response.status)))return;
    if(!response.ok)throw Error(response.statusText);
    const update=await response.json();
    if(signal.aborted)return;
    sequence=update.sequence;
    if(tip.hidden||tip.textContent!==update.text){
     tip.textContent=update.text;
     tip.hidden=false;
     positionTip();
    }
    // Let rapid allocation updates coalesce before requesting the latest sample.
    await new Promise(resolve=>setTimeout(resolve,350));
   }catch(error){
    if(signal.aborted)return;
    await new Promise(resolve=>setTimeout(resolve,500));
   }
  }
 }
 function showTip(){
  if(tipWatch || document.hidden)return;
  tipWatch=new AbortController();
  const {signal}=tipWatch;
  watchTip(signal).catch(()=>{}).finally(()=>{if(!signal.aborted)hideTip()});
 }
 power.onpointerenter=power.onfocus=showTip;
 power.onpointerleave=()=>{if(document.activeElement!==power)hideTip()};
 power.onblur=()=>{if(!power.matches(':hover'))hideTip()};
 power.onkeydown=e=>{if(e.key==='Escape')hideTip()};
 document.addEventListener('visibilitychange',hideTip);
 window.addEventListener('resize',hideTip);
 el('settingsSidebar').addEventListener('scroll',()=>{if(!tip.hidden)positionTip()},{passive:true});
 new ResizeObserver(()=>{if(!tip.hidden)positionTip()}).observe(power);
 el('video_mode').onchange=()=>run(()=>command('video-mode',{enabled:el('video_mode').checked}));
 power.onchange=()=>run(async()=>{
  const mode=power.value;
  try{
   await command('power-mode',{mode:Number(mode)});
   appliedPowerMode=mode;
  }catch(error){
   if(power.value===mode&&appliedPowerMode!==undefined){
    power.value=appliedPowerMode;
    scheduleDraft();
   }
   throw error;
  }
 });
}

const pageSlider=el('slider');
let pageSliderPointer=null;
pageSlider.addEventListener('pointerdown',event=>{
 if(event.isPrimary&&event.button===0)pageSliderPointer=event.pointerId;
});
function finishPageSliderDrag(event){
 if(event.pointerId!==pageSliderPointer)return;
 pageSliderPointer=null;
 wakePlaybackStatus();
}
for(const event of ['pointerup','pointercancel','lostpointercapture'])
 window.addEventListener(event,finishPageSliderDrag,true);
window.addEventListener('blur',()=>{
 pageSliderPointer=null;
 wakePlaybackStatus();
});
function presentRequestedPage(page,pageVersion){
 if(pageEditVersion!==pageVersion)return;
 el('page').value=String(page);
 if(pageSliderPointer===null)pageSlider.value=String(page);
}
pageSlider.oninput=()=>{
 const page=Number(pageSlider.value),pageVersion=++pageEditVersion;
 if(queuedSliderSeek){
  Object.assign(queuedSliderSeek,{page,pageVersion});
  return;
 }
 const seek=queuedSliderSeek={page,pageVersion};
 run(()=>queuePageCommand(async()=>{
  if(queuedSliderSeek===seek)queuedSliderSeek=null;
  const result=await sendCommand('seek',{page:seek.page},seek.pageVersion);
  presentRequestedPage(result.page,seek.pageVersion);
 }));
};

for(const id of ['previous','next'])el(id).onclick=()=>run(()=>command(id));
el('play').onclick=()=>run(()=>submitInterval('play'));
el('page').oninput=()=>{++pageEditVersion;pageEdited=true};
el('page').onkeydown=e=>{
 if(!isSubmitKey(e))return;
 e.preventDefault();
 run(async()=>{
  const submitted=el('page').value;
  const pending=command('seek',{page:submitted}),pageVersion=pageEditVersion;
  const {page}=await pending;
  presentRequestedPage(page,pageVersion);
 });
};
el('apply').onclick=()=>run(()=>refreshCanvas('refresh'));
async function refreshCanvas(action, extra={}){
 const submitted=values(),page=pageEdited?el('page').value:null,pageVersion=pageEditVersion;
 const settings={...submitted},intervalVersion=intervalEditVersion,edited=intervalEdited;
 if(!edited)delete settings.interval;
 const focus=document.activeElement,cacheVersions={...cacheEditVersions};
 const result=await command(action,{settings,page,interval_edited:edited,
  magnifier:el('zoomTool').getAttribute('aria-pressed')==='true',...extra});
 if(!result)return;
 if(pageEditVersion===pageVersion && result.page!==null){
  pageEdited=false;
  el('page').value=String(result.page);
 }
 const moveFocus=action==='refresh'&&displayVideo&&focus===document.activeElement&&
  el('settingsSidebar').contains(focus)&&JSON.stringify(values())===JSON.stringify(submitted);
 presentPlaybackFeedback(result,submitted,cacheVersions,intervalVersion);
 if(moveFocus)el('apply').focus();
}
async function submitCacheSettings(){
 const submitted=values(),cacheVersions={...cacheEditVersions};
 const settings=Object.fromEntries(Object.keys(cacheVersions).map(id=>[id,submitted[id]]));
 const result=await command('cache-settings',{settings});
 if(result)presentPlaybackFeedback(result,submitted,cacheVersions);
}
function presentCacheField(id,effective,fallback=''){
 const {input,hint}=inputs.get(id);
 const invalid=effective!==null;
 if(invalid)input.dataset.invalidCacheEffective=String(effective);
 else delete input.dataset.invalidCacheEffective;
 const message=invalid?(cacheErrorTemplates[id]?.replace('{effective}',String(effective))??fallback):'';
 input.setAttribute('aria-invalid',String(invalid));
 input.setCustomValidity(message);
 input.title=message||uiText(hint);
}
function presentPlaybackFeedback(result,submitted,cacheVersions,intervalVersion){
 const current=values();
 for(const [id,value] of Object.entries(result.values)){
  if(id==='interval'?intervalVersion!==intervalEditVersion:current[id]!==submitted[id])continue;
  const field=el(id);
  if(id in cacheEditVersions){
   if(cacheVersions[id]!==cacheEditVersions[id])continue;
   const invalid=result.invalid_fields.includes(id);
   presentCacheField(id,invalid?value:null,result.errors[id]);
   if(invalid)continue;
  }
  if(id==='interval'){
   intervalEdited=false;
   manualInterval=appliedManualInterval=value;
   intervalText=result.interval_text;
   field.value=intervalText;
  }else field.value=value;
 }
}
