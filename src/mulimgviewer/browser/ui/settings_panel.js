'use strict';

function values(){
 const result={};for(const [name,{input,original}] of inputs){
 result[name]=typeof original==='boolean'?input.checked:Array.isArray(original)?[1,3,5].map(i=>parseInt(input.value.slice(i,i+2),16)).concat(Number(input.dataset.alpha??original[3]??255)):typeof original==='number'?Number(input.value):input.value;
 }result.interval=manualInterval;return result;
}
function setValues(options){if('interval' in options){manualInterval=appliedManualInterval=options.interval;intervalEdited=false;++intervalEditVersion}for(const [name,{input,original}] of inputs){
 if(!(name in options))continue;const v=options[name];
 if(name in cacheEditVersions){++cacheEditVersions[name];presentCacheField(name,null)}
 if(name in canvasSettingEdits)++canvasSettingEdits[name];
 if(typeof original==='boolean')input.checked=v;
 else if(Array.isArray(original)){
  input.value='#'+v.slice(0,3).map(c=>c.toString(16).padStart(2,'0')).join('');
  input.dataset.alpha=String(v[3]??255);
 }
 else input.value=v;
 if(name==='power_mode')appliedPowerMode=input.value;
 }syncControls();
}
function syncControls(){
 for(const [name,field] of inputs){
  if(field.input.tagName==='SELECT'&&name!=='choice_input_mode'&&name!=='power_mode')presentChoiceHint(field);
 }
 const controls={save_format:el('save_format').selectedIndex,pdf_compression:el('pdf_compression').selectedIndex,
  video_mode:el('video_mode').checked,loaded_video:displayVideo};
 for(const [name,alternatives] of Object.entries(saveControlConditions)){
  el(name).disabled=!alternatives.some(condition=>Object.entries(condition).every(([key,value])=>controls[key]===value));
 }
 el('save_quality_value').textContent=el('save_quality').value;
 scheduleCachePolicy();
 for(const id of ['title_down_up','title_show_parent','title_show_name','title_show_suffix','title_show_prefix','title_position','title_exif','title_show_rename','title_rename_text'])el(id).disabled=el('title_auto').checked;
 const direction=uiText(el('title_down_up').checked?'Above':'Below');
 el('titleDirection').textContent=direction;
 el('title_down_up').setAttribute('aria-label',direction);
}
function presentChoiceHint({input,hint}){
 const text=[input.selectedOptions[0]?.text,hint&&uiText(hint)].filter(Boolean).join('\n');
 if(input.title!==text)input.title=text;
}
el('fields').addEventListener('input',syncControls);
el('fields').addEventListener('change',syncControls);
el('fields').addEventListener('wheel',event=>{
 if(!event.target.closest('select')||event.ctrlKey||event.metaKey)return;
 const sidebar=el('settingsSidebar');
 const unit=event.deltaMode===1?parseFloat(getComputedStyle(sidebar).fontSize):
            event.deltaMode===2?sidebar.clientHeight:1;
 sidebar.scrollBy(0,event.deltaY*unit);
 event.preventDefault();
},{passive:false});

