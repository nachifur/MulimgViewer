'use strict';

let indexSelection=null,indexContext=null,indexView=2,indexMatches=[],matchPosition=0,matchesLimited=false,indexRequest=0,searchRequest=0;
const indexDialog=el('catalog');
const indexScroll=el('indexScroll'),indexTable=el('table');
const indexMaxCachedBatches=8,indexOverscan=8,indexMaxScrollHeight=8_000_000;
let indexRows=null,indexPaint=0,indexCatalogPending=false,indexCatalogSearch=null,indexExportBusy=false;
let indexWorkspace=null,indexWorkbook=null,indexExportName='',indexProbeTimer,activeIndexSearch=null;
const indexBody=el('indexBody'), indexDivider=el('indexDivider');
let indexDividerDrag=null,indexPaneMinimum=0;
function resizeIndexPanes(tableHeight){
 const height=indexBody.clientHeight-indexDivider.offsetHeight;
 if(height<=0)return;
 const minimum=Math.min(indexPaneMinimum,height/2);
 const detailsHeight=Math.max(minimum,Math.min(height-minimum,height-tableHeight));
 indexBody.style.setProperty('--index-details-height',detailsHeight+'px');
}
indexDivider.onpointerdown=event=>{
 if(event.button!==0||!event.isPrimary)return;
 indexDividerDrag={id:event.pointerId,y:event.clientY,height:indexScroll.offsetHeight};
 indexDivider.setPointerCapture(event.pointerId);
 event.preventDefault();
};
indexDivider.onpointermove=event=>{
 if(indexDividerDrag?.id===event.pointerId)
  resizeIndexPanes(indexDividerDrag.height+event.clientY-indexDividerDrag.y);
};
indexDivider.onlostpointercapture=()=>{indexDividerDrag=null};
function closeIndexScope(scope){
 fetch('/index',{method:'POST',headers:{...headers,'Content-Type':'application/json'},
  body:JSON.stringify({close_view:true,scope}),keepalive:true}).catch(()=>{});
}
function cancelIndexWork(){
 const view=indexWorkspace;
 if(!view)return;
 clearInterval(indexProbeTimer);
 activeIndexSearch=null;
 indexWorkspace=null;indexRows=null;indexCatalogPending=false;indexCatalogSearch=null;indexExportBusy=false;
 clearIndexSelection();
 if(indexWorkbook?.workspace===view){
  indexWorkbook=null;
  if(pickerPurpose==='index-export')el('picker').close();
 }
 view.controller.abort();
 view.ready.then(({scope})=>closeIndexScope(scope),()=>{});
}
function closeIndex(){
 indexDialog.close();
 cancelIndexWork();
}
indexDialog.addEventListener('close',()=>{
 if(indexDialog.open)return;
 cancelIndexWork();
 indexBody.style.removeProperty('--index-table-share');
 indexBody.style.removeProperty('--index-details-share');
});
window.addEventListener('pagehide',event=>{if(!event.persisted)cancelIndexWork()});
async function indexFetch(data){
 const view=indexWorkspace;
 if(!view)throw new DOMException('Index closed','AbortError');
 const {scope}=await view.ready;
 if(view.controller.signal.aborted)throw new DOMException('Index closed','AbortError');
 const response=await fetch('/index',{method:'POST',headers:{...headers,'Content-Type':'application/json'},
  body:JSON.stringify({...data,scope}),signal:view.controller.signal});
 if(!response.ok)throw Object.assign(Error(await response.text()||response.statusText),{status:response.status});
 return response;
}

