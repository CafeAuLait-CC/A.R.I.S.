import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element} from './helpers/member_page.mjs';

for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={getElementById:()=>null};
  const Option=function(label,value){this.textContent=label;this.value=value;};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,Option,clearTimeout});
  const state={session:{},epoch:1},calls=[];
  let catalog={connection_id:'one',models:[{slug:'selected',display_name:'Selected'}]};
  const view=window.ARISChatGPT({$,session:()=>state,call:async request=>{
    calls.push(request.action);assert.equal(request.action,'chatgpt_catalog');
    return catalog;
  }});
  const connected={connection_id:'one',connected:true,flow:{state:'connected'}};
  const saved=[{id:'one',model:'selected',enabled:true}];
  const login=$('chatgpt-login'),toggle=$('chatgpt-reconnect'),read=$('chatgpt-catalog');
  view.render({connection_id:'one',connected:false},[]);
  assert(!login.hidden);assert(toggle.hidden);assert(read.hidden);
  assert($('chatgpt-start').disabled);
  view.render(connected,[]);assert.equal(read.textContent,'读取可用模型');
  view.render(connected,saved);
  assert(login.hidden);assert(!toggle.hidden);assert.equal(read.textContent,'更换模型');
  assert.match($('chatgpt-account').textContent,/当前模型 selected/);
  assert.equal($('chatgpt-message').textContent,'');
  toggle.listeners.click[0]();assert(!login.hidden);
  $('chatgpt-local').checked=true;toggle.listeners.click[0]();
  assert(login.hidden);assert(!$('chatgpt-local').checked);
  assert.deepEqual(calls,[]);
  await read.listeners.click[0]();
  assert.equal($('chatgpt-model').value,'selected');assert(!$('chatgpt-model-form').hidden);
  catalog={...catalog,models:[]};
  await read.listeners.click[0]();
  assert($('chatgpt-model-form').hidden);assert.match($('chatgpt-message').textContent,/没有可选模型/);
  view.render({...connected,flow:{state:'waiting'}},saved);
  assert(!login.hidden);assert(read.disabled);assert(!$('chatgpt-cancel').hidden);
  await read.listeners.click[0]();assert.equal(calls.length,2);
  view.render(connected,saved);assert(login.hidden);assert(!read.disabled);
  catalog={...catalog,connection_id:'other',models:[{slug:'bad',display_name:'Bad'}]};
  await read.listeners.click[0]();assert($('chatgpt-model-form').hidden);
  state.epoch++;view.clear();assert.equal($('chatgpt-account').textContent,'');
}
console.log('Personal ChatGPT settings: connected summary, explicit reconnect, empty and stale catalogs passed');