let cachePolicyFields=[],cachePolicyTimer,cachePolicyKey='',cachePolicyVersion=0,cachePolicyResult=null;
let cachePolicySourceSeen=false,presentedCachePolicy=null;
function scheduleCachePolicy(force=false){
 const all=values(),settings=Object.fromEntries(cachePolicyFields.map(key=>[key,all[key]]));
 const key=JSON.stringify(settings);
 if(!force&&key===cachePolicyKey){
  if(cachePolicyResult)presentCachePolicy(cachePolicyResult);
  return;
 }
 cachePolicyKey=key;
 cachePolicyResult=null;
 const version=++cachePolicyVersion;
 clearTimeout(cachePolicyTimer);
 cachePolicyTimer=setTimeout(()=>readCachePolicy(settings,version),75);
}
async function readCachePolicy(settings,version){
 if(version!==cachePolicyVersion)return;
 try{
  const result=await request('/command',{action:'cache-policy',settings});
  if(version===cachePolicyVersion){
   cachePolicyResult=result;
   presentCachePolicy(result);
  }
 }catch(error){
  if(version!==cachePolicyVersion)return;
  el('cache_format_result').textContent=uiText(error.message);
  if(isTransientReadError(error)){
   cachePolicyTimer=setTimeout(()=>readCachePolicy(settings,version),500);
  }else cachePolicyKey='';
 }
}
function presentCachePolicy(policy){
 const jpg=policy.format===0,pngLabel=uiText(policy.png_label);
 el('cache_quality_fields').hidden=!jpg;
 el('cache_png_fields').hidden=jpg;
 el('cache_jpg_quality_row').hidden=!policy.jpg_slider;
 el('cache_png_compression').hidden=!policy.png_choice;
 el('cache_jpg_quality').setAttribute('aria-label',uiText('Cache JPG quality'));
 el('cache_png_compression').setAttribute('aria-label',uiText('Cache PNG compression'));
 el('cache_quality_value').textContent=policy.jpg_quality;
 for(const [id,independent,caption,effective] of [
  ['cache_quality_follow_save',policy.jpg_independent,'Use saved JPG quality',policy.jpg_quality],
  ['cache_png_compression_follow_save',policy.png_independent,'Use saved PNG compression',pngLabel]
 ]){
  const label=independent||policy.auto?uiText(caption):uiText('Using export value: {value}').replace('{value}',effective);
  el(id+'Caption').textContent=label;
  el(id).setAttribute('aria-label',label);
 }
 const formatLabel=uiText(policy.format_label)+(!jpg||!policy.jpg_independent?' · '+(jpg?policy.jpg_quality:pngLabel):'');
 const status=el('cache_format_result');
 status.hidden=!policy.auto;
 status.textContent=uiText(policy.applied?'In use: {value}':'After refresh: {value}').replace('{value}',formatLabel);
 status.title=policy.free_bytes===null?'':uiText('Estimated cache: {size} MiB. Free on drive: {free} MiB.')
  .replace('{size}',Math.round(policy.estimated_bytes/2**20)).replace('{free}',Math.round(policy.free_bytes/2**20));
 if(policy!==presentedCachePolicy){
  presentedCachePolicy=policy;
  scheduleAutomaticSidebarWidth();
 }
}

const formText=[];
function formControl(node, fieldMap){
 const {kind,name,label,children}=node;
 const entry=fieldMap.get(name);
 if(entry){
  const input=name==='choice_input_mode'?el('inputMode'):document.createElement(kind==='choice'?'select':'input');
  if(kind==='choice')entry.choices.forEach((choice,i)=>input.add(
   name==='customfunc_choice'?algorithmOption(choice,i):new Option(choice,i+Number(name==='power_mode'))
  ));
  else if(kind==='slider'){input.type='range';input.min=node.minimum;input.max=node.maximum}
  else input.type=kind==='checkbox'?'checkbox':kind==='colour'?'color':'text';
  if(name!=='choice_input_mode')input.id=name;
  // Toolbar fields need not use their configuration key as their DOM id.
  input.addEventListener('input',scheduleDraft);
  input.title=entry.hint;input.setAttribute('aria-label',label||entry.label);
  formText.push([input,entry.hint,label||entry.label]);
  inputs.set(name,{input,original:entry.value,hint:entry.hint});initial[name]=entry.value;defaults[name]=entry.default;
  if(kind==='checkbox'&&label){
   const wrap=document.createElement('label');
   if(name==='title_down_up'){
    const caption=document.createElement('span');
    caption.id='titleDirection';caption.textContent=label;wrap.append(input,caption);
   }else if(['cache_quality_follow_save','cache_png_compression_follow_save'].includes(name)){
    const caption=document.createElement('span');
    caption.id=name+'Caption';caption.textContent=label;wrap.append(input,caption);
   }else wrap.append(input,document.createTextNode(label));
   return wrap;
  }
  return input;
 }
 if(kind==='label'){
  const text=document.createElement('span');
  text.id=name;text.textContent=label;
  if(node.hint)formText.push([text,node.hint,label]);
  return text;
 }
 if(kind==='button'){
  const button=document.createElement('button');
  button.id=name;button.textContent=label;
  if(node.hint)formText.push([button,node.hint,label]);
  return button;
 }
 if(kind==='text'){
  const input=document.createElement('input');
  input.id=name;
  formText.push([input,node.hint,label||'Add function (Enter)']);
  return input;
 }
 const container=document.createElement('div');container.className='form-stack';
 if(['cache_quality_fields','cache_png_fields','cache_jpg_quality_row'].includes(name)){container.id=name;container.hidden=true}
 if(node.columns){
  container.className='form-grid';
  container.dataset.columns=node.columns;
  container.style.gridTemplateColumns='repeat('+node.columns+',minmax(0,1fr))';
 }
 if(node.horizontal)container.className='form-row';
 for(const child of children)container.append(formControl(child,fieldMap));
 // Associate captions in the form with their controls, including sliders in nested rows.
 for(const caption of container.querySelectorAll(':scope > span')){
  const next=caption.nextElementSibling;
  const input=next?.matches('input,select')?next:next?.querySelector('input,select');
  if(input && !input.closest('label'))input.setAttribute('aria-labelledby',caption.id);
 }
 return container;
}

