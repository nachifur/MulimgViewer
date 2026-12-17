'use strict';

function buildMenus(menuLayout) {
 const menuIcons={file_menu:'file',edit_menu:'edit',help_menu:'help',open_menu:'folder',menu_open_sequential:'file',menu_open_auto:'grid',menu_open_manual:'folder',menu_open_filelist:'list',menu_output:'folder',load_parallel_file_list_menu_item:'list',save_parallel_file_list_menu_item:'save',menu_next:'next',menu_last:'previous',menu_save:'save',menu_pause_tasks:'pause',menu_cancel_save:'close',menu_refresh:'refresh',menu_hidden:'panel',menu_up:'up',menu_down:'down',menu_right:'next',menu_left:'previous',menu_delete_box:'delete',index_table:'grid',menu_about:'info'};
 function addMenuIcon(control,name){
  const iconName=menuIcons[name];if(!iconName)return;
  const svg=el('open').querySelector('svg').cloneNode(true);
  svg.querySelector('use').setAttribute('href','#icon-'+iconName);control.prepend(svg);
 }
 menuIcons.menu_fullscreen='fullscreen';
 menuIcons.menu_accelerate_canvas='accelerate';
 const menuItem=node=>{
  if(node.children.length){const menu=document.createElement('details'),summary=document.createElement('summary'),items=document.createElement('div');
   menu.className='menu';summary.textContent=node.label;addMenuIcon(summary,node.name);items.append(...node.children.map(menuItem));menu.append(summary,items);return menu}
  if(!node.label)return document.createElement('hr');
  const button=document.createElement('button');button.id=node.name;const caption=document.createElement('span');caption.className='menu-caption';caption.textContent=node.label;button.append(caption);addMenuIcon(button,node.name);
  if(node.shortcut){const key=document.createElement('kbd');key.textContent=node.shortcut;button.append(key)}
  button.onclick=event=>{
   const heading=button.closest('#menus > details').querySelector(':scope > summary');
   closeMenusExcept(null);
   if(event.detail===0)heading.focus();
   menuAction(node.name);
  };
  if(node.name==='menu_fullscreen'){
   button.setAttribute('aria-pressed',String(Boolean(document.fullscreenElement)));
   button.disabled=!document.fullscreenEnabled;
  }
  if(node.name==='menu_accelerate_canvas')button.setAttribute('aria-pressed',String(acceleratedCanvas));
  return button;
 };
 const languages=document.createElement('details'),heading=document.createElement('summary'),choices=document.createElement('div');
 languages.className='menu';languages.id='languageMenu';heading.textContent='Language';
 choices.id='languageChoices';languages.append(heading,choices);
 const menus=el('menus');
 for(const node of menuLayout){
  if(node.name==='help_menu')menus.append(languages);
  menus.append(menuItem(node));
 }
}

function menuAction(id){
 const modes=['menu_open_sequential','menu_open_auto','menu_open_manual','menu_open_filelist'];
 if(modes.includes(id)){run(()=>openSources(modes.indexOf(id)));return}
 const click={menu_next:'next',menu_last:'previous',menu_save:'save',menu_refresh:'apply',
  menu_output:'out_path_button'};
 if(id==='load_parallel_file_list_menu_item'){showPicker('parallel-list');return}
 if(id==='save_parallel_file_list_menu_item'){
  run(()=>command('save-parallel-list',{directory:values().output_directory}));
  return;
 }
 if(id==='index_table'){openIndex();return}
 if(click[id]){el(click[id]).click();return}
 if(id==='menu_about'){showAbout();return}
 if(id==='menu_fullscreen'){run(toggleFullscreen);return}
 if(id==='menu_accelerate_canvas'){
  acceleratedCanvas=!acceleratedCanvas;
  el(id).setAttribute('aria-pressed',String(acceleratedCanvas));
  showModeText(modeStatusText);
  return;
 }
 if(id==='menu_hidden'){
  const panel=el('settingsSidebar');
  const hiding=!panel.hidden;
  if(hiding)el('stage').focus({preventScroll:true});
  document.querySelector('nav').hidden=panel.hidden=hiding;
  if(!hiding)scheduleAutomaticSidebarWidth();
  return;
 }
 const directions={menu_up:[0,-1],menu_down:[0,1],menu_left:[-1,0],menu_right:[1,0]};
 if(directions[id]){
  const [dx,dy]=directions[id];
  if(el('select_img_box').checked)run(()=>command('nudge-box',{dx,dy,accelerated:acceleratedCanvas}));
  else scrollCanvas(dx,dy);
  return;
 }
 const action={menu_pause_tasks:'pause',menu_cancel_save:'cancel-save',menu_delete_box:'delete-box'}[id];
 if(action)run(()=>command(action,action==='delete-box'?{select_box:el('select_img_box').checked}:{}));
}

