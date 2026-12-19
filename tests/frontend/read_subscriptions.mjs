import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.classList={toggle(){}};}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;}
  setAttribute(){}
  addEventListener(name,callback){this.listeners[name]=callback;}
  showModal(){this.open=true;}
  close(){this.open=false;this.listeners.close?.();}
  reset(){}
}
const settle=async()=>{for(let i=0;i<6;i++)await new Promise(setImmediate);};
const localDateInput=value=>{const date=new Date(value);return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,19);};
const walk=item=>item.children.flatMap(child=>child instanceof Element?[child,...walk(child)]:[]);
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[]};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,structuredClone,crypto:{randomUUID:()=> '00000000-0000-4000-8000-000000000002'}});
  $('scheduled-query-form').reset=()=>{for(const id of ['scheduled-query-first','scheduled-query-until'])$(id).value='';$('scheduled-query-repeat').value='daily';};
  const manifest=layout.workflow_manifests.find(m=>m.plugin_id==='plugin.aris.node_status');
  const original={manifest,fingerprint:'a'.repeat(64),parameters:{node_id:'node-a'},labels:['节点：node-a']};
  let selected=structuredClone(original),held=false,delayed=null,corrupt=false,staleVersion=false,historyError=false,historyCorrupt=false,wrongNotify=false;
  const state={epoch:1,session:{scheduled_queries_available:true}},calls=[],intents=[];
  const row={id:'00000000-0000-4000-8000-000000000001',source:{plugin_id:manifest.plugin_id,version:manifest.version,fingerprint:original.fingerprint,revision:0},name:'GPU 状态',parameters:{node_id:'node-a'},repeat:{frequency:'daily',timezone:'UTC',until:null},first_at:new Date().toISOString(),state:'active',version:7,next_due_at:new Date(Date.now()+600000).toISOString(),skipped:0,reason:null,last_result:{state:'ready',scheduled_for:new Date().toISOString(),delivery_state:'delivered',content:{summary:'node-a：未知',context:['查询于今天']}}};
  const page=()=>({subscriptions:[structuredClone(row)],next_before:null});
  const opened=[];
  const surface=window.ARISReadSubscriptions({$,openUpdatedTemplate:async(source,current,supported)=>{
    assert(current());assert(supported(manifest));opened.push(source.plugin_id);return true;
  },request:async(path,payload)=>{
    calls.push(payload);if(delayed)return new Promise(resolve=>{delayed=resolve;});
    if(payload.intent==='read_workflow_subscriptions')return page();
    if(payload.intent==='read_workflow_subscription_results'){
      if(historyError)throw Object.assign(Error('Forbidden'),{status:403});
      const older=payload.request.before_ordinal===0;
      return {subscription_id:historyCorrupt?'other-plan':row.id,name:row.name,timezone:row.repeat.timezone,next_before_ordinal:older?null:0,read_at:new Date().toISOString(),results:older?[]:[{state:'ready',scheduled_for:new Date().toISOString(),read_at:new Date().toISOString(),delivery_state:'uncertain',content:{summary:'<b>保存时为未知</b>',context:['采样尚不可用']}},{state:'ready',scheduled_for:new Date().toISOString(),reason:'READ_ACCESS_CHANGED',content:null}]};
    }
    if(payload.intent==='preview_reschedule_read_subscription'){
      const input=payload.request;return {command:'plugin.reschedule_read_subscription',previous:{...structuredClone(row),...(staleVersion?{version:8}:{})},request:{previous:input.previous,...(input.upgrade?{upgrade:structuredClone(row.upgrade)}:{}),replacement:{id:input.replacement_id,source:input.upgrade?.source || row.source,parameters:corrupt?{node_id:'node-b'}:row.parameters,notify:wrongNotify?"always":input.notify,first_at:input.first_at,repeat:input.repeat}}};
    }
    const input=payload.request;return {command:'plugin.create_read_subscription',name:'GPU 状态',request:{id:input.id,source:{plugin_id:input.workflow.plugin_id,version:input.workflow.version,fingerprint:input.workflow.fingerprint,revision:0},parameters:corrupt?{node_id:'node-b'}:input.workflow.parameters,notify:wrongNotify?"always":input.notify,first_at:input.first_at,repeat:input.repeat}};
  },begin:(...args)=>intents.push(args),session:()=>state,held:()=>held,localDateInput,selection:()=>selected});
  surface.configure(true);assert.equal(calls.length,0,'Opening the page does not query schedules or run workflows');
  assert(!$('workspace-schedule').hidden);
  $('workspace-schedule').listeners.click();assert($('scheduled-query-dialog').open);
  assert($('scheduled-query-name').textContent.includes('节点：node-a'));
  assert($('scheduled-query-timezone').textContent.includes(Intl.DateTimeFormat().resolvedOptions().timeZone));
  const first=$('scheduled-query-first'),until=$('scheduled-query-until'),preview=$('scheduled-query-preview');
  $('scheduled-query-monday').listeners.click();
  assert.equal(new Date(first.value).getDay(),1);assert.equal(new Date(first.value).getHours(),9);
  assert.match(preview.textContent,/周一/);
  until.value='2020-01-01';until.listeners.input();assert.match(preview.textContent,/早于/);
  await $('scheduled-query-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,0);
  until.value=until.min;until.listeners.input();assert.match(preview.textContent,/仅执行一次/);
  until.value='';
  const saturday=new Date(first.value);saturday.setDate(saturday.getDate()+5);first.value=localDateInput(saturday);
  $('scheduled-query-repeat').value='weekdays';$('scheduled-query-repeat').listeners.input();
  assert.match(preview.textContent,/周一至周五/);
  await $('scheduled-query-form').listeners.submit({preventDefault(){}});
  $('scheduled-query-close').listeners.click();assert.equal(calls.length,0);assert.equal(intents.length,0);
  assert.equal(preview.textContent,'');
  $('workspace-schedule').listeners.click();$('scheduled-query-form').listeners.submit({preventDefault(){}});await settle();
  assert.equal(calls.length,1);assert.equal(calls[0].intent,'preview_read_subscription');
  assert.equal(intents.length,1);const [command,parameters,,,review]=intents[0];
  assert.equal(command,'plugin.create_read_subscription');assert.equal(parameters.source.fingerprint,original.fingerprint);
  assert.equal(parameters.parameters.node_id,'node-a');assert(review.lines.some(line=>line.includes('私信本人')));
  assert(!$('scheduled-query-dialog').open);assert.equal(calls.length,1,'Local review does not save a command');
  held=true;await review.onSaved();assert.equal(calls.length,2);held=false;surface.controls();
  const summary=walk($('scheduled-query-list')).find(e=>e.textContent==='node-a：未知');assert(summary,'Stored unknown remains readable plain text');
  walk($('scheduled-query-list')).find(e=>e.tagName==='button' && e.textContent==='停止').listeners.click();
  assert.equal(intents.at(-1)[0],'plugin.stop_read_subscription');assert.equal(intents.at(-1)[1].expected_version,7);assert.equal(calls.length,2,'Stopping first opens local review');
  corrupt=true;$('workspace-schedule').listeners.click();$('scheduled-query-form').listeners.submit({preventDefault(){}});await settle();
  assert.equal(intents.length,2,'A changed parameter from the preview cannot be confirmed with the original label');
  assert($('scheduled-query-editor-status').textContent.includes('无法核对'));$('scheduled-query-close').listeners.click();
  corrupt=false;
  const change=()=>walk($('scheduled-query-list')).find(e=>e.tagName==='button' && e.textContent==='修改安排');
  const beforeEditCalls=calls.length;change().listeners.click();assert($('scheduled-query-dialog').open);
  assert($('scheduled-query-timezone').textContent.includes('保持 UTC'));$('scheduled-query-close').listeners.click();
  assert.equal(calls.length,beforeEditCalls,'Closing an editor does not change an existing schedule');
  change().listeners.click();$('scheduled-query-repeat').value='weekly';$('scheduled-query-form').listeners.submit({preventDefault(){}});await settle();
  assert.equal(calls.at(-1).intent,'preview_reschedule_read_subscription');assert.equal(intents.length,3);
  const revised=intents.at(-1);assert.equal(revised[0],'plugin.reschedule_read_subscription');assert.equal(revised[1].previous.expected_version,7);
  assert.equal(revised[1].replacement.repeat.timezone,'UTC');assert.equal(revised[1].replacement.parameters.node_id,'node-a');
  assert(revised[4].lines.some(text=>text.includes('原安排')) && revised[4].lines.some(text=>text.includes('新安排')));
  assert.equal(calls.length,beforeEditCalls+1,'Rescheduling first opens local review, without saving');
  held=true;await revised[4].onSaved();held=false;surface.controls();
  staleVersion=true;change().listeners.click();$('scheduled-query-form').listeners.submit({preventDefault(){}});await settle();
  assert.equal(intents.length,3,'A changed old schedule cannot be confirmed against a stale editor');
  $('scheduled-query-close').listeners.click();staleVersion=false;
  const resultsButton=()=>walk($('scheduled-query-list')).find(e=>e.tagName==='button' && e.textContent==='查询结果');
  const beforeHistory=calls.length,beforeIntents=intents.length;
  resultsButton().listeners.click();await settle();
  assert($('scheduled-query-results-dialog').open);assert.equal(calls.length,beforeHistory+1);
  assert.equal(calls.at(-1).intent,'read_workflow_subscription_results');assert.equal(calls.at(-1).request.id,row.id);
  const resultText=()=>walk($('scheduled-query-results-list')).map(e=>e.textContent).filter(Boolean).join('\n');
  assert(resultText().includes('<b>保存时为未知</b>'),'Saved content stays plain text, without interpreting HTML');
  assert(resultText().includes('发送结果待确认，不会自动重发'));
  assert(resultText().includes('读取权限或查询定义已变化'));
  assert(resultText().includes('实际读取于'));
  assert.equal(intents.length,beforeIntents,'Reading saved results never opens a write confirmation');
  assert(!$('scheduled-query-results-pages').hidden);
  assert(!$('scheduled-query-results-next').disabled,'Zero is a valid keyset cursor');
  $('scheduled-query-results-next').listeners.click();await settle();assert.equal(calls.at(-1).request.before_ordinal,0);
  assert($('scheduled-query-results-next').disabled);assert(!$('scheduled-query-results-previous').disabled);
  assert($('scheduled-query-results-status').textContent.includes('还没有'));
  $('scheduled-query-results-previous').listeners.click();await settle();assert(!('before_ordinal' in calls.at(-1).request));
  historyError=true;$('scheduled-query-results-refresh').listeners.click();await settle();
  assert.equal($('scheduled-query-results-list').children.length,0,'Revoked access clears previously visible content');
  assert($('scheduled-query-results-status').textContent.includes('无法查看'));historyError=false;
  historyCorrupt=true;$('scheduled-query-results-refresh').listeners.click();await settle();
  assert.equal($('scheduled-query-results-list').children.length,0,'A response for a different plan is not shown');historyCorrupt=false;
  delayed=true;$('scheduled-query-results-refresh').listeners.click();await settle();const lateResult=delayed;
  $('scheduled-query-results-close').listeners.click();lateResult({subscription_id:row.id,results:[]});await settle();
  assert(!$('scheduled-query-results-dialog').open && !$('scheduled-query-results-list').children.length,'Closing prevents a late result from reopening the dialog');delayed=null;
  resultsButton().listeners.click();await settle();assert(resultText().includes('保存时为未知'));
  $('scheduled-query-results-close').listeners.click();assert.equal($('scheduled-query-results-list').children.length,0);
  delayed=true;resultsButton().listeners.click();await settle();const signedOutResult=delayed;
  surface.clear();state.epoch++;signedOutResult({subscription_id:row.id,results:[]});await settle();delayed=null;
  assert(!$('scheduled-query-results-dialog').open && !$('scheduled-query-results-list').children.length);
  const beforeList=calls.length;
  await surface.present();assert.equal(calls.length,beforeList);
  surface.configure(true);await surface.present();
  assert.equal(calls.length,beforeList+1);assert.equal(calls.at(-1).intent,'read_workflow_subscriptions');
  assert(!$('scheduled-query-browser').hidden);assert($('scheduled-query-pages').hidden);
  assert($('scheduled-query-results-pages').hidden);
  delayed=true;const listRetry=surface.present();
  assert.equal($('scheduled-query-list').children.length,0);
  delayed({subscriptions:null});await listRetry;delayed=null;
  assert.match($('scheduled-query-status').textContent,/暂时无法读取计划/);
  await surface.present();
  const baseline=intents.length;
  const notify=$('scheduled-query-notify'),note=$('scheduled-query-notify-note');
  const submit=async()=>{ $('scheduled-query-form').listeners.submit({preventDefault(){}});await settle(); };
  $('workspace-schedule').listeners.click();assert.equal(notify.value,'always');assert(note.hidden);
  notify.value='on_change';notify.listeners.change();assert(!note.hidden);
  wrongNotify=true;await submit();assert.equal(intents.length,baseline,'A different notification preference must not reach confirmation');
  wrongNotify=false;await submit();assert.equal(intents.length,baseline+1);
  assert.equal(intents.at(-1)[1].notify,'on_change');assert(intents.at(-1)[4].lines.some(line=>line.includes('仅摘要变化时通知')));
  row.notify='on_change';row.last_result.reason='SUMMARY_UNCHANGED';row.last_result.delivery_state=null;
  await intents.at(-1)[4].onSaved();
  const rendered=walk($('scheduled-query-list')).map(e=>e.textContent).filter(Boolean).join(' ');
  assert(rendered.includes('仅摘要变化时通知') && rendered.includes('摘要未变化，未发送') && !rendered.includes('已发送'));
  change().listeners.click();assert.equal(notify.value,'on_change');assert(!note.hidden);
  wrongNotify=true;await submit();assert.equal(intents.length,baseline+1);
  wrongNotify=false;notify.value='always';notify.listeners.change();assert(note.hidden);await submit();
  assert.equal(intents.at(-1)[1].replacement.notify,'always');
  assert(intents.at(-1)[4].lines.some(line=>line.includes('每次查询后通知')));
  const refresh=async()=>{$('scheduled-query-refresh').listeners.click();await settle();};
  const cardText=()=>walk($('scheduled-query-list')).map(e=>e.textContent).join(' ');
  const upgradeButton=()=>walk($('scheduled-query-list')).find(e=>e.textContent==='按新版安排');
  row.source={...row.source,revision:1,plugin_id:'plugin.fixture.status'};
  row.source_issue='unavailable';await refresh();
  assert(!upgradeButton() && !change() && resultsButton() && cardText().includes('暂不可用'));
  const openTemplate=()=>walk($('scheduled-query-list')).find(e=>e.textContent==='打开新版模板');
  assert(!openTemplate());
  row.source_issue='incompatible';await refresh();
  assert(!upgradeButton() && !change() && cardText().includes('选择新版'));
  const open=openTemplate(),total=intents.length;
  $('workspace-schedule').listeners.click();$('scheduled-query-close').listeners.click();
  held=true;await open.listeners.click();held=false;assert.equal(opened.length,0);
  await open.listeners.click();assert.deepEqual(opened,[row.source.plugin_id]);assert.equal(total,intents.length);
  delete row.source_issue;
  row.upgrade={name:'新版状态',source:{...row.source,revision:2,version:'2.0.0',fingerprint:'b'.repeat(64)}};
  await refresh();assert(upgradeButton() && !change() && !cardText().includes('下次 '));
  assert(!openTemplate());await open.listeners.click();assert.equal(opened.length,1);
  const previousCount=intents.length;
  upgradeButton().listeners.click();assert($('scheduled-query-name').textContent.includes('新版状态'));
  row.upgrade.source.revision=3;await submit();
  assert.equal(intents.length,previousCount,'A changed target after preview must block confirmation');
  $('scheduled-query-close').listeners.click();await refresh();upgradeButton().listeners.click();await submit();
  assert.equal(intents.length,previousCount+1);
  assert.equal(intents.at(-1)[1].replacement.source.revision,3);
  assert.equal(intents.at(-1)[1].upgrade.name,'新版状态');
  assert(intents.at(-1)[4].lines.some(line=>line.includes('新版状态') && line.includes('2.0.0')));
  row.upgrade.source.version=row.source.version;await refresh();
  assert(cardText().includes('已重新启用'));
  selected={...original,manifest:{...manifest,permissions:['nova.reminders.create_preview']}};surface.controls();assert($('workspace-schedule').hidden);
  selected=original;surface.controls();delayed=true;$('scheduled-query-refresh').listeners.click();await settle();
  const resolvePage=delayed;delayed=null;
  assert($('scheduled-query-refresh').disabled);
  assert(!$('workspace-schedule').disabled);
  $('workspace-schedule').listeners.click();assert($('scheduled-query-dialog').open);
  const firstValue=first.value;
  resolvePage(page());await settle();
  assert.equal(first.value,firstValue);assert($('scheduled-query-dialog').open);
  assert(!$('scheduled-query-refresh').disabled);
  $('scheduled-query-close').listeners.click();
  delayed=true;$('scheduled-query-refresh').listeners.click();await settle();
  surface.clear();state.epoch++;delayed(page());await settle();assert($('scheduled-query-section').hidden);assert.equal($('scheduled-query-list').children.length,0);
}
console.log('Scheduled queries: lazy own reads, exact confirmed calendar replacement, bounded saved results, keyset zero cursor, delivery uncertainty, hidden/revoked facts, close/session cleanup, plain unknowns and unsupported actions passed');
