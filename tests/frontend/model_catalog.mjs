import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

class Element {
  constructor(tag='div'){this.tagName=tag;this.value='';this.checked=false;this.hidden=false;this.disabled=false;this.children=[];this.listeners={};this.attributes={};this.classList={toggle(){}};}
  replaceChildren(...values){this.children=values;}
  addEventListener(name,callback){this.listeners[name]=callback;}
  setAttribute(name,value){this.attributes[name]=value;}
}
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null};
  vm.runInNewContext(layout.workbench,{window,document});
  const session={epoch:1,session:{actor:{role:'member'}}};
  const configuration={protocol:'chat_completions',base_url:'https://provider.invalid/v1'};
  const state={connection:{id:'saved-api',version:1,editable:true,enabled:true,configuration},id:'saved-api',version:1,blocked:false};
  const calls=[];let deferred=null;
  const response={connection_id:'saved-api',connection_version:1,models:[{id:'fixture-alpha',label:'Alpha'},{id:'fixture-beta',label:'<b>Beta</b>'}],truncated:false};
  const surface=window.ARISModelCatalog({$,session:()=>session,editor:()=>state,call:async body=>{calls.push(body);return deferred?new Promise(resolve=>{deferred=resolve;}):structuredClone(response);}});
  $('models-url').value=configuration.base_url;$('models-protocol').value=configuration.protocol;$('models-key').value='';$('models-enabled').checked=true;
  surface.controls();assert($('models-catalog-load').disabled);await $('models-catalog-load').listeners.click();assert.equal(calls.length,0,'members cannot read an administrator provider directory');
  session.session.actor.role='admin';surface.controls();assert(!$('models-catalog-load').disabled);assert.equal(calls.length,0,'opening an editor never requests a directory');
  $('models-model').value='preserve-current-model';await $('models-catalog-load').listeners.click();
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0])),{action:'connection_catalog',request:{connection_id:'saved-api',expected_version:1}});
  assert.equal($('models-catalog-select').children.length,3);assert.equal($('models-catalog-select').children[2].textContent,'<b>Beta</b> · fixture-beta');assert.equal($('models-catalog-select').children[2].innerHTML,undefined,'provider names are rendered as text');
  assert.equal($('models-model').value,'preserve-current-model','loading never changes a selected model');
  $('models-catalog-select').value='fixture-beta';$('models-catalog-select').listeners.change();assert.equal($('models-model').value,'fixture-beta');assert.equal(calls.length,1,'choosing only fills the unsaved form');
  $('models-key').value='unsaved-private-key';$('models-key').listeners.input();assert($('models-catalog-load').disabled);assert.equal($('models-catalog-select').children.length,0);await $('models-catalog-load').listeners.click();assert.equal(calls.length,1);
  $('models-key').value='';$('models-key').listeners.input();deferred=true;const pending=$('models-catalog-load').listeners.click();await settle();assert.equal($('models-catalog-status').attributes['aria-busy'],'true');
  $('models-url').value='https://different.invalid/v1';$('models-url').listeners.input();deferred(structuredClone(response));deferred=null;await pending;assert.equal($('models-catalog-select').children.length,0);assert.equal($('models-catalog-status').textContent,'','old source results cannot return after a URL change');
  $('models-url').value=configuration.base_url;$('models-url').listeners.input();deferred=true;const leaving=$('models-catalog-load').listeners.click();await settle();session.epoch++;surface.clear();session.session.actor.role='member';deferred(structuredClone(response));deferred=null;await leaving;
  assert.equal($('models-catalog-select').children.length,0);assert.equal($('models-catalog-status').textContent,'');assert($('models-catalog-load').disabled,'signed-out or downgraded pages retain no private directory');
  session.session.actor.role='admin';deferred=true;const busy=$('models-catalog-load').listeners.click();await settle();state.blocked=true;deferred(structuredClone(response));deferred=null;await busy;assert.equal($('models-catalog-status').textContent,'');assert.equal($('models-catalog-select').children.length,0,'starting confirmation discards a late directory');state.blocked=false;
  state.connection.version=2;surface.controls();assert($('models-catalog-load').disabled,'an old editor must not silently read a new connection version');
  assert(calls.every(call=>call.action==='connection_catalog' && !JSON.stringify(call).includes('private-key')));
}
console.log('API model catalogue: explicit reads, unchanged model until selection, no saves, saved-source binding and cleared-session replies passed');
