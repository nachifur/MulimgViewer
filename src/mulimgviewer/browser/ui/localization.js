'use strict';

function uiText(key){return messages[key]||key}

function formatMessage(key,values){
 return Object.entries(values).reduce((text,[name,value])=>text.replace('{'+name+'}',()=>String(value)),uiText(key));
}

const originals=new WeakMap();
const localizedAttributes=Array.from(document.querySelectorAll('nav [aria-label],nav [title],aside [title],#catalog [aria-label],#catalog [title],#sources [title],#picker [aria-label],#picker [title],#about [title],#aboutInfo,#stage,#canvas,#tileLayer')).flatMap(node=>
 ['aria-label','title','alt'].filter(name=>node.hasAttribute(name)&&!(node.id==='save'&&name==='title')
  &&!(node.id==='play'&&name==='aria-label')).map(name=>[node,name,node.getAttribute(name)]));
function presentShortcutHelp(hints){
 for(const id of ['previous','next','apply','play','auto_save_all'])el(id).title=hints[id];
 saveShortcutHelp=hints;
 updateSaveTooltip();
 el('settingsApplyHint').textContent=hints.settingsApplyHint;
}
async function applyPreferences(data,options){
 let info;
 try{info=await request('/preferences',data)}
 catch(error){
  if(!isTransientReadError(error))throw error;
  info=await readWithRetry(()=>request('/preferences',{verify:data}));
  presentPreferences(info,options);
  if(!info.matches)throw error;
  return;
 }
 presentPreferences(info,options);
}
function presentPreferences(info,{restoreLayout=false}={}){
 prefs=info;
 presentShortcutHelp(prefs.shortcut_help);
 if(restoreLayout){
  restoreSections(prefs.settings_sections);
  setSidebarWidth(prefs.sidebar_width??null);
 }
 for(const [name,{label,shortcut}] of Object.entries(prefs.edit_menu)){
  const button=el(name),caption=button.querySelector('.menu-caption');
  caption.textContent=messages[label]||label;
  originals.set(caption.firstChild,label);
  let key=button.querySelector('kbd');
  if(!key){key=document.createElement('kbd');button.append(key)}
  key.textContent=shortcut;
 }
 syncShortcutLabels();
 el('preferences_button').disabled=false;
}
let languageWrites=Promise.resolve();
function language(code){
 const result=languageWrites.then(()=>applyLanguage(code));
 languageWrites=result.catch(()=>{
  for(const radio of el('languageChoices').querySelectorAll('input'))radio.checked=radio.value===currentLanguage;
 });
 return result;
}
async function applyLanguage(code){
 if(code)await persistPendingDraft();
 let info;
 try{info=await request('/language',code?{code}:{})}
 catch(error){
  if(!isTransientReadError(error))throw error;
  info=await readWithRetry(()=>request('/language',{}));
  await presentLanguage(info);
  if(code&&info.code!==code)throw error;
  return;
 }
 await presentLanguage(info);
}
async function presentLanguage(info){
 messages=info.messages;document.documentElement.lang=info.code.replace('_','-');
 el('documentationLink').href=info.manual;
 currentLanguage=info.code;
 cacheErrorTemplates=info.cache_error_templates;
 canvasMenuLabels=info.canvas_menu;
 imageMenu.setAttribute('aria-label',canvasMenuLabels.image);
 for(const button of imageMenu.querySelectorAll('[data-canvas-menu]')){
  button.textContent=canvasMenuLabels[button.dataset.canvasMenu];
 }
 for(const [node,name,key] of localizedAttributes){
  // The canvas swaps its decoded image into the document on publication.
  const target=node.id==='canvas'?el('canvas'):node;
  target.setAttribute(name,uiText(key));
 }
 for(const [node,hint,label] of formText){
  if(hint&&node.id!=='power_mode')node.title=uiText(hint);
  if(label)node.setAttribute('aria-label',uiText(label));
 }
 for(const [name,label] of Object.entries(info.control_names)){
  inputs.get(name).input.setAttribute('aria-label',label);
 }
 el('play').setAttribute('aria-label',uiText(playing?'Playing':'Paused'));
 el('empty').textContent=uiText('Image show area');
 el('empty').title=uiText('Open an image or video input to begin.');
 const sashLabel=uiText('Drag to resize settings; double-click to restore automatic width.');
 el('sidebarSash').setAttribute('aria-label',sashLabel);
 el('sidebarSash').title=sashLabel+'\n'+sidebarResize.hint;
 if(!el('languageChoices').childElementCount){
  const heading=el('languageMenu').querySelector('summary');
  for(const [key,label] of Object.entries(info.languages)){
   const item=document.createElement('label'),radio=document.createElement('input');
   radio.type='radio';radio.name='guiLanguage';radio.value=key;
   radio.onclick=()=>{
    closeMenusExcept(null);
    heading.focus();
    run(()=>language(key));
   };
   item.append(radio,document.createTextNode(label));el('languageChoices').append(item);
  }
 }
 for(const radio of el('languageChoices').querySelectorAll('input'))radio.checked=radio.value===currentLanguage;
 for(const node of document.querySelectorAll('button,.menu-caption,summary,label,h2,option,.form-grid span,.form-stack > span,#about dt,#about dd,#about a,aside small')){
 if(node.closest('#languageChoices,#entries,#imageActions,#pickerSort,#customfunc_choice option,#title_font option'))continue;
 for(const child of node.childNodes){if(child.nodeType!==3)continue;
 if(!originals.has(child))originals.set(child,child.textContent);
 const en=originals.get(child);child.textContent=messages[en]||messages[en.trim()]||messages[en.trim().replaceAll(' & ',' && ')]||en}
 }
 for(const option of el('pickerSort').options){
  const [field,order]=option.value.split('-');
  option.textContent=uiText(field==='name'?'Name':'Last modified')+(order==='asc'?' ↑':' ↓');
 }
 syncControls();
 for(const group of el('fields').querySelectorAll('details[data-section]'))presentSectionHint(group);
 presentManualSources();
 el('pathHint').title=uiText('Ctrl+Enter applies. Esc cancels.');
 el('load').title=uiText('Apply the list and return (Ctrl+Enter).');
 el('indexSearch').placeholder=uiText('Name, path, page:12 or id:25');
 presentUpdateNotice();
 presentShortcutHelp(info.shortcut_help);
 scheduleAutomaticSidebarWidth();
 for(const id of Object.keys(cacheEditVersions))presentCacheField(id,el(id).dataset.invalidCacheEffective??null);
 if(indexRows&&indexDialog.open){
  refreshIndexLabels();
  await run(async()=>{await catalog(false,null,true);if(indexMatches.length)showIndexMatch()},'indexStatus');
 }
 stopExportWatch();
 watchExport();
}