async function toggleFullscreen(){
 cancelCanvasDrag();
 if(document.fullscreenElement)await document.exitFullscreen();
 else if(document.fullscreenEnabled)await document.documentElement.requestFullscreen();
}
document.addEventListener('fullscreenchange',()=>{
 const button=el('menu_fullscreen');
 if(button)button.setAttribute('aria-pressed',String(Boolean(document.fullscreenElement)));
});

function closeMenusExcept(branch){
 for(const menu of el('menus').querySelectorAll('details[open]')){
  if(!branch || !menu.contains(branch))menu.open=false;
 }
}
function menuItems(branch){
 return Array.from(branch.querySelectorAll(':scope > div > button, :scope > div > details > summary, :scope > div > label > input'))
  .filter(item=>!item.disabled&&!item.hidden);
}
function focusMenu(branch,last=false){
 closeMenusExcept(branch);
 branch.open=true;
 const items=menuItems(branch);
 (items[last?items.length-1:0]||branch.querySelector(':scope > summary')).focus();
}
el('menus').addEventListener('keydown',event=>{
 if(event.altKey||event.ctrlKey||event.metaKey||event.shiftKey)return;
 const target=event.target.closest('summary,button,input');
 const branch=target?.closest('details');
 if(!branch)return;
 const heading=branch.querySelector(':scope > summary');
 const top=branch.parentElement===el('menus'),onHeading=target===heading;
 const key=event.key;
 if(key==='Escape'&&branch.open){
  branch.open=false;
  heading.focus();
 }else if(target.matches('#languageChoices input')&&['Enter',' '].includes(key)){
  if(!event.repeat)target.click();
 }else if(onHeading&&['Enter',' '].includes(key)){
  focusMenu(branch);
 }else if(onHeading&&top&&['ArrowDown','ArrowUp'].includes(key)){
  focusMenu(branch,key==='ArrowUp');
 }else if(top&&['ArrowLeft','ArrowRight'].includes(key)){
  const headings=Array.from(el('menus').querySelectorAll(':scope > details > summary'));
  const next=headings[(headings.indexOf(heading)+(key==='ArrowLeft'?-1:1)+headings.length)%headings.length];
  if(branch.open)focusMenu(next.parentElement);
  else next.focus();
 }else if(onHeading&&!top&&key==='ArrowRight'){
  focusMenu(branch);
 }else if(!top&&key==='ArrowLeft'){
  branch.open=false;
  heading.focus();
 }else if(['ArrowUp','ArrowDown','Home','End'].includes(key)){
  const parent=onHeading?branch.parentElement.closest('details'):branch;
  if(!parent)return;
  const items=menuItems(parent),index=items.indexOf(target);
  if(!items.length)return;
  const next=key==='Home'?0:key==='End'?items.length-1:
   (index+(key==='ArrowUp'?-1:1)+items.length)%items.length;
  items[next].focus();
 }else return;
 event.preventDefault();
 event.stopPropagation();
});
document.addEventListener('click',event=>{
 const summary=event.target.closest('#menus summary');
 if(summary)closeMenusExcept(summary.parentElement);
 else if(!el('menus').contains(event.target))closeMenusExcept(null);
});
document.addEventListener('focusin',event=>{
 if(!el('menus').contains(event.target))closeMenusExcept(null);
});

