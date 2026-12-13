import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(){this.children=[];this.listeners={};this.value='';this.hidden=false;this.textContent='';this.dataset={};this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  get childElementCount(){return this.children.length;}
  setAttribute(){}
  addEventListener(name,fn){this.listeners[name]=fn;}
  querySelectorAll(){return [];}
}
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const elements=new Map(), $=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const document={getElementById:id=>id==='workbench-top'?null:$(id),createElement:()=>new Element(),querySelectorAll:()=>[]};
  const window={ARISPolicyFields:()=>({isDirty:()=>false,source(){},clear(){},setBusy(){}})};
  const context={window,document,structuredClone,Date,Option:function(label,value){const node=new Element();node.textContent=label;node.value=value;return node;}};
  vm.runInNewContext(layout.workbench,context);
  window.ARISPolicyFields=()=>({isDirty:()=>false,source(){},clear(){},setBusy(){}});
  const nodes=['node-a','node-b','node-c'];
  const source={metadata:{name:'fixture',version:1},spec:{reservation:{max_duration_seconds:3600,min_notice_seconds:0,max_advance_seconds:86400,max_concurrent_gpus:1},gpu_time_weights:{default_weight:{numerator:1,denominator:1}},timezone:'UTC',quota:{scope:'per_node',window:{kind:'calendar_week',week_starts_on:'monday'},node_limits:nodes.map(node_id=>({node_id,limit:{kind:'unlimited'}}))}}};
  source.spec.role_overrides=[{role:'admin',priority:10,limits:{quota_limit:{kind:'unlimited'},max_duration_seconds:14400,max_concurrent_gpus:4}}];
  const pending=[],calls=[];
  let epoch=1;
  const request=async(path,{action,query})=>{
    calls.push(action+(query.node_id?'/'+query.node_id:''));
    if(action==='status')return {names:['fixture'],nodes,can_approve:true,can_publish:true};
    if(action==='catalog')return {versions:[{reference:{name:'fixture',version:1},fingerprint:'source',created_at:'2026-11-28T00:00:00Z'}]};
    if(action==='publications')return {items:[],current:null};
    if(action==='detail')return {source,fingerprint:'source'};
    if(action==='windows' || action==='history_records')return new Promise(resolve=>pending.push({action,node:query.node_id,resolve:()=>resolve({items:[]})}));
    if(action==='approvals')return {items:[]};
    if(action==='prepare_publication')return {command:'fixture.publish',parameters:{},title:'Fixture',lines:[]};
    throw new Error('Unexpected action '+action);
  };
  const workspace=window.ARISPortalPolicyWorkspace({$,request,begin(){},session:()=>({epoch,session:{}}),held:()=>false});
  const opening=workspace.open();await settle();
  assert.deepEqual(pending.map(item=>item.node),['node-a','node-a','node-b','node-b']);
  assert(calls.includes('prepare_publication'),'Publication preparation does not wait for sample reads');
  assert(!pending.some(item=>item.node==='node-c'),'Sample reads stay bounded to two nodes');
  pending.slice(2).forEach(item=>item.resolve());await settle();
  pending.slice(0,2).forEach(item=>item.resolve());await settle();
  assert.equal(pending.length,6,'Next node starts after the first bounded group');
  pending.slice(4).forEach(item=>item.resolve());await opening;
  assert.equal($('policy-message').textContent,'');
  assert($('policy-source-summary').children.some(row=>row.textContent==='全局角色 admin'));
  assert($('policy-source-summary').children.some(row=>row.textContent.includes('优先级 10') && row.textContent.includes('并发 4 张 GPU')));
  assert.equal($('policy-sample-nodes').children.length,3);
  const ids=$('policy-sample-nodes').children.map(card=>card.children.find(child=>child.children.some(value=>value.id?.startsWith('policy-record-'))).children[0].id);
  assert.deepEqual(ids,['policy-record-0','policy-record-1','policy-record-2'],'Out-of-order replies retain stable labels and unique input IDs');
  const next=workspace.open();await settle();epoch++;workspace.clear();
  pending.slice(6).forEach(item=>item.resolve());await next;
  assert.equal($('policy-sample-nodes').childElementCount,0,'Old replies do not repopulate a cleared session');
  const intents=[];
  let active=null, rejectFormalPreview=false;
  const shadow={source:{name:'fixture',version:1},source_fingerprint:'source',reference:{id:'shadow',fingerprint:'shadow-fp'},published_at:'2026-11-28T00:00:00Z'};
  const formalRequest=async(path,{action,query})=>{
    if(action==='status')return {names:['fixture'],nodes,can_approve:false,can_publish:true,enforcement_requirements_fingerprint:'runtime-fp'};
    if(action==='catalog')return {versions:[{reference:shadow.source,fingerprint:'source',created_at:shadow.published_at}]};
    if(action==='publications')return {items:[{...shadow,action:'publish',revision:1}],current:{...shadow,revision:1}};
    if(action==='enforcements')return {items:active?[active]:[],current:active};
    if(action==='detail')return {source,fingerprint:'source'};
    if(action==='prepare_enforcement'){
      if(query.enabled && rejectFormalPreview)throw {code:'POLICY_REVIEW_INCOMPLETE'};
      return {command:'policy.configure_enforcement',parameters:query,title:query.enabled?'Enable':'Disable',lines:['Current approval checked']};
    }
    throw new Error('Unexpected formal action '+action);
  };
  const formal=window.ARISPortalPolicyWorkspace({$,request:formalRequest,begin:(command,parameters)=>intents.push({command,parameters}),session:()=>({epoch,session:{}}),held:()=>false});
  await formal.open();
  assert.equal($('policy-enforcement').hidden,false);
  assert.equal($('policy-enforce').disabled,false);
  assert.equal($('policy-enforcement-disable').disabled,true);
  $('policy-enforce').listeners.click();
  assert.equal(intents[0].command,'policy.configure_enforcement');
  assert.equal(intents[0].parameters.quota_period_basis,'reservation_start_week');
  assert.equal(intents[0].parameters.expected_current,null);
  assert.equal(intents[0].parameters.expected_shadow.id,'shadow');
  assert.equal(intents[0].parameters.expected_requirements_fingerprint,'runtime-fp');
  active={...shadow,reference:{id:'formal',fingerprint:'formal-fp'},enabled:true,revision:1,quota_period_basis:'reservation_start_week',requirements_fingerprint:'runtime-fp'};
  await formal.saved({command:'policy.configure_enforcement',outcome:{result:{enabled:true}}});
  assert.match($('policy-enforcement-current').textContent,/正式生效：版本 1/);
  assert.equal($('policy-enforce').disabled,true);
  assert.equal($('policy-enforcement-disable').disabled,false);
  $('policy-enforcement-disable').listeners.click();
  assert.equal(intents[1].parameters.enabled,false);
  assert.equal(intents[1].parameters.expected_current.id,'formal');
  active={...active,requirements_fingerprint:'old-runtime-fp'};
  await formal.open({refreshStatus:true});
  assert.equal(intents.length,2,'Reading a stale formal binding never submits a change');
  assert.match($('policy-enforcement-current').textContent,/版本 1.*待更新/);
  assert.equal($('policy-enforce').disabled,false,'Same source with a new runtime still needs an update entry');
  assert.equal($('policy-enforce').textContent,'更新生效配置');
  $('policy-enforce').listeners.click();
  assert.equal(intents[2].parameters.source.version,1);
  assert.equal(intents[2].parameters.expected_source_fingerprint,'source');
  assert.equal(intents[2].parameters.expected_current.id,'formal');
  assert.equal(intents[2].parameters.expected_requirements_fingerprint,'runtime-fp');
  rejectFormalPreview=true;
  await formal.open({refreshStatus:true});
  assert.equal($('policy-enforce').disabled,true,'Missing current review cannot enable rebind');
  assert.match($('policy-enforcement-note').textContent,/审核要求/);
  assert.match($('policy-enforcement-current').textContent,/待更新/);
  rejectFormalPreview=false;active={...active,requirements_fingerprint:'runtime-fp'};
  await formal.saved({command:'policy.configure_enforcement',outcome:{result:{enabled:true}}});
  assert.equal($('policy-enforce').disabled,true);
  assert.equal($('policy-enforce').textContent,'启用所选版本');
  formal.clear();
  assert.equal($('policy-enforcement').hidden,true);
  assert.equal($('policy-enforce').disabled,true);
}
console.log('Policy loading: bounded reads, stable labels, stale-session cleanup and formal activate/disable confirmation passed');