function updateMatchButtons(){
 const busy=indexCatalogPending||indexRows?.movingMatch;
 el('prevMatch').disabled=busy||matchPosition===0;
 el('nextMatch').disabled=busy||matchPosition+1>=indexMatches.length;
}
function updateIndexActions(){
 indexTable.inert=indexCatalogPending;
 indexTable.setAttribute('aria-busy',String(indexCatalogPending));
 el('jump').disabled=indexCatalogPending||(indexRows?.target==null&&!indexSelection);
 el('copySource').disabled=indexCatalogPending||!indexSelection?.row.source;
 el('copyFrame').disabled=indexCatalogPending||!indexSelection?.row.frame;
 el('indexFind').disabled=indexCatalogPending&&indexCatalogSearch===null;
 el('offset').disabled=indexCatalogPending||!indexRows?.total;
 el('xlsx').disabled=indexCatalogPending||indexExportBusy||indexRows?.checkingExport||!indexContext;
 updateMatchButtons();
}
function clearIndexSelection(){
 indexSelection=null;indexTable.removeAttribute('aria-activedescendant');el('pathDetails').value='';
 updateIndexActions();
}
function selectIndexRow(tr,row,index,view,context,{preserveDetails=false,preserveNumber=false}={}){
 indexTable.querySelector('[aria-selected=true]')?.setAttribute('aria-selected','false');
 tr.setAttribute('aria-selected','true');indexTable.setAttribute('aria-activedescendant',tr.id);
 indexSelection={index,view,row,context};
 presentIndexDetails(row.details,preserveDetails);
 if(!preserveNumber&&document.activeElement!==el('offset'))el('offset').value=String(index+1);
 updateIndexActions();
}
function presentIndexDetails(text,preserve=false,force=false){
 const details=el('pathDetails');
 const reading=document.activeElement===details||details.selectionStart!==details.selectionEnd;
 if(details.value===text||(preserve&&!force&&reading))return;
 const scroll=details.scrollTop,cursor=details.selectionStart;
 details.value=text;
 if(preserve){details.setSelectionRange(cursor,cursor);details.scrollTop=scroll}
}
el('pathDetails').addEventListener('blur',()=>{
 if(indexSelection)presentIndexDetails(indexSelection.row.details,true,true);
});
function jumpToIndexCursor(){
 const state=indexRows;
 if(!state||indexCatalogPending)return;
 const index=state.target??indexSelection?.index;
 if(index==null)return;
 run(()=>command('index-jump',{index,view:state.view,context:state.context}),'indexStatus',false);
}
el('jump').onclick=jumpToIndexCursor;
for(const [button,key] of [['copySource','source'],['copyFrame','frame']]){
 el(button).onclick=async()=>{
  const value=indexSelection?.row[key],workspace=indexWorkspace;
  if(!value)return;
  try{await navigator.clipboard.writeText(value)}
  catch(error){if(workspace===indexWorkspace&&!indexCatalogPending&&indexSelection?.row[key]===value)el('indexStatus').textContent=uiText(indexCopyError)}
 };
}
async function pickIndexWorkbook(){
 const state=indexRows,workspace=indexWorkspace;
 if(!state||!workspace||indexCatalogPending||indexExportBusy||state.checkingExport||indexContext===null||!indexExportName)return;
 const current=()=>state===indexRows&&workspace===indexWorkspace&&!indexCatalogPending&&indexDialog.open;
 state.checkingExport=true;
 updateIndexActions();
 try{
  await indexFetch({validate_context:true,context:state.context});
  if(!current()||indexExportBusy||el('picker').open)return;
  el('saveName').value=indexExportName;
  if(showPicker('index-export',values().output_directory))
   indexWorkbook={workspace,context:state.context,view:state.view,busy:false};
 }catch(error){
  if(current())throw error;
 }finally{
  state.checkingExport=false;
  if(state===indexRows)updateIndexActions();
 }
}
el('saveName').onkeydown=event=>{
 if(isSubmitKey(event)){event.preventDefault();el('useDir').click()}
};
async function saveIndexWorkbook(directory){
 const job=indexWorkbook,button=el('useDir');
 if(!job||job.busy)return;
 const target={view:job.view,context:job.context,directory,name:el('saveName').value.trim()};
 job.busy=true;button.disabled=true;
 let destination;
 try{
  destination=await (await indexFetch({...target,preview_workbook:true})).json();
  if(job!==indexWorkbook)return;
  if(destination.exists&&!await confirmFileReplacement(destination))return;
  if(job!==indexWorkbook)return;
 }finally{job.busy=false;button.disabled=false}
 indexWorkbook=null;el('picker').close();
 await submitIndexWorkbook(target,destination.exists);
}
async function submitIndexWorkbook(target=null,overwrite=false){
 const workspace=indexWorkspace;
 indexExportBusy=true;updateIndexActions();
 el('indexStatus').textContent=uiText('Exporting index...');
 try{
  const data=target?{...target,save_workbook:true,overwrite}:{automatic_export:true,context:indexContext};
  let result=await (await indexFetch(data)).json();
  if(workspace!==indexWorkspace)return;
  if(result.exists){
   const confirmed=await confirmFileReplacement(result);
   if(workspace!==indexWorkspace)return;
   if(!confirmed){
    el('indexStatus').textContent='';
    return;
   }
   result=await (await indexFetch({...data,overwrite:true})).json();
   if(workspace!==indexWorkspace)return;
  }
  el('indexStatus').textContent=result.path?formatMessage('Exported: {path}',result):'';
 }catch(error){
  if(workspace===indexWorkspace)el('indexStatus').textContent=formatMessage('Export failed: {error}',{error:uiText(error.message)});
 }finally{if(workspace===indexWorkspace){indexExportBusy=false;updateIndexActions()}}
}
function scheduleIndexPaint(){
 if(indexPaint)return;
 indexPaint=requestAnimationFrame(()=>{indexPaint=0;paintIndexRows()});
}
function indexScrollMetrics(state){
 const rowHeight=parseFloat(getComputedStyle(indexScroll).getPropertyValue('--index-row-height'));
 const viewportHeight=Math.max(rowHeight,indexScroll.clientHeight-indexTable.tHead.offsetHeight);
 const contentHeight=state.total*rowHeight;
 const physicalHeight=Math.min(contentHeight,indexMaxScrollHeight);
 return {rowHeight,viewportHeight,physicalHeight,
  physicalRange:Math.max(0,physicalHeight-viewportHeight),logicalRange:Math.max(0,contentHeight-viewportHeight)};
}
function logicalIndexTop(state,{logicalRange,physicalRange}){
 const position=indexScroll.scrollTop;
 // At very large row counts a scrollbar pixel can span multiple logical rows.
 if(state.anchor?.physical===position)return Math.min(state.anchor.logical,logicalRange);
 state.anchor=null;
 return physicalRange?position*logicalRange/physicalRange:0;
}
function indexRow(state,index){
 const offset=Math.floor(index/state.batchSize)*state.batchSize;
 return state.batches.get(offset)?.[index-offset] ?? state.initial.rows[index-state.initial.offset];
}
function loadIndexBatch(state,offset){
 state.loading=true;
 indexFetch({view:state.view,offset,context:state.context})
  .then(response=>response.json())
  .then(data=>{
   if(indexRows!==state)return;
   if(state.batchError && el('indexStatus').textContent===state.batchError)el('indexStatus').textContent='';
   state.batchError=null;
   state.batches.set(data.offset,data.rows);
   if(state.batches.size>indexMaxCachedBatches){
    const farthest=[...state.batches.keys()].reduce((a,b)=>Math.abs(a-offset)>Math.abs(b-offset)?a:b);
    state.batches.delete(farthest);
   }
  })
  .catch(error=>{
   if(indexRows!==state||error.name==='AbortError')return;
   if(error.status>=400&&error.status<500){state.failed=true}
   else{
    state.retryTimer=setTimeout(()=>{
     state.retryTimer=null;
     if(indexRows===state)scheduleIndexPaint();
    },500);
   }
   state.batchError=uiText(error.message);
   el('indexStatus').textContent=state.batchError;
  })
  .finally(()=>{state.loading=false;if(indexRows===state)scheduleIndexPaint()});
}
async function probeIndexCache(){
 const state=indexRows;
 if(!state||!indexDialog.open||document.hidden||state.view!==2||state.probing||state.failed)return;
 const selectedRow=()=>indexSelection?.view===state.view&&indexSelection.context===state.context?indexSelection:null;
 const selected=selectedRow();
 const rows=new Map();
 if(selected)rows.set(selected.index,selected.row);
 for(const element of indexTable.tBodies[0].querySelectorAll('tr[data-row]')){
  if(rows.size>=indexProbeSettings.limit)break;
  const index=Number(element.dataset.row),row=indexRow(state,index);
  if(row&&!rows.has(index))rows.set(index,row);
 }
 if(!rows.size)return;
 state.probing=true;
 try{
  const statuses=Object.fromEntries(Array.from(rows,([index,row])=>[index,row.cells.at(-1)]));
  const updates=await (await indexFetch({probe_rows:[...rows.keys()],known_cache_status:statuses,context:state.context})).json();
  if(indexRows!==state)return;
  const selection=selectedRow();
  let changed=false;
  for(const {index,entry} of updates){
   const cached=indexRow(state,index);
   if(cached&&cached.details!==entry.details){
    Object.assign(cached,entry);changed=true;
   }
   if(selection?.index===index){
    if(selection.row!==cached)Object.assign(selection.row,entry);
    presentIndexDetails(selection.row.details,true);
   }
  }
  if(changed)scheduleIndexPaint();
 }catch(error){
  if(indexRows===state&&error.status>=400&&error.status<500){
   state.failed=true;
   el('indexStatus').textContent=uiText(error.message);
  }
 }finally{state.probing=false}
}
function indexSpacer(columns,height){
 const row=document.createElement('tr');
 row.className='index-spacer';row.setAttribute('aria-hidden','true');
 const cell=row.insertCell();cell.colSpan=columns;cell.style.height=height+'px';
 return row;
}
function paintIndexRows(){
 const state=indexRows;
 if(!state||!indexDialog.open)return;
 const {rowHeight,viewportHeight,physicalHeight,physicalRange,logicalRange}=indexScrollMetrics(state);
 const scrollTop=indexScroll.scrollTop;
 const logicalTop=logicalIndexTop(state,{physicalRange,logicalRange});
 const firstVisible=Math.min(Math.max(0,state.total-1),Math.floor(logicalTop/rowHeight));
 const visible=Math.ceil(viewportHeight/rowHeight);
 const first=Math.max(0,firstVisible-indexOverscan);
 const end=Math.min(state.total,firstVisible+visible+indexOverscan+1);
 const top=Math.max(0,scrollTop-(logicalTop-first*rowHeight));
 const bottom=Math.max(0,physicalHeight-top-(end-first)*rowHeight);
 const rows=document.createDocumentFragment();
 if(top>0)rows.append(indexSpacer(state.columns,top));
 let missing=null;
 indexTable.removeAttribute('aria-activedescendant');
 for(let index=first;index<end;index++){
  const tr=document.createElement('tr');tr.dataset.row=index;
  const row=indexRow(state,index);
  tr.id='index-row-'+index;tr.setAttribute('aria-rowindex',String(index+2));
  if(row){
   for(const value of row.cells){
    const cell=tr.insertCell();cell.textContent=value;cell.title=value;
   }
   const select=()=>{
    state.target=state.restoringSelection=null;
    selectIndexRow(tr,row,index,state.view,state.context);
   };
   tr.onclick=()=>{select();indexTable.focus({preventScroll:true})};
   tr.ondblclick=()=>{select();el('jump').click()};
   if(state.target===index){
    state.target=null;selectIndexRow(tr,row,index,state.view,state.context,state.restoringSelection??{});
    state.restoringSelection=null;
   }else if(indexSelection?.index===index){
    tr.setAttribute('aria-selected','true');indexTable.setAttribute('aria-activedescendant',tr.id);
   }
  }else{
   const cell=tr.insertCell();cell.colSpan=state.columns;
   tr.setAttribute('aria-busy','true');
   const offset=Math.floor(index/state.batchSize)*state.batchSize;
   if(missing===null||Math.abs(offset-firstVisible)<Math.abs(missing-firstVisible))missing=offset;
  }
  rows.append(tr);
 }
 if(bottom>0)rows.append(indexSpacer(state.columns,bottom));
 indexTable.tBodies[0].replaceChildren(rows);
 if(missing!==null&&!state.loading&&!state.failed&&!state.retryTimer)loadIndexBatch(state,missing);
}
function revealIndexRow(index,{alignTop=false}={}){
 const state=indexRows;
 if(!state||!state.total)return;
 index=Math.min(state.total-1,Math.max(0,index));
 const {rowHeight,viewportHeight,logicalRange,physicalRange}=indexScrollMetrics(state);
 const logicalTop=logicalIndexTop(state,{logicalRange,physicalRange});
 const rowTop=index*rowHeight;
 let target=logicalTop;
 if(alignTop)target=rowTop;
 else if(rowTop<logicalTop)target=rowTop;
 else if(rowTop+rowHeight>logicalTop+viewportHeight)target=rowTop+rowHeight-viewportHeight;
 state.target=index;
 state.restoringSelection=null;clearIndexSelection();
 target=Math.min(logicalRange,target);
 indexScroll.scrollTop=logicalRange?target*physicalRange/logicalRange:0;
 state.anchor={logical:target,physical:indexScroll.scrollTop};
 el('offset').value=String(index+1);
 scheduleIndexPaint();
}
indexScroll.addEventListener('scroll',scheduleIndexPaint,{passive:true});
new ResizeObserver(scheduleIndexPaint).observe(indexScroll);
indexDialog.addEventListener('keydown',event=>{
 if(!event.altKey||!event.shiftKey||event.ctrlKey||event.metaKey)return;
 const key=event.key;
 if(key==='ArrowUp'||key==='ArrowDown'){
  resizeIndexPanes(indexScroll.offsetHeight+(key==='ArrowDown'?16:-16));
 }else if(indexRows&&key==='Home'){
   indexRows.resizeColumn=(indexRows.resizeColumn+1)%indexRows.columns;
  el('indexStatus').textContent=indexTable.tHead.rows[0].cells[indexRows.resizeColumn].textContent;
 }else if(indexRows&&(key==='ArrowLeft'||key==='ArrowRight')){
  const column=indexRows.resizeColumn;
  setIndexColumnWidth(indexRows,column,indexRows.widths[column]+(key==='ArrowRight'?16:-16));
 }else return;
 event.preventDefault();
 event.stopPropagation();
});
indexTable.addEventListener('keydown',event=>{
 if(event.altKey||event.ctrlKey||event.metaKey||event.shiftKey)return;
 const state=indexRows;
 if(!state||!state.total)return;
 if(isSubmitKey(event)){
  event.preventDefault();
  jumpToIndexCursor();
  return;
 }
 const metrics=indexScrollMetrics(state);
 const step=Math.max(1,Math.floor(metrics.viewportHeight/metrics.rowHeight));
 const cursor=state.target??indexSelection?.index;
 const index=cursor??Math.floor(logicalIndexTop(state,metrics)/metrics.rowHeight);
 const targets={ArrowUp:cursor===undefined?index:index-1,ArrowDown:cursor===undefined?index:index+1,PageUp:index-step,PageDown:index+step,
  Home:0,End:state.total-1};
 if(!Object.hasOwn(targets,event.key))return;
 event.preventDefault();revealIndexRow(targets[event.key]);
});
async function catalog(locate=false,requested=null,preserveLocation=false,search=null){
 const sequence=++indexRequest,workspace=indexWorkspace;
 indexCatalogPending=true;
 indexCatalogSearch=search;
 updateIndexActions();
 try{return await loadIndexCatalog(sequence,locate,requested,preserveLocation,search)}
 finally{
  if(sequence===indexRequest&&workspace===indexWorkspace){
   indexCatalogPending=false;
   indexCatalogSearch=null;
   updateIndexActions();
  }
 }
}
function setIndexColumnWidth(state,index,width){
 state.widths[index]=Math.max(40,Math.round(width));
 indexTable.querySelector('colgroup').children[index].style.width=state.widths[index]+'px';
 indexTable.style.width=state.widths.reduce((total,value)=>total+value,0)+'px';
}
function refreshIndexLabels(){
 const state=indexRows;
 if(!state||!indexTable.tHead)return;
 const {mode,input,...counts}=state.summary;
 el('indexSummary').textContent=formatMessage('{mode} | {input} | {pages} pages | {sources} source entries | {items} visual items',
  {mode:uiText(mode),input:uiText(input),...counts});
 state.columnTitles.forEach((title,index)=>{
  const heading=indexTable.tHead.rows[0].cells[index],label=uiText(title);
  heading.firstChild.nodeValue=label;
  heading.querySelector('.index-column-handle').setAttribute('aria-label',label);
 });
}

