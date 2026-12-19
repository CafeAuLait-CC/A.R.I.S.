import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.classList={toggle(){}};this.open=false;}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;}
  addEventListener(name,callback){this.listeners[name]=callback;}
  setAttribute(){}
  showModal(){this.open=true;}
  close(){this.open=false;this.listeners.close?.();}
}
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
const descendants=item=>item.children.flatMap(child=>child instanceof Element?[child,...descendants(child)]:[]);
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(value=>[value[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null};
  const fixed=Date.parse('2026-07-12T08:00:00Z');
  class Clock extends Date {static now(){return fixed;}}
  vm.runInNewContext(layout.workbench,{window,document,Intl,Date:Clock,crypto:{randomUUID:()=> '11111111-1111-4111-8111-111111111111'}});
  const state={epoch:1,session:{gpu_watch_nodes:['node-a'],actor:{timezone:'UTC'}}};
  const calls=[],intents=[];let held=false,defer=null,response={page:{items:[],next_before_id:null},delivery_state:'running'};
  const surface=window.ARISPersonalGpuWatches({$,session:()=>state,held:()=>held,request:async(...args)=>{calls.push(args);return defer?new Promise(resolve=>{defer=resolve;}):response;},begin:(...args)=>intents.push(args)});
  surface.configure(['node-a']);assert(!$('open-gpu-watches').hidden);assert.equal(calls.length,0,'opening the page does not load watch records');
  $('open-gpu-watches').listeners.click();await settle();assert.equal(calls.length,1);assert.equal(calls[0][0],layout.account+'/general');assert.equal(calls[0][4],'application/vnd.aris.gpu-watches+json');
  $('gpu-watch-node').value='node-a';$('gpu-watch-hours').value='4';
  $('gpu-watch-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,1);assert.equal(calls.length,1,'review creates no backend request');
  assert.equal(intents[0][0],'gpu_watch.create_own');assert.deepEqual(Object.keys(intents[0][1]).sort(),['expires_at','id','node_id']);assert.deepEqual(JSON.parse(JSON.stringify(intents[0][4].scope)),{type:'global',id:'*'});
  assert(intents[0][4].lines.some(line=>line.includes('30 秒')));assert(intents[0][4].lines.some(line=>line.includes('私信本人')));
  const id=intents[0][1].id;
  response={page:{items:[{id,node_id:'node-a',state:'waiting',expires_at:intents[0][1].expires_at,version:1}],next_before_id:null},delivery_state:'running'};
  held=true;await intents[0][4].onSaved();held=false;surface.controls();
  assert($('gpu-watch-list').children[0].children.some(child=>child.textContent==='等待 GPU 空闲'));
  assert.equal($('gpu-watch-filter').value,'waiting');
  assert($('save-gpu-watch').disabled);
  assert.match($('gpu-watch-duplicate').textContent,/已在等待/);
  $('gpu-watch-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,1);
  const cancel=descendants($('gpu-watch-list')).find(child=>child.tagName==='button');assert(cancel && !cancel.disabled);cancel.listeners.click();
  assert.equal(intents[1][0],'gpu_watch.cancel_own');assert.deepEqual(JSON.parse(JSON.stringify(intents[1][1])),{id,expected_version:1});assert.equal(calls.length,2,'cancellation is another local review');
  $('gpu-watch-node').value='other-node';$('gpu-watch-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,2,'unlisted nodes never prepare a change');
  response={page:{items:[{id,node_id:'node-a',state:'notified',expires_at:intents[0][1].expires_at,version:2,delivery_state:'uncertain',fired_gpu:{index:0,model:'Fixture GPU',observed_at:new Date().toISOString()}}],next_before_id:null},delivery_state:'running'};
  await surface.refresh();assert(descendants($('gpu-watch-list')).some(child=>child.textContent==='已发现空闲，发送结果待核实'));assert(!descendants($('gpu-watch-list')).some(child=>child.tagName==='button'),'completed watches do not offer a stale cancellation');
  assert($('watch-paging').hidden);
  const beforeOpen=calls.length;
  surface.open('not-authorized');assert.equal(calls.length,beforeOpen);
  state.session.gpu_watch_nodes=['node-a','node-b'];surface.configure(state.session.gpu_watch_nodes);
  $('general-node').value='node-b';$('open-gpu-watches').listeners.click();await settle();
  assert.equal($('gpu-watch-node').value,'node-b');
  $('gpu-watches-dialog').close();surface.open('node-a');await settle();
  assert.equal($('gpu-watch-node').value,'node-a');
  assert.equal(intents.length,2,'prefill does not submit');
  defer=true;$('refresh-gpu-watches').listeners.click();await settle();
  assert(!$('gpu-watch-hours').disabled && !$('gpu-watch-node').disabled && $('save-gpu-watch').disabled);
  $('gpu-watch-hours').value='12';$('gpu-watch-node').value='node-a';
  const before=intents.length;$('gpu-watch-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,before);
  defer(response);await settle();
  assert.equal($('gpu-watch-hours').value,'12');assert.equal($('gpu-watch-node').value,'node-a');assert(!$('save-gpu-watch').disabled);
  const hours=$('gpu-watch-hours'),until=$('gpu-watch-until');
  hours.value='until';hours.listeners.change();
  assert(!until.disabled);assert(!$('gpu-watch-until-field').hidden);
  assert.match($('gpu-watch-time').textContent,/24 小时/);
  assert.match($('gpu-watch-time').textContent,/UTC/);
  const local=until.value,at=Date.parse(local+'Z');
  assert(at===fixed+4*3600000);
  for(const invalid of ['','2000-01-01T10:00','2099-01-01T10:00']){
    until.value=invalid;$('gpu-watch-form').listeners.submit({preventDefault(){}});
    assert.equal(intents.length,before);
  }
  until.value=local;
  const reads=calls.length;
  $('gpu-watch-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.length,reads);assert.equal(intents.length,before+1);
  assert.equal(Date.parse(intents.at(-1)[1].expires_at),at);
  assert.match(intents.at(-1)[4].lines[1],/UTC/);
  hours.value='4';hours.listeners.change();assert(until.disabled);
  defer=true;$('refresh-gpu-watches').listeners.click();await settle();surface.clear();state.epoch++;state.session.gpu_watch_nodes=[];defer(response);await settle();
  assert($('open-gpu-watches').hidden);assert.equal($('gpu-watch-list').children.length,0);assert.equal($('gpu-watch-node').children.length,0,'late replies never restore an old owner’s watch list');
}
console.log('GPU watches: lazy scoped reads, local confirmation, no-send cancellation, exact saved refresh, uncertain delivery and stale-login cleanup passed');
