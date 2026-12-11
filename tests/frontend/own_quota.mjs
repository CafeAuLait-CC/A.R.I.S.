import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(){this.children=[];this.listeners={};this.value='';this.hidden=false;this.textContent='';this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  setAttribute(){}
  addEventListener(name,fn){this.listeners[name]=fn;}
  scrollIntoView(){}
}
const content=node=>[node.textContent,...node.children.map(content)].join(' ');
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const document={createElement:()=>new Element(),getElementById:$,querySelectorAll:()=>[],addEventListener(){}};
  const window={};
  vm.runInNewContext(layout.workbench,{window,document,structuredClone,Date,Option:function(label,value){const node=new Element();node.textContent=label;node.value=value;return node;}});
  let value={node_id:'node-a',owner_id:'owner',state:'unlimited',mode:'enforced',source_version:2,quota_role:'fixture-role',assessed_at:'2026-11-29T06:00:00Z',period:{start_at:'2026-11-23T07:00:00Z',end_at:'2026-11-30T07:00:00Z'},limit:{kind:'unlimited'},recorded_weighted_gpu_seconds:null,recorded_balance:null};
  const panel=window.ARISOwnQuota({$,request:async()=>value,session:()=>({epoch:1,session:{actor:{user_id:'owner'}}}),held:()=>false});
  panel.configure(['node-a']);$('own-quota-node').value='node-a';
  $('own-quota-toggle').listeners.click();await settle();
  let output=content($('own-quota-result'));
  assert.match(output,/当前周额度 不限额/);
  assert.match(output,/剩余额度 不限额/);
  assert.match(output,/已记录用量 尚未评估/,'Unlimited quota does not fabricate zero actual usage');
  assert.match(output,/权限、维护、冲突和并发/);
  assert.match(output,/适用角色例外：fixture-role/);
  value={...value,state:'recorded_below_limit',limit:{kind:'limited',gpu_seconds:604800},recorded_weighted_gpu_seconds:{numerator:3600,denominator:1}};
  $('own-quota-node').listeners.change();await settle();
  output=content($('own-quota-result'));
  assert.match(output,/已记录用量 1 GPU 小时/);
  assert.match(output,/当前周额度 168 GPU 小时/);
  assert.match(output,/完整剩余额度 尚未评估/);
  assert.doesNotMatch(output,/不限额/,'Finite policies keep their own balance semantics');
  const shared=new Element();assert(panel.renderInto(shared,value));assert.match(content(shared),/完整剩余额度 尚未评估/);
  const foreign=new Element();assert(!panel.renderInto(foreign,{...value,owner_id:'other'}));assert.equal(foreign.children.length,0);assert(!panel.renderInto(foreign,{...value,node_id:'node-other'}));
  panel.clear();assert.equal($('own-quota-result').children.length,0);
  assert(!panel.renderInto(foreign,value),'a cleared scope cannot render a stale workflow quota');
}
console.log('Own quota: explicit unlimited ceiling, independent unknown usage and unchanged finite balance passed');