function addIndexColumnHandle(heading,state,index){
 const handle=document.createElement('button');
 handle.type='button';
 handle.className='index-column-handle';
 handle.setAttribute('role','separator');
 handle.setAttribute('aria-orientation','vertical');
 heading.addEventListener('click',()=>{state.resizeColumn=index});
 handle.addEventListener('focus',()=>{state.resizeColumn=index});
 let drag=null;
 handle.onpointerdown=event=>{
  if(!event.isPrimary||event.button!==0)return;
  state.resizeColumn=index;
  drag={id:event.pointerId,x:event.clientX,width:state.widths[index]};
  handle.setPointerCapture(event.pointerId);
  event.preventDefault();
 };
 handle.onpointermove=event=>{
  if(drag?.id===event.pointerId)setIndexColumnWidth(state,index,drag.width+event.clientX-drag.x);
 };
 handle.onlostpointercapture=()=>{drag=null};
 handle.onkeydown=event=>{
  if(event.altKey||event.ctrlKey||event.metaKey||event.shiftKey||
     !['ArrowLeft','ArrowRight'].includes(event.key))return;
  event.preventDefault();
  event.stopPropagation();
  setIndexColumnWidth(state,index,state.widths[index]+(event.key==='ArrowRight'?16:-16));
 };
 heading.append(handle);
}
async function loadIndexCatalog(sequence,locate,requested,preserveLocation,search){
 const currentView=Number(el('view').value);
 let view=locate?2:search?.view??currentView;
 const workspace=indexWorkspace;
 const current=()=>workspace===indexWorkspace&&sequence===indexRequest&&indexDialog.open&&
  (!search||search.sequence===searchRequest);
 const metrics=preserveLocation&&indexRows?indexScrollMetrics(indexRows):null;
 const preserved=metrics?{top:indexScroll.scrollTop,anchor:indexRows.anchor,
  selected:indexRows.target??indexSelection?.index,resizeColumn:indexRows.resizeColumn,
  first:Math.floor(logicalIndexTop(indexRows,metrics)/metrics.rowHeight)}:null;
 const offset=requested??preserved?.first??0;
 let data;
 try{
  data=await (await indexFetch({view,offset,locate,context:indexContext,presented_revision:revision})).json();
  if(!current())return;
  if(locate&&!data.located&&currentView!==view){
   view=currentView;
   data=await (await indexFetch({view,offset,context:data.context})).json();
  }
 }catch(error){
  if(!current())return;
  el('view').value=String(indexView);
  throw error;
 }
 if(!current())return;
 el('view').value=String(view);
 indexContext=data.context;indexView=view;indexExportName=data.export_name;
 const batches=new Map();
 if(data.offset%data.batch_size===0)batches.set(data.offset,data.rows);
 const widths=preserveLocation&&indexRows?.view===view?indexRows.widths:data.column_widths;
 indexRows={view,context:data.context,total:data.total,columns:data.columns.length,columnTitles:data.columns,
  summary:data.summary,widths,batchSize:data.batch_size,batches,initial:{offset:data.offset,rows:data.rows},target:null,anchor:null,loading:false,failed:false,
  resizeColumn:preserved?.resizeColumn??0};
 if(preserved?.selected==null)clearIndexSelection();
 else indexTable.removeAttribute('aria-activedescendant');
 indexTable.replaceChildren();
 const columns=document.createElement('colgroup');
 for(const width of widths){
  const column=document.createElement('col');
  column.style.width=width+'px';
  columns.append(column);
 }
 indexTable.append(columns);
 indexTable.style.width=widths.reduce((total,value)=>total+value,0)+'px';
 indexTable.setAttribute('aria-rowcount',String(data.total+1));
 const heading=indexTable.createTHead().insertRow();
 data.columns.forEach((title,index)=>{
  const th=document.createElement('th');th.scope='col';th.textContent=title;heading.append(th);
  addIndexColumnHandle(th,indexRows,index);
 });
 refreshIndexLabels();
 indexTable.createTBody();
 const {physicalHeight}=indexScrollMetrics(indexRows);
 if(physicalHeight>0)indexTable.tBodies[0].append(indexSpacer(indexRows.columns,physicalHeight));
 indexScroll.scrollTop=preserved?.top??0;
 if(preserved){
  indexRows.anchor=preserved.anchor;
  indexRows.target=preserved.selected??null;
  indexRows.restoringSelection={preserveDetails:true,preserveNumber:true};
 }
 const located=locate && data.located && data.rows[0];
 el('indexStatus').textContent=located
  ? formatMessage('Located Visual ID {item} on page {page}',{item:data.offset+1,page:located.page})
  : uiText(locate?'No displayed image to locate':'Double-click a row to go to its page; counters start at 1');
 if(!preserved)el('offset').value='1';
 if(located||requested!==null)revealIndexRow(located?data.offset:requested,{alignTop:true});
 else scheduleIndexPaint();
 return data;
}
function showIndexMatch(){
 el('indexStatus').textContent=formatMessage('Match {current}/{total}',{current:matchPosition+1,total:indexMatches.length})+
  (matchesLimited?uiText(' (first 10000)'):'');
}
function clearIndexSearch(){
 const revision=++searchRequest;
 if(activeIndexSearch!==null){
  activeIndexSearch=null;
  indexFetch({cancel_search:true,search_revision:revision}).catch(()=>{});
 }
 indexMatches=[];matchPosition=0;matchesLimited=false;updateMatchButtons();
}
function clearIndexQuery(){
 el('indexSearch').value='';
 clearIndexSearch();
 el('indexStatus').textContent=uiText('Search cleared');
}
el('indexClear').onclick=()=>{
 clearIndexQuery();
 el('indexSearch').focus();
};
async function findIndex(){
 if(indexCatalogPending&&indexCatalogSearch===null)return;
 const term=el('indexSearch').value.trim();
 if(!term){clearIndexQuery();return}
 const seq=++searchRequest,workspace=indexWorkspace;
 activeIndexSearch=seq;
 el('indexStatus').textContent=uiText('Searching...');
 try{
  const result=await (await indexFetch({view:Number(el('view').value),search:term,
   search_revision:seq,context:indexContext})).json();
  if(seq!==searchRequest||workspace!==indexWorkspace)return;
  if(Number(el('view').value)!==result.view){
   if(!await catalog(false,result.matches[0]??null,false,{view:result.view,sequence:seq}))return;
  }else if(result.matches.length)revealIndexRow(result.matches[0]);
  if(seq!==searchRequest||workspace!==indexWorkspace)return;
  indexMatches=result.matches;matchPosition=0;matchesLimited=result.limited;updateMatchButtons();
  if(indexMatches.length)showIndexMatch();else el('indexStatus').textContent=uiText('No matches');
 }catch(error){
  if(seq===searchRequest&&workspace===indexWorkspace)throw error;
 }finally{if(activeIndexSearch===seq)activeIndexSearch=null}
}
el('indexFind').onclick=()=>{
 el('indexSearch').focus({preventScroll:true});
 run(findIndex,'indexStatus');
};
el('indexSearch').onkeydown=e=>{
 if(e.key!=='Enter'||e.isComposing)return;
 e.preventDefault();
 run(findIndex,'indexStatus');
};
el('indexSearch').oninput=()=>{
 clearIndexSearch();
 el('indexStatus').textContent=el('indexSearch').value.trim()?'':uiText('Search cleared');
};
async function moveIndexMatch(step){
 const state=indexRows, sequence=searchRequest, matches=indexMatches;
 const target=matchPosition+step;
 if(!state||state.movingMatch||indexCatalogPending||target<0||target>=matches.length)return;
 const current=()=>state===indexRows&&sequence===searchRequest&&matches===indexMatches&&
  indexDialog.open&&!indexCatalogPending;
 state.movingMatch=true;
 updateMatchButtons();
 try{
  await indexFetch({validate_context:true,context:state.context});
  if(!current())return;
  matchPosition=target;
  revealIndexRow(matches[target]);
  showIndexMatch();
 }catch(error){
  if(current())throw error;
 }finally{
  state.movingMatch=false;
  if(state===indexRows)updateMatchButtons();
 }
}
for(const [id,step] of [['prevMatch',-1],['nextMatch',1]])
 el(id).onclick=()=>run(()=>moveIndexMatch(step),'indexStatus',false);
