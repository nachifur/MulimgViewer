'use strict';

const canvasSettingEdits={box_position:0,checkBox_auto_draw_color:0};

function presentCanvasSettingFeedback(result,submittedEdits){
 for(const name of Object.keys(canvasSettingEdits)){
  if(!Object.hasOwn(result,name))continue;
  if(canvasSettingEdits[name]===submittedEdits[name]){
   const field=el(name),value=result[name];
   if(typeof value==='boolean')field.checked=value;
   else field.value=value;
  }
  // The backend may have reset this setting after the latest draft was sent.
  scheduleDraft();
 }
}

function bindCanvasSettings() {
 for(const name of Object.keys(canvasSettingEdits)){
  el(name).addEventListener('change',()=>{++canvasSettingEdits[name]});
 }
 el('select_img_box').onchange=()=>run(()=>command('box-selection',{enabled:el('select_img_box').checked}));
 el('colourPicker_draw').onchange=()=>run(()=>command('recolour-box',{
  colour:values().colourPicker_draw,select_box:el('select_img_box').checked
 }));
}

const tools={zoomTool:'magnifier',rotateTool:'rotate',flipTool:'flip'};
for(const [id,tool] of Object.entries(tools))el(id).onclick=()=>{
 cancelCanvasDrag();
 const enabled=el(id).getAttribute('aria-pressed')!=='true';
 for(const other of Object.keys(tools))el(other).setAttribute('aria-pressed',String(other===id&&enabled));
 if(enabled)surface.dataset.tool=tool;
 else delete surface.dataset.tool;
};

let wheelZoom=Promise.resolve(), acceleratedCanvas=false;
function scrollCanvas(dx,dy,steps=viewportSteps){
 const step=steps?.[acceleratedCanvas?'accelerated':'normal'];
 if(step)stage.scrollBy(dx*step,dy*step);
}
el('stage').addEventListener('wheel',event=>{
 if(drag){event.preventDefault();return}
 const horizontal=Math.abs(event.deltaX)>Math.abs(event.deltaY);
 const delta=horizontal?event.deltaX:event.deltaY;
 if(!delta)return;
 event.preventDefault();
 if(!(event.ctrlKey||event.metaKey)){
  if(horizontal||event.shiftKey)scrollCanvas(Math.sign(delta),0);
  else if(el('select_img_box').checked)menuAction(delta<0?'menu_up':'menu_down');
  else scrollCanvas(0,Math.sign(delta),viewportSteps?.vertical_wheel);
  return;
 }
 if(surface.dataset.tool!=='magnifier')return;
 const direction=delta<0?1:-1, accelerated=acceleratedCanvas;
 wheelZoom=wheelZoom.then(()=>run(()=>refreshCanvas('zoom-display',{direction,accelerated})));
},{passive:false});