function buildSettingsForm(schema,panes) {
 const fieldMap=new Map(schema.map(f=>[f.name,f]));
 formControl({kind:'choice',name:'choice_input_mode'},fieldMap);
 for(const pane of panes){
  const group=document.createElement('details'),title=document.createElement('summary');
  group.dataset.section=pane.name;title.textContent=pane.title;
  group.append(title,formControl(pane.content,fieldMap));el('fields').append(group);
 }
}

function bindStagedViewControls(controls) {
 for(const [id,{uncheck}] of Object.entries(controls)){
  el(id).addEventListener('change',()=>{
   if(uncheck&&el(id).checked)el(uncheck).checked=false;
   scheduleDraft();
  });
 }
}

function algorithmOption(name,index){
 const option=new Option(name,index);
 option.dataset.algorithm=name;
 return option;
}

function bindAlgorithms() {
 el('addfunc').onkeydown=async e=>{
  if(!isSubmitKey(e))return;
  e.preventDefault();
  const path=e.target.value.trim();
  if(path)await plugins({action:'add',path});
 };
 el('delfunc').onclick=()=>run(async()=>{
  const name=el('customfunc_choice').selectedOptions[0]?.dataset.algorithm;
  if(!name){
   await showViewerMessage('No Algorithm Selected',uiText('Please select an algorithm to remove first!'));
   return;
  }
  const question=formatMessage("Are you sure you want to remove algorithm '{selected_algorithm}'?",{selected_algorithm:name});
  if(await showViewerMessage('Confirm Removal',question,'Remove'))await plugins({action:'remove',name});
 });
}

function plugins(data){
 return withConfigurationControls(()=>changeAlgorithms(data));
}
async function changeAlgorithms(data){
 const adding=data.action==='add';
 let result;
 try{
  await Promise.all([flushDraft(),controlCommands]);
  result=await request('/algorithms',data);
 }catch(error){
  await showViewerMessage(adding?'Add Failed':'Remove Failed',
   formatMessage(adding?'Failed to add algorithm: {exc}':'Failed to remove algorithm: {exc}',{exc:uiText(error.message)}));
  return null;
 }
 if(adding&&el('addfunc').value.trim()===data.path)el('addfunc').value='';
 const select=el('customfunc_choice');
 select.replaceChildren(...result.names.map(algorithmOption));
 select.selectedIndex=result.selection;
 presentChoiceHint(inputs.get('customfunc_choice'));
 scheduleDraft();
 wakePlaybackStatus();
 const message=adding
  ? formatMessage("Algorithm '{algorithm_name}' added successfully!",{algorithm_name:result.names[result.selection]})
  : formatMessage("Algorithm '{selected_algorithm}' removed successfully!",{selected_algorithm:data.name});
 await showViewerMessage(adding?'Add Success':'Remove Success',message);
 return result;
}

