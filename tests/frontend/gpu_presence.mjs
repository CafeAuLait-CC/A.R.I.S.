import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

class Element {
  constructor(tag='div'){this.tagName=tag;this.value='';this.hidden=false;this.disabled=false;this.open=false;this.children=[];this.listeners={};this.attributes={};this.classList={toggle(){}};}
  replaceChildren(...values){this.children=values;}
  append(...values){this.children.push(...values);}
  addEventListener(name,callback){this.listeners[name]=callback;}
  removeAttribute(name){delete this.attributes[name];}
}
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map([...layout.usage_html.matchAll(/\bid="([^"]+)"/g)].map(value=>[value[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null};
  vm.runInNewContext(layout.usage_source,{window,document,Intl,Date,AbortController,Option:class extends Element{constructor(label,value){super('option');this.textContent=label;this.value=value;}}});
  window.createHardwarePreview=()=>({reset(){},render(){},filter(){},setBusy(){}});
  let busy=false,node='node-a',deferred=null,failure=false;const calls=[],messages=[];
  const item={gpu_uuid:'original-device',index:1,previous_present_at:'2026-12-04T00:00:00Z',first_missing_at:'2026-12-04T00:00:15Z',last_missing_at:'2026-12-04T00:00:30Z',independent_missing:2,outcome:'recovered',recovered_at:'2026-12-04T00:00:45Z',observation_lost_at:null};
  let result={node_id:node,tracking_started:true,last_confirmed_at:'2026-12-04T00:00:45Z',items:[item],next_before_seq:'9',next_before_gpu_uuid:'original-device',read_at:'2026-12-04T00:01:00Z'};
  const surface=window.createActivityUsage({el:$,request:async(path,input,accept,controller)=>{calls.push({path,input,controller});if(failure)throw new Error('Permission denied');if(deferred)return new Promise(resolve=>{deferred=resolve;});return {json:async()=>structuredClone(result)};},lock:value=>{busy=value;},message:(...values)=>messages.push(values),isBusy:()=>busy,selection:()=>node,timezone:()=> 'UTC'});
  surface.active=true;surface.reset();assert.equal(calls.length,0,'normal page opening never queries presence history');
  $('presence-history').open=true;$('presence-history').listeners.toggle();await settle();
  assert.equal(calls.length,1);assert.equal(calls[0].path,'activity/query');assert.equal(calls[0].input.view,'gpu_presence_history');
  assert.equal($('presence-history-list').children.length,1);assert.match($('presence-history-list').children[0].children[0].textContent,/GPU 1.*已重新出现/);assert(!$('presence-history-older').hidden);
  result={...result,items:[{...item,index:0,outcome:'observation_gap',recovered_at:null,observation_lost_at:'2026-12-04T00:01:00Z'}],next_before_seq:null,next_before_gpu_uuid:null};
  await $('presence-history-older').listeners.click();assert.equal(calls[1].input.before_seq,'9');assert.equal(calls[1].input.before_gpu_uuid,'original-device');assert.equal($('presence-history-list').children.length,2);assert($('presence-history-older').hidden);
  assert.match($('presence-history-list').children[1].children[0].textContent,/观测中断/);
  result={...result,tracking_started:false,items:[],last_confirmed_at:null};await $('presence-history-refresh').listeners.click();assert.match($('presence-history-note').textContent,/尚未开始/);assert.equal($('presence-history-list').children.length,0);
  result={...result,tracking_started:true,items:[item]};deferred=true;const pending=$('presence-history-refresh').listeners.click();await settle();assert(busy);node='node-b';surface.reset();busy=false;deferred({json:async()=>structuredClone(result)});deferred=null;await pending;
  assert.equal($('presence-history-list').children.length,0,'a late response cannot return after changing nodes or clearing a session');
  failure=true;await $('presence-history-refresh').listeners.click();assert.equal($('presence-history-list').children.length,0);assert($('presence-history-older').hidden);assert.match($('presence-history-note').textContent,/未加载/);
  failure=false;surface.active=false;await $('presence-history-refresh').listeners.click();assert.equal(calls.length,5,'inactive archive pages do not query or poll');
  assert(calls.every(value=>!('owner_id' in value.input) && !('agent_id' in value.input)));
  surface.active=true;
  const source={seq:'9007199254740993',observed_at:item.first_missing_at};
  const group={gpu_uuid:item.gpu_uuid,index:1,first_source:source,last_source:source,first_compute_observed_at:item.first_missing_at,last_compute_observed_at:item.first_missing_at,state:'unknown',reason:'COMPONENT_TIME_STALE',boundary:'RANGE_START',distinct_compute_samples:1,repeated_compute_envelopes:0,envelopes:1};
  result={node_id:node,source_retention:{retired_through_seq:'9007199254740992'},requested_after_seq:'9007199254740992',selected_through_seq:'9007199254740995',highest_committed_seq:'9007199254740995',last_read_seq:source.seq,source_packets:1,range_complete:false,missing_seq:'9007199254740994',gaps:[],rule:{max_gap_seconds:45},read_at:item.recovered_at,groups:[group,{...group,index:0,first_compute_observed_at:item.previous_present_at}]};
  $('activity-limit').value='128';
  await surface.load();
  assert.match($('activity-range').textContent,/00:00:00.*00:00:15/);
  assert.doesNotMatch($('activity-range').textContent,/seq/);
  assert.match($('activity-sequences').textContent,/9007199254740993.*9007199254740994/);
  assert(!$('activity-retention').hidden && !$('activity-quality').hidden);
  const row=$('activity-rows').children[0];
  assert.equal(row.children[1].textContent,'未知');
  assert.equal(row.children[4].children[0].tagName,'details');
  assert.match(row.children[4].children[0].children[3].textContent,/9007199254740993/);
  result={...result,groups:[],missing_seq:null,source_packets:0,range_complete:true,requested_after_seq:source.seq};
  await surface.load();
  assert.equal($('activity-coverage').textContent,'暂无上报');
  assert($('activity-retention').hidden && $('activity-quality').hidden);
  assert(!$('activity-empty').hidden);
  surface.reset();assert.equal($('activity-sequences').textContent,'');
  deferred=true;const previous=surface.load();await settle();
  const last=calls.at(-1);
  assert(surface.reading && busy);
  assert(surface.cancel());assert(last.controller.signal.aborted);
  assert(!busy && !surface.reading);
  const late=deferred;deferred=null;
  $('activity-limit').value='256';$('activity-limit').listeners.change();await settle();
  assert.equal(calls.at(-1).input.max_messages,256);
  assert.equal(calls.at(-1).input.through_seq,null);
  late({json:async()=>({...result,node_id:'old-node'})});await previous;
  assert.equal($('activity-title').textContent,node+' · 进程状态');
}
console.log('GPU presence: lazy authorized-history reads, complete simultaneous-card cursors, unknown continuity, inactive pages and cleared-session replies passed');
