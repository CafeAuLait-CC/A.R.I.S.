import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.checked=false;this.classList={toggle(){}};}
  append(...v){this.children.push(...v);}
  replaceChildren(...v){this.children=v;}
  setAttribute(){}
  addEventListener(event,callback){this.listeners[event]=callback;}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
const localDateInput=value=>{const date=new Date(value);return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,19);};
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[]};
  class Clock extends Date {static now(){return Date.parse('2026-12-18T12:00:00Z');}}
  vm.runInNewContext(layout.workbench,{window,document,Date:Clock,Intl,Option:class extends Element{constructor(text,value){super('option');this.textContent=text;this.value=value;}}});
  const session={epoch:1,session:{nodes:['node-a'],maintenance_calendar_available:false}};
  const coverage={start_at:'2026-11-19T00:00:00Z',end_at:'2026-11-26T00:00:00Z'};
  const response=()=>({node_id:'node-a',devices:[{gpu_uuid:'GPU-a',index:0,model:'A6000',reference:{revision:0,fingerprint:'a'.repeat(64)},source:'configuration',snapshot:{gpu_uuid:'GPU-a',coverage,windows:[]}}],history:[]});
  const calls=[],intents=[];let delayed=null,fixture=response;
  const surface=window.ARISMaintenanceCalendar({$,request:async(...args)=>{calls.push(args);return delayed?new Promise(resolve=>{delayed=resolve;}):fixture();},begin:(...args)=>intents.push(args),session:()=>session,held:()=>false,localDateInput});
  $('maintenance-node').value='node-a';surface.controls();surface.open();assert.equal(calls.length,0);assert($('open-maintenance').hidden);
  session.session.maintenance_calendar_available=true;surface.open();await settle();
  assert.equal(calls.length,1);assert.equal(calls[0][4],'application/vnd.aris.maintenance-calendar+json');
  assert.equal($('maintenance-end').value,localDateInput(coverage.end_at),'existing known range is retained without extension');
  assert(!$('maintenance-reviewed').checked,'the operator must explicitly review the range');
  $('maintenance-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,0);assert($('maintenance-message').textContent.includes('核对'));
  $('add-maintenance-window').listeners.click();const row=$('maintenance-windows').children[0];
  row.children[0].children[0].value=localDateInput('2026-11-20T01:00:00Z');row.children[1].children[0].value=localDateInput('2026-11-20T02:00:00Z');
  $('maintenance-reviewed').checked=true;$('maintenance-form').listeners.submit({preventDefault(){}});
  assert.equal(intents.length,1);assert.equal(calls.length,1,'local confirmation creates no command request');
  assert.equal(intents[0][0],'maintenance.publish_calendar');assert.equal(intents[0][4].scope.id,'node-a');
  assert.equal(intents[0][1].windows.length,1);assert.deepEqual(JSON.parse(JSON.stringify(intents[0][1].targets)),[{gpu_uuid:'GPU-a',expected:{revision:0,fingerprint:'a'.repeat(64)}}]);
  assert(intents[0][4].lines.at(-1).includes('已有预约'));
  surface.clear();surface.open();await settle();$('cancel-maintenance').listeners.click();assert.equal(intents.length,1);
  const renew=$('maintenance-extend-week'),review=$('maintenance-reviewed'),end=$('maintenance-end');
  const instant=new Date(Clock.now());instant.setHours(12,0,0,0);
  const at=days=>{const d=new Date(instant);d.setDate(d.getDate()+days);return d.toISOString();};
  const current={start_at:at(-2),end_at:at(2)};
  const downtime={start_at:at(-1),end_at:at(0)};
  const live=()=>{
    const day=response();day.node_id='node-b';day.devices[0].snapshot={gpu_uuid:'GPU-a',coverage:current,windows:[downtime]};
    return day;
  };
  session.session.nodes.push('node-b');$('calendar-node').value='node-b';fixture=live;
  surface.open();await settle();
  assert.equal(calls.at(-1)[1].node_id,'node-b');assert.equal($('maintenance-node').value,'node-b');
  assert(!renew.hidden);assert.equal(end.value,localDateInput(at(2)));
  review.checked=true;const previousCalls=calls.length;renew.listeners.click();
  assert.equal(end.value,localDateInput(at(9)));assert(renew.hidden);assert(!review.checked);
  assert.equal($('maintenance-start').value,localDateInput(at(-2)));
  assert.equal(calls.length,previousCalls);assert.equal(intents.length,1);
  renew.listeners.click();assert.equal(end.value,localDateInput(at(9)),'cannot accumulate weeks');
  $('maintenance-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,1);
  review.checked=true;$('maintenance-form').listeners.submit({preventDefault(){}});
  assert.equal(intents.length,2);const [,parameters,,,reviewCard]=intents.at(-1);
  assert.equal(parameters.node_id,'node-b');assert.equal(Date.parse(parameters.coverage.end_at),Date.parse(at(9)));
  assert.equal(parameters.windows.length,1);
  assert.equal(Date.parse(parameters.windows[0].start_at),Date.parse(downtime.start_at));
  assert.equal(Date.parse(parameters.windows[0].end_at),Date.parse(downtime.end_at));
  assert(reviewCard.lines.some(line=>line.includes('原截止时间')));
  surface.clear();surface.open();await settle();review.checked=true;end.value=localDateInput(at(3));
  $('maintenance-form').listeners.input({target:end});assert(renew.hidden);assert(!review.checked);
  renew.listeners.click();assert.equal(end.value,localDateInput(at(3)),'manual edits take priority');
  for(const coverage of [null,{start_at:at(-4),end_at:at(-1)},{start_at:at(1),end_at:at(3)},
                          {start_at:at(-1),end_at:at(2).replace('.000Z','.000001Z')}]){
    fixture=()=>{const d=live();d.devices[0].snapshot=coverage?{coverage,windows:[]}:null;return d;};
    surface.clear();surface.open();await settle();assert(renew.hidden);
  }
  fixture=()=>{const d=live();d.devices.push({...d.devices[0],gpu_uuid:'GPU-b',index:1,snapshot:null});return d;};
  surface.clear();surface.open();await settle();assert(renew.hidden);
  fixture=live;surface.clear();surface.open();await settle();session.epoch++;
  renew.listeners.click();assert.equal(end.value,localDateInput(at(2)));
  review.checked=true;$('maintenance-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,2);
  delayed=true;surface.open();await settle();surface.clear();session.epoch++;delayed(response());await settle();
  assert($('maintenance-form').hidden);assert.equal($('maintenance-current').children.length,0,'late reads cannot restore a previous login');
}
console.log('Maintenance: admin-only lazy reads, explicit reviewed range, local confirmation, cancellation and stale-login cleanup passed');
