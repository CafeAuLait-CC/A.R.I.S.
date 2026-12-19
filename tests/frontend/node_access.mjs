import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.textContent='';this.checked=false;this.classList={toggle(){}};}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;}
  setAttribute(){}
  addEventListener(name,fn){this.listeners[name]=fn;}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(match=>[match[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[]};
  vm.runInNewContext(layout.workbench,{window,document,Date});
  const session={epoch:1,session:{nodes:['node-a','node-b'],node_reservation_access_available:false}};
  let selected=[{user_id:'member-a'}],delayed=null;const calls=[],intents=[],messages=[];
  const response=()=>({revision:5,policy_fingerprint:'a'.repeat(64),node_ids:['node-a','node-b'],members:[{user_id:'member-a',display_name:'Member A',active:true,fingerprint:'b'.repeat(64),nodes:[{node_id:'node-a',can_create:false,can_extend:false,selected:false,editable:true,other_roles:[]},{node_id:'node-b',can_create:true,can_extend:true,selected:true,editable:false,other_roles:['other-role']}]}]});
  const request=async(...args)=>{calls.push(args);return delayed?new Promise(resolve=>{delayed=resolve;}):response();};
  const surface=window.ARISNodeReservationAccess({$,request,begin:(...args)=>intents.push(args),session:()=>session,selected:()=>selected,held:()=>false,notice:(...args)=>messages.push(args)});
  surface.controls();assert($('manage-node-access').hidden);await surface.open();assert.equal(calls.length,0,'members do not request administration');
  session.session.node_reservation_access_available=true;selected=[];await surface.open();assert.equal(calls.length,0);assert(messages.at(-1)[0].includes('1–8'));
  selected=[{user_id:'member-a'}];await surface.open();assert.equal(calls.length,1);assert.equal(calls[0][4],'application/vnd.aris.node-reservation-access+json');
  const row=$('node-access-body').children[0],own=row.children[1].children[0],inherited=row.children[2].children[0];
  assert(!own.checked && !own.disabled);assert(inherited.checked && inherited.disabled,'external grants remain visible and immutable');
  own.checked=true;$('node-access-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,1,'local confirmation creates no request');
  assert.equal(intents.length,1);assert.equal(intents[0][0],'identity.manage_node_reservations');
  assert.deepEqual(JSON.parse(JSON.stringify(intents[0][1].changes)),[{user_id:'member-a',node_ids:['node-a','node-b'],expected_fingerprint:'b'.repeat(64)}]);
  assert.equal(intents[0][4].scope.type,'global');assert(!intents[0][4].lines.some(line=>line.includes('other-role')));
  intents[0][4].returnToForm();assert($('node-access-dialog').open);
  assert(own.checked && inherited.checked && inherited.disabled);assert.equal(calls.length,1);
  surface.clear();intents[0][4].returnToForm();assert(!$('node-access-dialog').open);
  surface.clear();delayed=true;surface.open();await settle();surface.clear();session.epoch++;
  delayed(response());await settle();assert.equal($('node-access-body').children.length,0,'a late reply cannot repopulate a cleared session');
}
console.log('Node access: lazy admin reads, selected scope, inherited grants, local confirmation and cleared-session replies passed');
