'use strict';

const indexMaxCachedBatches=8,indexOverscan=8,indexMaxScrollHeight=8_000_000;
let indexPaint=0;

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
   if(error.status>=400&&error.status<500&&!isTransientReadError(error)){state.failed=true}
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