function isShortcutEditor(focus){
 return focus.matches('input,textarea,select,[contenteditable]:not([contenteditable=false])');
}
function editorKeepsShortcut(binding,focus){
 if(!binding.editor_scope||!isShortcutEditor(focus))return false;
 return binding.editor_scope==='editor'||
  !focus.matches('select,input[type=checkbox],input[type=range],input[type=color],input[type=radio]');
}
let shortcutEditorFocus=null;
function shortcutFocus(focus){
 return el('menus').contains(focus)?shortcutEditorFocus??focus:focus;
}
function syncShortcutLabels(focus=document.activeElement){
 if(!el('menus').contains(focus))shortcutEditorFocus=focus;
 for(const [name,binding] of Object.entries({...staticMenuShortcuts,...prefs.edit_menu})){
  const key=el(name)?.querySelector('kbd');
  if(key)key.hidden=editorKeepsShortcut(binding,shortcutFocus(focus));
 }
}
document.addEventListener('focusin',event=>syncShortcutLabels(event.target));
document.addEventListener('focusout',()=>queueMicrotask(()=>syncShortcutLabels()));

document.addEventListener('keydown',e=>{
 if(e.defaultPrevented||e.isComposing||e.getModifierState('AltGraph'))return;
 const modal=document.querySelector('dialog:modal');
 const dialog=modal||e.target.closest?.('dialog[open]');
 const key=e.key.toUpperCase().replace(/^ARROW/,'').replace(/^ESCAPE$/,'ESC');
 const primary=e.ctrlKey||e.metaKey;
 const browserPrimary=primary&&!e.altKey;
 const browserSaveOrRefresh=browserPrimary&&!e.shiftKey&&(key==='S'||key==='R');
 const dialogBrowserAction=browserPrimary&&(key==='R'||key==='P'||(!e.shiftKey&&['S','O','F'].includes(key)));
 // Viewer dialogs own their keyboard input, even when the main commands are unavailable.
 if(dialog&&(dialogBrowserAction||(!e.altKey&&!e.metaKey&&key==='F5'))){
  e.preventDefault();
  return;
 }
 if(applyingConfiguration){
  if(browserSaveOrRefresh)e.preventDefault();
  return;
 }
 if(e.key==='Escape'&&drag&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!e.shiftKey){
  cancelCanvasDrag();e.preventDefault();return;
 }
 if(e.key==='Escape' && el('menus').querySelector('details[open]')){
  const menu=el('menus').querySelector('details[open]');closeMenusExcept(null);menu.querySelector('summary').focus();e.preventDefault();return;
 }
 if(modal||dialog===el('sources'))return;
 if(dialog===el('about')){
  if(e.key==='Escape'){el('about').close();e.preventDefault()}
  return;
 }
 if(dialog===indexDialog){
  if(e.key==='Escape'&&!e.ctrlKey&&!e.metaKey&&!e.altKey&&!e.shiftKey){
   if(e.target===el('indexSearch')&&e.target.value)clearIndexQuery();
   else closeIndex();
   e.preventDefault();
  }
  return;
 }
 const focused=shortcutFocus(document.activeElement);
 const binding=Object.entries({...staticMenuShortcuts,...prefs.edit_menu}).find(([,item])=>
  item.key===key && item.modifiers.includes('CTRL')===primary
  && item.modifiers.includes('ALT')===e.altKey && item.modifiers.includes('SHIFT')===e.shiftKey);
 if(key==='ESC'&&!primary&&!e.altKey&&!e.shiftKey&&document.fullscreenElement&&
  (binding?.[0]!=='menu_pause_tasks'||!(playing||!exportCanPress))){
  e.preventDefault();run(toggleFullscreen);return;
 }
 if(binding){
  if(editorKeepsShortcut(binding[1],focused))return;
  if(e.repeat&&['menu_fullscreen','menu_accelerate_canvas'].includes(binding[0])){e.preventDefault();return}
  e.preventDefault();menuAction(binding[0]);
 }else if(browserSaveOrRefresh){
  // An old Save or Refresh binding can otherwise trigger the browser's action.
  e.preventDefault();
 }else{
  const modifiers=[primary&&'CTRL',e.altKey&&'ALT',e.shiftKey&&'SHIFT'].filter(Boolean);
  if(modifiers.join('+')===sidebarResize?.modifiers.join('+')&&resizeSidebarFromKey(key))e.preventDefault();
 }
});