function sectionValues(){
 return Object.fromEntries(Array.from(el('fields').querySelectorAll('details[data-section]'),g=>[g.dataset.section,!g.open]));
}
function restoreSections(sections){
 for(const g of el('fields').querySelectorAll('details[data-section]'))if(sections && g.dataset.section in sections)g.open=!sections[g.dataset.section];
}
function settingsLayout(){
 return {settings_sections:sectionValues(),sidebar_width:sidebarPreferredWidth};
}
const sidebarSash=el('sidebarSash'),settingsSidebar=el('settingsSidebar');
let sidebarDrag=null,sidebarPreferredWidth=null,sidebarKeyboardStep=0,sidebarResize=null;
let sidebarLayoutPending=0;
function sidebarBounds(){
 const available=Math.max(1,sidebarSash.parentElement.clientWidth-6);
 const half=Math.max(1,Math.floor(available/2));
 const minimum=Math.min(160,half);
 const maximum=Math.min(32767,Math.max(minimum,available-Math.min(120,half)));
 return {available,minimum,maximum};
}
function sidebarSize(value){
 const {minimum,maximum}=sidebarBounds();
 return Math.max(minimum,Math.min(maximum,Math.round(value)));
}
function setSidebarWidth(width){
 sidebarPreferredWidth=width;
 renderSidebarWidth(width);
}
function automaticSidebarWidth(){
 const {minimum,maximum,window_share,padding}=sidebarResize.automatic;
 const bounds=sidebarBounds();
 // Measure the form's intrinsic width independently of the current grid track.
 const probe=settingsSidebar.cloneNode(true);
 probe.removeAttribute('id');
 probe.classList.add('settings-width-probe');
 probe.inert=true;
 document.body.append(probe);
 const content=probe.offsetWidth;
 probe.remove();
 const preferred=Math.max(minimum,content+padding);
 return Math.min(bounds.maximum,Math.max(bounds.minimum,
  Math.min(preferred,maximum,Math.floor(bounds.available*window_share))));
}
function renderSidebarWidth(width){
 if(width===null){
  if(settingsSidebar.hidden)return;
  width=automaticSidebarWidth();
 }
 sidebarSash.parentElement.style.setProperty('--sidebar-width',width+'px');
 updateSidebarAria();
}
function scheduleAutomaticSidebarWidth(){
 if(!sidebarResize||sidebarLayoutPending||sidebarPreferredWidth!==null||sidebarDrag||settingsSidebar.hidden)return;
 sidebarLayoutPending=requestAnimationFrame(()=>{
  sidebarLayoutPending=0;
  if(sidebarPreferredWidth===null&&!sidebarDrag)renderSidebarWidth(null);
 });
}
function updateSidebarAria(){
 const {minimum,maximum}=sidebarBounds();
 sidebarSash.setAttribute('aria-valuemin',minimum);
 sidebarSash.setAttribute('aria-valuemax',maximum);
 sidebarSash.setAttribute('aria-valuenow',sidebarSize(settingsSidebar.offsetWidth));
}
function saveSidebarWidth(width){
 if(sidebarPreferredWidth===width)return;
 setSidebarWidth(width);
 scheduleDraft();
}
sidebarSash.onpointerdown=event=>{
 if(event.button!==0)return;
 sidebarDrag={pointerId:event.pointerId,x:event.clientX,width:settingsSidebar.offsetWidth};
 sidebarSash.setPointerCapture(event.pointerId);
};
sidebarSash.onpointermove=event=>{
 if(sidebarDrag?.pointerId===event.pointerId)renderSidebarWidth(sidebarSize(sidebarDrag.width+sidebarDrag.x-event.clientX));
};
sidebarSash.onpointerup=event=>{
 if(sidebarDrag?.pointerId!==event.pointerId)return;
 const {x,width}=sidebarDrag;
 sidebarDrag=null;
 if(x===event.clientX)renderSidebarWidth(sidebarPreferredWidth);
 else saveSidebarWidth(sidebarSize(width+x-event.clientX));
};
function cancelSidebarDrag(event){
 if(sidebarDrag?.pointerId!==event.pointerId)return;
 sidebarDrag=null;
 renderSidebarWidth(sidebarPreferredWidth);
}
sidebarSash.onpointercancel=sidebarSash.onlostpointercapture=cancelSidebarDrag;
sidebarSash.ondblclick=()=>saveSidebarWidth(null);
function resizeSidebarFromKey(key){
 if(!sidebarResize?.keys.includes(key)||!sidebarSash.offsetWidth)return false;
 const delta=key==='LEFT'?sidebarKeyboardStep:-sidebarKeyboardStep;
 saveSidebarWidth(key==='HOME'?null:sidebarSize(settingsSidebar.offsetWidth+delta));
 return true;
}
let previousSidebarSpace=0;
new ResizeObserver(([entry])=>{
 const width=entry.contentRect.width;
 if(width===previousSidebarSpace)return;
 previousSidebarSpace=width;
 updateSidebarAria();
 scheduleAutomaticSidebarWidth();
}).observe(sidebarSash.parentElement);
function presentSectionHint(group){
 const title=group.querySelector('summary');
 title.title=uiText(group.open?'Collapse':'Expand')+' '+title.textContent;
}
function stageSectionLayout(){
 if(!prefs.settings_sections)return;
 const sections=sectionValues();
 if(Object.keys(sections).every(k=>sections[k]===prefs.settings_sections[k]))return;
 prefs.settings_sections=sections;
 scheduleDraft();
}
el('fields').addEventListener('toggle',event=>{
 if(!event.target.matches('details[data-section]'))return;
 presentSectionHint(event.target);
 scheduleAutomaticSidebarWidth();
 stageSectionLayout();
},true);

for(const id of ['expand','collapse'])el(id).onclick=()=>{
 document.querySelectorAll('aside details').forEach(d=>d.open=id==='expand');
 stageSectionLayout();
};
