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
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,Option:class extends Element{constructor(text,value){super('option');this.textContent=text;this.value=value;}}});
  const session={epoch:1,session:{nodes:['node-a'],maintenance_calendar_available:false}};
  const coverage={start_at:'2026-11-19T00:00:00Z',end_at:'2026-11-26T00:00:00Z'};
  const response=()=>({node_id:'node-a',devices:[{gpu_uuid:'GPU-a',index:0,model:'A6000',reference:{revision:0,fingerprint:'a'.repeat(64)},source:'configuration',snapshot:{gpu_uuid:'GPU-a',coverage,windows:[]}}],history:[]});
  const calls=[],intents=[];let delayed=null;
  const surface=window.ARISMaintenanceCalendar({$,request:async(...args)=>{calls.push(args);return delayed?new Promise(resolve=>{delayed=resolve;}):response();},begin:(...args)=>intents.push(args),session:()=>session,held:()=>false,localDateInput});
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
  delayed=true;surface.open();await settle();surface.clear();session.epoch++;delayed(response());await settle();
  assert($('maintenance-form').hidden);assert.equal($('maintenance-current').children.length,0,'late reads cannot restore a previous login');
}
console.log('Maintenance: admin-only lazy reads, explicit reviewed range, local confirmation, cancellation and stale-login cleanup passed');