const img=el('canvas'),surface=el('frame'),stage=el('stage'),tileLayer=el('tileLayer');
let drag=null,tileScene=null,publishingCanvas=false,tileRefresh=0;
function canvasPixels(){return tileScene?[tileScene.width,tileScene.height]:[img.naturalWidth,img.naturalHeight]}
function point(event){
 const rect=surface.getBoundingClientRect(),[width,height]=canvasPixels();
 return [Math.floor((event.clientX-rect.left)*width/rect.width),Math.floor((event.clientY-rect.top)*height/rect.height)];
}
surface.ondblclick=e=>{
 if(e.button!==0||publishingCanvas)return;
 e.preventDefault();
 cancelCanvasDrag();
 run(()=>command('clear',{gesture:'double-click',revision,select_box:el('select_img_box').checked}));
};
function pressCanvas(points,tool,selectBox){
 return command('canvas-press',{revision,points,tool,select_box:selectBox});
}
surface.onmousedown=e=>{
 const tool=surface.dataset.tool||null;
 // The second press of a double-click is handled by the double-click gesture.
 if(!publishingCanvas&&e.button===0&&e.detail<=1&&(tool==='rotate'||tool==='flip')){
  run(()=>pressCanvas(point(e),tool,el('select_img_box').checked));
 }
};
surface.onpointerdown=e=>{
 if(e.button!==0||!e.isPrimary||!revision)return;
 if(publishingCanvas){
  run(()=>command('canvas-press',{revision,points:[-1,-1],presentation_pending:true}));
  return;
 }
 const tool=surface.dataset.tool||null,selectBox=el('select_img_box').checked;
 if(tool==='rotate'||tool==='flip'){
  if(e.pointerType==='mouse')return;
  e.preventDefault();
 }
 const start=point(e),press=()=>pressCanvas(start,tool,selectBox);
 if(tool!=='magnifier'||selectBox){run(press);return}
 surface.setPointerCapture(e.pointerId);
 const active={pointerId:e.pointerId,point:start,end:null,confirmed:false,
  press:press().catch(error=>{if(!error.inStatus)showCommandError(error.message);return null})};
 drag=active;
 active.press.then(result=>{
  if(drag!==active)return;
  if(!result?.drawing){cancelCanvasDrag();return}
  active.confirmed=true;
  paintCanvasDrag(active);
 });
};
let gridOrigins=[],hoverPoint=null,hoverJob=0,hoverRetryTimer=0,hoverPixelPending=false,lastPixelSample=null,modeText='',modeDetail='';
let modeStatusText='';
surface.addEventListener('pointermove',e=>{
 if(publishingCanvas||(!tileScene&&(!img.complete||!img.naturalWidth)))return;
 const next=point(e);
 if(hoverPoint?.[0]===next[0]&&hoverPoint[1]===next[1])return;
 hoverPoint=next;
 scheduleHoverSample();
});
function scheduleHoverSample(){
 clearTimeout(hoverRetryTimer);
 if(hoverJob)return;
 hoverJob=requestAnimationFrame(()=>{
  hoverJob=0;
  if(!hoverPoint||publishingCanvas)return;
  const [width,height]=canvasPixels();
  if(!width||!height)return;
  const x=Math.min(width-1,Math.max(0,hoverPoint[0])),y=Math.min(height-1,Math.max(0,hoverPoint[1]));
  let [left,top]=gridOrigins[0]||[0,0];
  for(let i=gridOrigins.length-1;i>=0;i--){
   if(x>=gridOrigins[i][0]&&y>=gridOrigins[i][1]){[left,top]=gridOrigins[i];break}
  }
  const label=(x-left)+','+(y-top);
  if(lastPixelSample?.revision===revision&&lastPixelSample.x===x&&lastPixelSample.y===y){
   showHoverPixel(label,lastPixelSample.rgba);
   return;
  }
  if(!hoverPixelPending)readCanvasPixel(revision,x,y,label,hoverPoint);
 });
}
function showModeText(text){
 modeStatusText=text;
 if(acceleratedCanvas)text=uiText('Fast scroll')+' | '+text;
 const node=el('mode'),tip=modeDetail?text+'\n'+modeDetail:text;
 presentStatusPath(node,text,tip);
}
function showHoverPixel(label,channels){showModeText(label+'/('+channels.join(', ')+')')}
async function readCanvasPixel(painted,x,y,label,position){
 hoverPixelPending=true;
 let retry=false;
 try{
  const response=await fetch('/pixel/'+painted+'/'+x+'/'+y,{headers});
  if(!response.ok)throw Object.assign(Error(response.statusText),{status:response.status});
  const rgba=await response.json();
  if(!publishingCanvas&&revision===painted){
   lastPixelSample={revision:painted,x,y,rgba};
   if(hoverPoint===position)showHoverPixel(label,rgba);
  }
 }catch(error){retry=isTransientReadError(error)}
 finally{
  hoverPixelPending=false;
  if(hoverPoint&&(hoverPoint!==position||revision!==painted))scheduleHoverSample();
  else if(retry&&hoverPoint===position&&!publishingCanvas){
   hoverRetryTimer=setTimeout(scheduleHoverSample,500);
  }
 }
}
surface.onpointerleave=()=>{
 hoverPoint=null;
 clearTimeout(hoverRetryTimer);
 showModeText(modeText);
};
surface.onpointermove=e=>{
 if(drag?.pointerId!==e.pointerId)return;
 drag.end=point(e);
 paintCanvasDrag(drag);
};
function paintCanvasDrag(active){
 if(!active.confirmed||!active.end)return;
 const [x,y]=active.point,[a,b]=active.end;
 const rect=surface.getBoundingClientRect(),[width,height]=canvasPixels();
 const outline=el('outline');
 Object.assign(outline.style,{
  left:Math.min(x,a)*rect.width/width+'px',
  top:Math.min(y,b)*rect.height/height+'px',
  width:Math.abs(x-a)*rect.width/width+'px',
  height:Math.abs(y-b)*rect.height/height+'px'
 });
 outline.hidden=false;
}
function cancelCanvasDrag(){
 const pointerId=drag?.pointerId;
 drag=null;
 el('outline').hidden=true;
 if(pointerId!==undefined&&surface.hasPointerCapture(pointerId))surface.releasePointerCapture(pointerId);
}
surface.onpointercancel=event=>{
 if(drag?.pointerId===event.pointerId)cancelCanvasDrag();
};
surface.onlostpointercapture=event=>{
 if(drag?.pointerId===event.pointerId&&!surface.hasPointerCapture(event.pointerId))cancelCanvasDrag();
};
window.addEventListener('blur',cancelCanvasDrag);
document.addEventListener('visibilitychange',()=>{if(document.hidden)cancelCanvasDrag()});
surface.onpointerup=e=>{
 if(drag?.pointerId!==e.pointerId)return;
 const points=drag.point.concat(point(e)),colour=values().colourPicker_draw,press=drag.press;
 cancelCanvasDrag();
 run(()=>queueControlCommand(async()=>{
  const pressed=await press;
  if(pressed?.drawing)await sendCommand('canvas-drag',{revision:pressed.revision,points,colour});
 }));
};