function resetIndex(refresh=false){
 if(refresh)indexContext=null;
 clearIndexSearch();
 el('offset').value=1;
 updateIndexActions();
}
function openIndex(){
 run(async()=>{
  if(indexDialog.open){raiseViewerDialog(indexDialog);el('indexSearch').focus();return}
  const {available}=await command('index-available');
  if(!available||indexDialog.open)return;
  indexBody.style.removeProperty('--index-details-height');
  indexDialog.show();el('view').value='2';el('indexSearch').value='';el('indexSearch').focus();resetIndex(true);
  indexWorkspace={controller:new AbortController(),ready:request('/index',{open_view:true})};
  indexProbeTimer=setInterval(probeIndexCache,indexProbeSettings.interval_ms);
  await run(async()=>{
   await outputDirectoryWrites;
   if(!indexDialog.open)return;
   const data=await catalog();
   if(data?.automatic_export)await submitIndexWorkbook();
  },'indexStatus');
 });
}
el('locate').onclick=()=>{resetIndex(true);run(()=>catalog(true),'indexStatus')};
el('view').onchange=()=>{resetIndex();run(()=>catalog(),'indexStatus')};
el('offset').onkeydown=event=>{
 if(event.key!=='Enter'||event.isComposing)return;
 event.preventDefault();
 const value=event.target.value, state=indexRows;
 if(!state)return;
 const current=()=>state===indexRows&&indexDialog.open&&!indexCatalogPending&&el('offset').value===value;
 run(async()=>{
  let result;
  try{
   result=await (await indexFetch({row_identifier:value,view:state.view,context:state.context})).json();
  }catch(error){
   if(current())throw error;
   return;
  }
  if(!current()||result.row===null)return;
  clearIndexSearch();
  el('indexStatus').textContent=uiText('Double-click a row to go to its page; counters start at 1');
  revealIndexRow(result.row);
 },'indexStatus',false);
};
el('query').onclick=()=>{resetIndex(true);run(()=>catalog(),'indexStatus')};el('xlsx').onclick=()=>run(pickIndexWorkbook,'indexStatus',false);el('indexClose').onclick=closeIndex;
