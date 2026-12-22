import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(){this.children=[];this.listeners={};this.value='';this.hidden=false;this.textContent='';this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  setAttribute(){}
  removeAttribute(name){delete this[name];}
  addEventListener(name,fn){this.listeners[name]=fn;}
  scrollIntoView(){}
}
const content=node=>[node.textContent,...node.children.map(content)].join(' ');
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const document={createElement:()=>new Element(),getElementById:$,querySelectorAll:()=>[],addEventListener(){}};
  const window={},scheduled=new Set();
  let clock=Date.parse('2026-11-29T06:02:00Z');
  class Clock extends Date {static now(){return clock;}}
  vm.runInNewContext(layout.workbench,{window,document,structuredClone,AbortController,Date:Clock,setTimeout(fn){scheduled.add(fn);return fn;},clearTimeout(fn){scheduled.delete(fn);},Option:function(label,value){const node=new Element();node.textContent=label;node.value=value;return node;}});
  let value={node_id:'node-a',owner_id:'owner',state:'unlimited',mode:'enforced',source_version:2,quota_role:'fixture-role',assessed_at:'2026-11-29T06:00:00Z',period:{start_at:'2026-11-23T07:00:00Z',end_at:'2026-11-30T07:00:00Z'},limit:{kind:'unlimited'},recorded_weighted_gpu_seconds:null,recorded_balance:null};
  let calls=0, deferred=null, signal;
  let guard,alerts=0,canSchedule=true;
  const panel=window.ARISOwnQuota({$,openAlert:async(node,current)=>{assert.equal(node,'node-a');alerts++;guard=current;return true;},request:async(...args)=>{calls++;signal=args[5]?.signal;return deferred??value;},session:()=>({epoch:1,session:{actor:{user_id:'owner',timezone:'Asia/Tokyo'},usage_access:{nodes:[{node_id:'node-a',mine:true},{node_id:'node-b',mine:false,node:true}]},workspace_overview_available:true,scheduled_queries_available:canSchedule}}),held:()=>false});
  panel.configure(['node-a','node-b']);$('calendar-node').value='node-a';
  $('calendar-node').value='not-granted';
  assert.equal(panel.beginNavigation(),null);
  assert.equal(calls,0);
  $('calendar-node').value='node-a';
  const entering=panel.beginNavigation();await settle();
  assert.equal(calls,1);assert.equal($('own-quota-result').children.length,0);
  await panel.show(entering);assert.equal(calls,1);
  assert($('own-quota-picker').hidden);assert(!$('own-quota-panel').hidden);
  const refresh=$('own-quota-refresh');
  assert.match(refresh.title,/上次核对.*15:00:00/,'quota check time uses the account time zone');
  const link=$('own-quota-details');
  assert(!link.hidden && link.href.endsWith('#records?node=node-a&period=week'));
  let output=content($('own-quota-result'));
  const alert=$('own-quota-alert');assert(alert.hidden);
  assert.match(output,/不限额/);
  assert.match(output,/已记录用量 尚未评估/,'Unlimited quota does not fabricate zero actual usage');
  const detail=new Element();assert(panel.renderInto(detail,value));
  assert.match(content(detail),/权限、维护、冲突和并发/);
  assert.match(content(detail),/2026\/11\/23 16:00:00 \(GMT\+9\)/);
  assert.match(content(detail),/适用角色例外：fixture-role/);
  value={...value,state:'recorded_below_limit',limit:{kind:'limited',gpu_seconds:604800},recorded_weighted_gpu_seconds:{numerator:3600,denominator:1}};
  $('own-quota-refresh').listeners.click();await settle();
  output=content($('own-quota-result'));
  assert.match(output,/已记录用量 1 \/ 168 GPU 小时/);
  assert.equal($('own-quota-result').children[2].max,604800);
  assert.equal($('own-quota-result').children[2].value,3600);
  assert(!alert.hidden);
  await Promise.all([alert.listeners.click(),alert.listeners.click()]);
  assert.equal(alerts,1);assert(guard());
  canSchedule=false;assert(!guard());await alert.listeners.click();assert.equal(alerts,1);canSchedule=true;
  $('calendar-node').value='node-b';assert(!guard());$('calendar-node').value='node-a';
  assert.match(output,/剩余额度待核实/);
  assert.doesNotMatch(output,/不限额/,'Finite policies keep their own balance semantics');
  const shared=new Element();assert(panel.renderInto(shared,value));assert.match(content(shared),/完整剩余额度 尚未评估/);
  const foreign=new Element();assert(!panel.renderInto(foreign,{...value,owner_id:'other'}));assert.equal(foreign.children.length,0);assert(!panel.renderInto(foreign,{...value,node_id:'node-other'}));
  let finish;
  deferred=new Promise(resolve=>{finish=resolve;});
  const stale=$('own-quota-refresh').listeners.click();deferred=null;
  assert.match($('own-quota-status').textContent,/node-a.*正在读取额度/);
  assert.equal(refresh.title,'刷新额度');
  value={...value,node_id:'node-b',recorded_balance:{
    captured_uncertainty_gpu_microseconds:3600000000,
    minimum_used_gpu_seconds:{numerator:7200,denominator:1},
    remaining_upper_bound_gpu_seconds:{numerator:597600,denominator:1},
    captured_remaining_lower_bound_gpu_seconds:{numerator:594000,denominator:1}}};
  $('calendar-node').value='node-b';await $('calendar-node').listeners.change();
  finish({...value,node_id:'node-a'});await stale;
  output=content($('own-quota-result'));
  assert.match(output,/node-b 已核实使用 2 \/ 168 GPU 小时/);
  assert.match(output,/预计剩余 165 – 166 GPU 小时/);
  assert.match(output,/部分时段待核实/);
  assert(link.hidden && !link.href,'node-wide permission alone does not provide a personal link');
  const compact=new Element();assert(panel.renderInto(compact,value));
  const [brief,details]=compact.children;
  assert.match(content(brief),/已核实使用 2 \/ 168 GPU 小时.*预计剩余 165 – 166 GPU 小时/);
  assert.doesNotMatch(content(brief),/采样|版本|角色/);
  assert.match(content(details),/查看计算依据/);assert(!details.open);
  const uncertain={...value,recorded_balance:{...value.recorded_balance,
    minimum_used_gpu_seconds:{numerator:1,denominator:10},
    remaining_upper_bound_gpu_seconds:{numerator:604799,denominator:1},
    captured_remaining_lower_bound_gpu_seconds:{numerator:598455,denominator:1}}};
  assert(panel.renderInto(compact,uncertain));
  assert.match(content(compact.children[0]),/已核实使用 < 0.001 .*预计剩余 166.2 – 168 GPU 小时/);
  assert.match(compact.children[0].children.at(-1).title,/166.237 – 168/);
  const idle={...uncertain,recorded_balance:{...uncertain.recorded_balance,
    minimum_used_gpu_seconds:{numerator:0,denominator:1},
    remaining_upper_bound_gpu_seconds:{numerator:604800,denominator:1}}};
  assert(panel.renderInto(compact,idle));
  assert.match(content(compact.children[0]),/已核实使用 0 .*节点部分时段待核实，差额未计入已用量/);
  const weighted={...value,recorded_balance:{...value.recorded_balance,
    model_weight_basis:'minimum_session_weight',captured_uncertainty_gpu_microseconds:0}};
  assert(panel.renderInto(compact,weighted));
  assert.match(content(compact.children[0]),/权重计时/);
  const exactBound={numerator:18,denominator:5};
  const sample={...value,recorded_balance:{...value.recorded_balance,
    remaining_upper_bound_gpu_seconds:exactBound,captured_remaining_lower_bound_gpu_seconds:exactBound}};
  assert(panel.renderInto(compact,sample));
  assert.match(content(compact.children[0]),/预计剩余 0.001 GPU 小时/);
  assert.doesNotMatch(content(compact.children[0]),/部分时段待核实/);
  sample.recorded_balance.remaining_upper_bound_gpu_seconds={numerator:1,denominator:10};
  sample.recorded_balance.captured_remaining_lower_bound_gpu_seconds=null;
  assert(panel.renderInto(compact,sample));
  assert.match(content(compact.children[0]),/最多剩余 0.001 GPU 小时/);
  assert.match(content(compact.children[0]),/实际剩余可能更少/);
  assert.doesNotMatch(output,/采样|版本|node-a/);
  $('calendar-node').value='denied';await $('calendar-node').listeners.change();
  assert($('own-quota-panel').hidden);
  panel.leave();const before=calls;
  $('calendar-node').value='node-b';await $('calendar-node').listeners.change();assert.equal(before,calls);
  $('calendar-body').hidden=true;$('own-quota-node').value='node-b';
  await panel.show();assert(!$('own-quota-picker').hidden);assert.match(content($('own-quota-result')),/node-b/);
  const now=clock=Date.now();
  value={...value,assessed_at:new Date(now-1000).toISOString(),period:{start_at:new Date(now-5000).toISOString(),end_at:new Date(now+60000).toISOString()}};
  await panel.show();assert.equal(scheduled.size,1);panel.leave();assert.equal(scheduled.size,0);
  deferred=new Promise(resolve=>{finish=resolve;});
  const count=calls,first=panel.show();
  assert.match(content($('own-quota-result')),/node-b 已核实使用/);
  assert.match($('own-quota-status').textContent,/上次结果/);
  panel.leave();const second=panel.show();
  assert.equal(calls,count+1,'a second visit to the same node joins the pending request');
  finish({...value,owner_id:'other'});await Promise.all([first,second]);
  assert.equal($('own-quota-result').children.length,0);
  assert.match($('own-quota-status').textContent,/重试/);assert.equal(refresh.title,'刷新额度');
  deferred=null;const reread=panel.show();assert.equal($('own-quota-result').children.length,0);await reread;
  panel.invalidate();
  const fresh=panel.show();assert.equal($('own-quota-result').children.length,0);await fresh;
  value={...value,period:{...value.period,end_at:new Date(now-1).toISOString()}};
  await panel.show();
  const attempts=calls,expired=panel.show();assert.equal($('own-quota-result').children.length,0);await expired;
  assert.equal(calls,attempts+2,'one bounded retry for a previous week');
  assert.equal($('own-quota-result').children.length,0);
  assert.match($('own-quota-status').textContent,/无法核实本周/);
  const lastWeek={...value,period:{...value.period,end_at:new Date(now+100).toISOString()}};
  deferred=new Promise(resolve=>{finish=resolve;});
  const crossing=calls,prior=panel.show();
  panel.leave();clock=now+100;
  const next=panel.show(panel.beginNavigation());
  assert.equal(calls,crossing+1,'navigation joins the earlier pending request');
  value={...value,state:'unlimited',limit:{kind:'unlimited'},recorded_balance:null,
    assessed_at:new Date(clock).toISOString(),period:{start_at:lastWeek.period.end_at,end_at:new Date(clock+60000).toISOString()}};
  deferred=null;finish(lastWeek);await Promise.all([prior,next]);
  assert.equal(calls,crossing+2,'only a new-week value can render');
  assert.match(content($('own-quota-result')),/不限额/);
  value={...value,period:{...value.period,start_at:new Date(clock+5000).toISOString()}};
  await panel.show();
  assert.equal(calls,crossing+3,'no repeated requests for a future period');
  assert.equal($('own-quota-result').children.length,0);
  panel.clear();assert.equal($('own-quota-result').children.length,0);
  assert(!panel.renderInto(foreign,value),'a cleared scope cannot render a stale workflow quota');
  panel.clear();panel.configure(['node-a']);
  const live=clock=Date.now();
  value={...value,owner_id:'owner',node_id:'node-a',state:'unlimited',limit:{kind:'unlimited'},recorded_balance:null,
    assessed_at:new Date(live).toISOString(),period:{start_at:new Date(live-60000).toISOString(),end_at:new Date(live+60000).toISOString()}};
  deferred=null;
  const beforeReads=calls;
  assert.equal(await panel.snapshot('node-b'),null);assert.equal(calls,beforeReads);
  const [read1,read2]=await Promise.all([panel.snapshot('node-a'),panel.snapshot('node-a')]);
  assert.equal(calls,beforeReads+1);
  assert.notEqual(read1.strip,read2.strip);assert.match(content(read1.strip),/不限额/);
  $('own-quota-node').value='node-a';
  const afterAssistant=panel.show();
  assert.match($('own-quota-status').textContent,/上次结果/);
  assert.equal(calls,beforeReads+2,'a preview never replaces the live check');
  await afterAssistant;
  const beforeWake=calls;
  document.hidden=true;clock=live+60001;
  for(const timer of [...scheduled])timer();
  await panel.resume();assert.equal(calls,beforeWake,'no weekly read in a hidden tab');
  assert.equal($('own-quota-result').children.length,0,'never present last week as this week');
  assert.equal(refresh.title,'刷新额度');
  value={...value,assessed_at:new Date(clock).toISOString(),period:{
    start_at:value.period.end_at,end_at:new Date(clock+604800000).toISOString()}};
  document.hidden=false;
  await panel.resume();assert.equal(calls,beforeWake+1,'a missed week boundary refreshes on return');
  assert.match(content($('own-quota-result')),/不限额/);
  deferred=new Promise(resolve=>{finish=resolve;});
  const waiting=panel.show();
  clock+=11999;await panel.resume();assert.equal(calls,beforeWake+2);
  clock++;deferred=null;
  await panel.resume();assert.equal(calls,beforeWake+3,'a suspended fetch is replaced on return');
  finish({...value,owner_id:'other'});await waiting;
  assert.match(content($('own-quota-result')),/不限额/);
  // A browser can deliver the overdue response (or its timeout) before
  // visibilitychange has finished checking the session on return.
  for(const timeout of [false,true]){
    let fail;
    deferred=new Promise((resolve,reject)=>{finish=resolve;fail=reject;});
    const reading=panel.show(),beforeExpiry=calls;
    document.hidden=true;clock+=12000;
    if(timeout)fail(Error('timeout'));else finish(value);
    await reading;
    assert.equal($('own-quota-result').children.length,0,'expired reads must not render');
    deferred=null;document.hidden=false;
    await panel.resume();
    assert.equal(calls,beforeExpiry+1,'no one-minute cooldown after a background timeout');
    assert.match(content($('own-quota-result')),/不限额/);
  }
  const beforeLeave=calls;
  panel.leave();clock+=61000;await panel.resume();assert.equal(calls,beforeLeave);
  clock=live;
  value={...value,assessed_at:new Date(live).toISOString(),period:{
    start_at:new Date(live-60000).toISOString(),end_at:new Date(live+60000).toISOString()}};
  const remember=panel.livePreview();
  panel.invalidate();
  assert.equal(remember(value),false);
  assert.equal(panel.livePreview()({...value,owner_id:'other'}),false);
  const noPreview=panel.show();assert.equal($('own-quota-result').children.length,0);await noPreview;
  panel.invalidate();
  panel.livePreview()(value);
  panel.livePreview()({...value,assessed_at:new Date(live-5000).toISOString(),limit:{kind:'limited',gpu_seconds:3600}});
  const fromQuery=panel.show();
  assert.match(content($('own-quota-result')),/不限额/);
  await fromQuery;
  deferred=new Promise(resolve=>{finish=resolve;});
  const interrupted=panel.snapshot('node-a');panel.invalidate();finish(value);
  assert(signal.aborted,'invalidating permissions cancels outstanding reads');
  assert.equal(await interrupted,null);
  deferred=null;
  panel.leave();
  deferred=new Promise(resolve=>{finish=resolve;});
  const staleSnapshot=panel.snapshot('node-a'),oldSignal=signal;
  clock=live+12000;deferred=null;
  await panel.show();
  assert(oldSignal.aborted);
  finish({...value,state:'not_selected'});
  assert.equal(await staleSnapshot,null,'a late assistant response cannot invalidate a newer preview');
  const updated=panel.show();
  assert.match(content($('own-quota-result')),/不限额/);
  await updated;
  panel.leave();clock=live;
  // The first fetch started before the tab was backgrounded. Joining it does
  // not extend the deadline, even when the browser delayed the timeout handler.
  deferred=new Promise(resolve=>{finish=resolve;});
  const suspended=panel.show(),beforeReturn=calls;
  panel.leave();clock=live+11000;
  const returning=panel.beginNavigation();
  assert.equal(calls,beforeReturn);
  clock=live+12001;deferred=null;
  const resumed=panel.show(returning);
  assert.equal(calls,beforeReturn+1,'expired shared read must not delay a return visit');
  await resumed;
  finish({...value,owner_id:'someone-else'});await suspended;
  assert.match(content($('own-quota-result')),/不限额/);
  panel.leave();
  const prefetch=panel.beginNavigation();await settle();
  const beforeInvalidation=calls;
  panel.invalidate();await panel.show(prefetch);
  assert.equal(calls,beforeInvalidation+1,'policy invalidation discards the pending navigation result');
  panel.leave();
  panel.configure(['node-a','node-b']);$('own-quota-node').value='node-a';
  const wrongNode=panel.beginNavigation();await settle();
  $('own-quota-node').value='node-b';await panel.show(wrongNode);
  assert.equal(calls,beforeInvalidation+3);assert.equal($('own-quota-result').children.length,0);
  $('own-quota-node').value='node-a';
  value.owner_id='other';assert.equal(await panel.snapshot('node-a'),null);
  value.owner_id='owner';value.period.end_at=new Date(live-10).toISOString();assert.equal(await panel.snapshot('node-a'),null);

}
console.log('Own quota: explicit unlimited ceiling, independent unknown usage and unchanged finite balance passed');