let followSystemScale=false;
function canvasScale(){return followSystemScale?1:1/(window.devicePixelRatio||1)}
function sizeCanvas(){
 const scale=canvasScale();
 if(tileScene){
  tileLayer.style.width=tileScene.width*scale+'px';
  tileLayer.style.height=tileScene.height*scale+'px';
 }else if(img.naturalWidth)img.style.width=img.naturalWidth*scale+'px';
}
const canvasRetryDelay=500;
function canRetryCanvasTransfer(error){
 return error.canvasTransport||error.status===408||error.status===429||error.status>=500;
}
async function fetchCanvasBlob(path){
 let response,message;
 try{
  response=await fetch(path,{headers});
  if(response.ok)return await response.blob();
  message=(await response.text())||response.statusText;
 }catch(error){
  throw Object.assign(Error(error.message,{cause:error}),{canvasTransport:true});
 }
 throw Object.assign(Error(message),{status:response.status});
}
async function fetchViewportTile(scene,x,y){
 const blob=URL.createObjectURL(await fetchCanvasBlob('/tile/'+scene.revision+'/'+x+'/'+y));
 try{
  const node=new Image();
  node.alt='';node.draggable=false;node.src=blob;
  await node.decode();
  Object.assign(node.style,{left:x/scene.width*100+'%',top:y/scene.height*100+'%',
   width:node.naturalWidth/scene.width*100+'%',height:node.naturalHeight/scene.height*100+'%'});
  return {node,blob};
 }catch(error){URL.revokeObjectURL(blob);throw error}
}
async function visibleTiles(scene,reset=false){
 const scale=canvasScale(),step=scene.step;
 const left=reset?0:stage.scrollLeft,top=reset?0:stage.scrollTop;
 const x0=Math.max(0,Math.floor((left-8)/scale/step)*step);
 const y0=Math.max(0,Math.floor((top-8)/scale/step)*step);
 const x1=Math.min(scene.width,(left+stage.clientWidth+8)/scale);
 const y1=Math.min(scene.height,(top+stage.clientHeight+8)/scale);
 const next=new Map(),missing=[];
 for(let y=y0;y<y1;y+=step)for(let x=x0;x<x1;x+=step){
  const key=x+','+y;
  if(scene.tiles.has(key))next.set(key,scene.tiles.get(key));
  else missing.push({key,x,y});
 }
 try{
  for(let i=0;i<missing.length;i+=4){
   const batch=missing.slice(i,i+4);
   const results=await Promise.allSettled(batch.map(({x,y})=>fetchViewportTile(scene,x,y)));
   results.forEach((result,j)=>{if(result.status==='fulfilled')next.set(batch[j].key,result.value)});
   const failed=results.find(result=>result.status==='rejected');
   if(failed)throw failed.reason;
  }
  return next;
 }catch(error){releaseTiles(next,scene.tiles);throw error}
}
function releaseTiles(tiles,retained=new Map()){
 for(const [key,tile] of tiles)if(!retained.has(key)){
  tile.node.remove();URL.revokeObjectURL(tile.blob);
 }
}
let repaintingTiles=false,tilesMoved=false,tileRetryTimer=0;
function queueTileRefresh(){
 if(!tileScene)return;
 tilesMoved=true;
 if(!tileRefresh&&!tileRetryTimer&&!publishingCanvas&&!repaintingTiles)tileRefresh=requestAnimationFrame(redrawTiles);
}
async function redrawTiles(){
 tileRefresh=0;
 if(publishingCanvas||!tileScene)return;
 const scene=tileScene;
 repaintingTiles=true;tilesMoved=false;
 const previous=scene.tiles;
 try{
  const next=await visibleTiles(scene);
  if(scene!==tileScene){releaseTiles(next,previous);return}
  releaseTiles(previous,next);
  for(const [key,tile] of next)if(!previous.has(key))tileLayer.append(tile.node);
  scene.tiles=next;
 }catch(error){
  if(scene!==tileScene)return;
  if(canRetryCanvasTransfer(error)){
   tileRetryTimer=setTimeout(()=>{
    tileRetryTimer=0;
    if(scene===tileScene)queueTileRefresh();
   },canvasRetryDelay);
  }else if(error.status!==404)showCommandError(error.message);
 }finally{
  repaintingTiles=false;
  if(tilesMoved)queueTileRefresh();
 }
}
stage.addEventListener('scroll',queueTileRefresh,{passive:true});
new ResizeObserver(queueTileRefresh).observe(stage);
async function publishCanvas(state){
 const wasTiled=tileScene,previous=canvasPixels();
 const changedInput=displayedInputRevision!==state.input_revision;
 let next=null,scene=null;
 if(state.revision){
  if(state.canvas){
   scene={...state.canvas,revision:state.revision,tiles:new Map()};
   const reset=changedInput||previous[0]!==scene.width||previous[1]!==scene.height;
   scene.tiles=await visibleTiles(scene,reset);
  }else{
   next=URL.createObjectURL(await fetchCanvasBlob('/frame/'+state.revision));
   img.src=next;
   try{await img.decode()}catch(error){
    URL.revokeObjectURL(next);
    if(url)img.src=url;else img.removeAttribute('src');
    throw error;
   }
  }
 }
 if(wasTiled)releaseTiles(wasTiled.tiles);
 clearTimeout(tileRetryTimer);
 tileRetryTimer=0;
 tileScene=scene;
 if(scene)tileLayer.replaceChildren(...Array.from(scene.tiles.values(),tile=>tile.node));
 else tileLayer.replaceChildren();
 if(!next)img.removeAttribute('src');
 img.hidden=!next;tileLayer.hidden=!scene;el('empty').hidden=!!state.revision;
 sizeCanvas();
 const current=canvasPixels();
 if(changedInput||previous[0]!==current[0]||previous[1]!==current[1])stage.scrollTo(0,0);
 displayedInputRevision=state.input_revision;
 if(url)URL.revokeObjectURL(url);
 url=next;revision=state.revision;gridOrigins=state.grid_origins||[];
 hoverPoint=null;
}
function applyDisplayScale(){
 const before=surface.offsetWidth;
 document.body.classList.toggle('system-scale',followSystemScale);
 document.body.style.setProperty('--layout-scale',String(window.devicePixelRatio||1));
 sizeCanvas();
 if(el('empty').hidden&&surface.offsetWidth!==before)stage.scrollTo(0,0);
 queueTileRefresh();
}
window.addEventListener('resize',()=>{
 if(standaloneWindow&&!document.fullscreenElement&&!isBrowserWindowMaximized())document.body.classList.remove('fit-window');
 applyDisplayScale();
});
let lastFitTicket=null,fitWindowMinimum;
function fitViewer(state){
 const body=document.body;
 if(!state.fit){body.classList.remove('fit-window');lastFitTicket=null;return}
 if(document.fullscreenElement)return;
 if(!fitWindowMinimum || !state.fit_ticket || state.fit_ticket===lastFitTicket || !el('empty').hidden || revision!==state.revision)return;
 const image=surface.getBoundingClientRect();
 if(!image.width||!image.height)return;
 const stageRect=stage.getBoundingClientRect();
 const stageStyle=getComputedStyle(stage);
 const insets=(start,end)=>parseFloat(stageStyle['padding'+start])+parseFloat(stageStyle['padding'+end]);
 const bodyRect=body.getBoundingClientRect();
 const [minWidth,minHeight]=fitWindowMinimum;
 const windowWidth=standaloneWindow?Math.max(0,outerWidth-innerWidth):0;
 const windowHeight=standaloneWindow?Math.max(0,outerHeight-innerHeight):0;
 const width=Math.ceil(Math.max(minWidth-windowWidth,image.width+Math.max(0,bodyRect.width-stageRect.width)+insets('Left','Right')));
 const height=Math.ceil(Math.max(minHeight-windowHeight,image.height+Math.max(0,bodyRect.height-stageRect.height)+insets('Top','Bottom')));
 lastFitTicket=state.fit_ticket;
 if(standaloneWindow&&!document.fullscreenElement&&!isBrowserWindowMaximized()){
  body.classList.remove('fit-window');
  const outerTargetWidth=Math.min(width+windowWidth,screen.availWidth);
  const outerTargetHeight=Math.min(height+windowHeight,screen.availHeight);
  const left=screen.availLeft,top=screen.availTop;
  const x=Number.isFinite(left)?Math.max(left,Math.min(screenX,left+screen.availWidth-outerTargetWidth)):screenX;
  const y=Number.isFinite(top)?Math.max(top,Math.min(screenY,top+screen.availHeight-outerTargetHeight)):screenY;
  // Make room to move an oversized window before positioning it.
  const move=x!==screenX||y!==screenY;
  if(move&&(outerWidth>outerTargetWidth||outerHeight>outerTargetHeight)){
   window.resizeTo(Math.min(outerWidth,outerTargetWidth),Math.min(outerHeight,outerTargetHeight));
  }
  if(move)window.moveTo(x,y);
  if(outerTargetWidth!==outerWidth||outerTargetHeight!==outerHeight)window.resizeTo(outerTargetWidth,outerTargetHeight);
 }else{
  body.style.setProperty('--fit-width',width+'px');
  body.style.setProperty('--fit-height',height+'px');
  body.classList.add('fit-window');
 }
}
