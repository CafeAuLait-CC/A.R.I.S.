import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tag=tag;this.children=[];this.listeners={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.classList={toggle(){}};}
  append(...items){this.children.push(...items);}
  replaceChildren(...items){this.children=items;if(this.tag==='select')this.value=items[0]?.value || '';}
  setAttribute(){}
  addEventListener(name,fn){this.listeners[name]=fn;}
  querySelectorAll(){return this.children.flatMap(child=>[...(['button','select'].includes(child.tag)?[child]:[]),...child.querySelectorAll()]);}
}
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const window={},document={getElementById:()=>null,querySelectorAll:()=>[],createElement:tag=>new Element(tag)},timers=new Map();let timer=0;
  vm.runInNewContext(layout.workbench,{window,document,structuredClone,Date,crypto:{randomUUID:()=>String(++timer)},setTimeout:fn=>{const id=++timer;timers.set(id,fn);return id;},clearTimeout:id=>timers.delete(id)});
  const panel=new Element(), view={plan_id:'plan',original:{id:'original',fingerprint:'source'},node_id:'node-a',scope:'node'};
  const session={epoch:1,session:{report_correction_nodes:['node-a']}};
  const calls=[],intents=[];let phase='pending', delayed=null, conflictingDay=false;
  const request=async(path,{action,query})=>{
    calls.push({path,action,query});
    if(delayed)return new Promise(resolve=>{delayed=resolve;});
    if(action==='status')return {current:null,days:['2026-11-21'],shared_review_available:phase==='no_changes',shared_candidate_fingerprint:phase==='ready'?'shared-week':null,works:[{id:'work',day:'2026-11-21',state:phase,verified_fingerprint:'verified',can_stop:phase==='failed',state_fingerprint:'work-state'}],history:[],next_before_revision:null};
    if(action==='prepare_shared_review')return {command:'usage.review_shared_week',parameters:{...query,expected_projection_fingerprint:'shown-result'},scope:{type:'node',id:'node-a'},title:'保存共享用量核对结果',lines:['核实用量']};
    if(action==='prepare_cancellation')return {command:'usage.cancel_report_correction',parameters:query,scope:{type:'node',id:'node-a'},title:'确认停止准备',lines:['原报告保持不变']};
    if(action==='prepare_publication' && conflictingDay)throw {code:'REPORT_SHARED_DAY_CONFLICT'};
    if(action==='prepare_publication')return {command:'usage.publish_report_correction',parameters:query,scope:{type:'node',id:'node-a'},title:'确认报告修订',lines:['保留原始报告']};
    throw new Error('Unexpected request '+action);
  };
  let reloaded=0;
  const workspace=window.ARISReportCorrections({request,begin:(...args)=>intents.push(args),session:()=>session,held:()=>false});
  workspace.attach({container:panel,view,reload:async()=>{reloaded++;},openVersion(){}});
  assert.equal(calls.length,0,'a closed auxiliary panel does not query');
  const details=panel.children[0];details.open=true;details.listeners.toggle();await settle();
  assert.equal(calls.length,1);assert.equal(timers.size,1,'only active work schedules another status read');
  const shared=details.querySelectorAll().find(item=>item.textContent==='采用共享 GPU 用量');
  assert.equal(shared.hidden,true);
  phase='ready';const [id,tick]=[...timers][0];timers.delete(id);tick();await settle();
  assert.equal(timers.size,0,'preparation completion stops polling');
  const all=details.querySelectorAll();const adopt=all.find(item=>item.textContent==='核对并采用');
  assert(adopt);adopt.listeners.click();await settle();
  assert.equal(intents.length,1);assert.equal(intents[0][0],'usage.publish_report_correction');
  assert.equal(intents[0][1].work_id,'work');assert.equal(intents[0][4].scope.id,'node-a');
  await intents[0][4].onSaved();assert.equal(reloaded,1);
  assert.equal(shared.hidden,false);shared.listeners.click();await settle();
  assert.equal(intents.length,2);assert.equal(intents[1][0],'usage.publish_report_correction');
  assert.equal(intents[1][1].action,'use_shared_candidate');
  assert.equal(intents[1][1].candidate_fingerprint,'shared-week');
  assert.equal(intents[1][1].expected_current,null);
  conflictingDay=true;adopt.listeners.click();await settle();
  assert.equal(intents.length,2);
  assert(details.children[1].children.some(el=>el.textContent.includes('再采用补记')));
  conflictingDay=false;
  workspace.clear();phase='failed';
  const failedPanel=new Element();workspace.attach({container:failedPanel,view,reload:async()=>{reloaded++;},openVersion(){}});
  const failed=failedPanel.children[0];failed.open=true;failed.listeners.toggle();await settle();
  const stop=failed.querySelectorAll().find(item=>item.textContent==='停止此次准备');assert(stop);
  stop.listeners.click();await settle();assert.equal(intents[2][0],'usage.cancel_report_correction');
  assert.equal(intents[2][1].expected_work_fingerprint,'work-state');
  assert.equal(timers.size,0,'a failed task does not restart progress polling');
  workspace.clear();assert.equal(timers.size,0);
  phase='no_changes';
  const sealPanel=new Element();workspace.attach({container:sealPanel,view,reload(){},openVersion(){}});
  const sealed=sealPanel.children[0];sealed.open=true;sealed.listeners.toggle();await settle();
  const review=sealed.querySelectorAll().find(item=>item.textContent==='核对共享时段');
  assert(review && !review.hidden);review.listeners.click();await settle();
  assert.equal(calls.at(-1).action,'prepare_shared_review');
  assert.equal(intents.at(-1)[0],'usage.review_shared_week');
  assert.equal(intents.at(-1)[1].selected.fingerprint,'source');
  assert.equal(intents.at(-1)[1].expected_projection_fingerprint,'shown-result');
  assert.equal(timers.size,0);
  workspace.clear();
  const memberPanel=new Element();session.session.report_correction_nodes=[];
  workspace.attach({container:memberPanel,view,reload(){},openVersion(){}});
  assert.equal(memberPanel.children.length,0,'members get no administration controls');
  session.session.report_correction_nodes=['node-a'];const stale=new Element();delayed=true;
  workspace.attach({container:stale,view,reload(){},openVersion(){}});
  const old=stale.children[0];old.open=true;old.listeners.toggle();await settle();
  workspace.clear();session.epoch++;
  delayed({current:null,days:[],works:[],history:[]});await settle();
  old.listeners.toggle();await settle();assert.equal(timers.size,0,'cleared session replies cannot restart polling');
}
console.log('Report corrections: lazy reads, active-only progress, explicit publication, member privacy and stale-session cleanup passed');
