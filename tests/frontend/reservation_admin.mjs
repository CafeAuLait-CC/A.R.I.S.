import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.value='';this.hidden=false;this.disabled=false;this.classList={toggle(){}};}
  append(...v){this.children.push(...v);}
  replaceChildren(...v){this.children=v;}
  setAttribute(){}
  addEventListener(event,callback){this.listeners[event]=callback;}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[]};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,Option:class extends Element{constructor(text,value){super('option');this.textContent=text;this.value=value;}}});
  const session={epoch:1,session:{actor:{timezone:'Asia/Tokyo'},nodes:['node-b','node-a'],reservation_administration_available:false}};
  const calls=[],intents=[];let delayed=null,removed=false;
  const response=()=>({node_id:'node-a',boundary_fingerprint:'a'.repeat(64),generated_at:'2026-11-19T12:00:00Z',next_cursor:null,items:removed?[]:[{owner_id:'member-a',owner_name:'Member A',device:{node_id:'node-a',index:0,model:'A6000'},reservation:{id:'reservation-a',version:3,status:'confirmed',start_at:'2026-11-20T12:00:00Z',end_at:'2026-11-20T13:00:00Z',purpose:'Experiment'},can_cancel:true,can_release:false,maintenance_conflict:true}]});
  const surface=window.ARISReservationAdministration({$,request:async(...args)=>{calls.push(args);return delayed?new Promise(resolve=>{delayed=resolve;}):response();},begin:(...args)=>intents.push(args),session:()=>session,held:()=>false});
  $('calendar-node').value='node-a';$('reservation-admin-node').value='node-b';surface.controls();surface.open();assert($('open-reservation-admin').hidden);assert.equal(calls.length,0);
  session.session.reservation_administration_available=true;surface.open();await settle();assert.equal(calls.length,1);assert.equal(calls[0][4],'application/vnd.aris.administrative-reservations+json');
  const card=$('reservation-admin-records').children[0];assert(card.children.some(v=>v.textContent==='与已登记的维护时段相交'));
  const button=card.children.at(-1).children[0];assert.equal(button.textContent,'取消预约');button.listeners.click();
  assert.equal(intents.length,1);assert.equal(calls.length,1,'confirmation is local');
  assert.equal(intents[0][0],'reservation.admin_cancel');assert.equal(intents[0][1].expected_owner_id,'member-a');assert.equal(intents[0][1].expected_version,3);assert.equal(intents[0][4].scope.type,'global');
  assert.equal(intents[0][1].boundary_fingerprint,'a'.repeat(64));
  assert(intents[0][4].lines.some(v=>v.includes('Member A')));assert(intents[0][4].lines.some(v=>v.includes('不会停止')));
  assert.equal(calls[0][1].node_id,'node-a');
  assert.match(intents[0][4].lines[1],/21:00:00.*GMT\+9/);
  intents[0][4].returnToForm();assert($('reservation-admin-dialog').open);
  assert.equal(calls.length,1);
  $('reservation-admin-dialog').close();
  removed=true;await intents[0][4].onSaved();assert.equal($('reservation-admin-records').children.length,0);assert.equal(calls.length,2,'the list refreshes only after a successful operation');
  surface.clear();delayed=true;surface.open();await settle();surface.clear();session.epoch++;delayed(response());await settle();assert.equal($('reservation-admin-records').children.length,0);
}
console.log('Reservation administration: member-hidden reads, maintenance warning, exact owner/version confirmation, saved-list refresh and stale-login cleanup passed');
