import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(){this.children=[];this.listeners={};this.value='';this.hidden=false;this.textContent='';this.checked=false;this.dataset={};this.classList={toggle(){}};this.attributes={};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  get childElementCount(){return this.children.length;}
  setAttribute(key,value){this.attributes[key]=value;}
  addEventListener(name,fn){this.listeners[name]=fn;}
  querySelectorAll(){return [];}
  focus(){}
}
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
for(const layout of layouts){
  const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const document={getElementById:id=>id==='workbench-top'?null:$(id),createElement:()=>new Element(),querySelectorAll:()=>[]};
  const window={};vm.runInNewContext(layout.workbench,{window,document,structuredClone,Date,Option:Element});
  let epoch=1,held=false,preparedError=null,defer=null,unchanged=false;
  const source={metadata:{name:'fixture',version:1},spec:{reservation:{max_duration_seconds:86400,min_notice_seconds:60,max_advance_seconds:604800,max_concurrent_gpus:2},timezone:'America/Vancouver',quota:{scope:'per_node',window:{kind:'calendar_week',week_starts_on:'monday'},node_limits:[{node_id:'one',limit:{kind:'limited',gpu_seconds:604800}},{node_id:'two',limit:{kind:'unlimited'}}]},role_overrides:[]}};
  source.spec.idle_reclaim={mode:'disabled'};
  let snapshot={name:'fixture',current:{id:'formal-1',fingerprint:'formal-fp'},runtime_fingerprint:'runtime-fp',latest_catalog_version:1,changed_at:'2026-12-13T07:30:00Z',can_edit:true,needs_runtime_update:false,source};
  const calls=[],intents=[];
  const request=async(path,{action,query})=>{
    calls.push({action,query});
    if(action==='quota_settings' && !snapshot)throw Error('无法读取');
    if(action==='quota_settings')return structuredClone(snapshot);
    if(action==='prepare_quota_settings'){
      if(preparedError)throw preparedError;
      if(unchanged)return {changed:false};
      if(defer)await new Promise(resolve=>{defer.resolve=resolve;});
      return {command:'policy.update_quota_settings',parameters:query,title:'保存并生效配额规则',lines:['one: 168 → 169 GPU 小时']};
    }
    if(action==='quota_settings_history')return {items:[{published_at:snapshot.changed_at,enabled:true,action:'settings_saved'}],next_before_revision:null};
    throw Error('Unexpected action '+action);
  };
  const workspace=window.ARISPortalPolicyWorkspace({$,request,begin:(command,parameters,ids,node,review)=>intents.push({command,parameters,review}),session:()=>({epoch,session:{}}),held:()=>held});
  const clock=Date.now,now=clock();
  Date.now=()=>now;
  const initialRead=workspace.present();
  assert.match($('policy-message').textContent,/正在读取/);
  assert.equal(workspace.present(),undefined);
  await initialRead;
  Date.now=()=>now+59999;
  await workspace.present();
  assert.deepEqual(calls.map(row=>row.action),['quota_settings'],'Initial load does not read drafts, samples, approvals or trials');
  assert.equal(Object.keys(calls[0].query).length,0);
  assert.equal($('quota-policy-current').hidden,false);
  assert.equal($('quota-policy-edit').hidden,false);
  assert.equal($('quota-policy-editor').hidden,true);
  assert.equal($('quota-policy-limits').children[0].children[1].textContent,'168 GPU 小时');
  assert.equal($('quota-policy-limits').children[1].children[1].textContent,'不限额');
  $('quota-policy-edit').listeners.click();
  const rows=$('quota-policy-inputs').children;
  assert.equal($('quota-policy-editor').hidden,false);
  assert($('quota-policy-current').hidden && $('quota-policy-history').hidden && $('policy-refresh').hidden);
  const first=rows[0].children[0].children[0],second=rows[1].children[0].children[0];
  assert.equal(first.value,'168');assert(second.disabled,'Unlimited input is not a required empty amount');
  first.value='169';
  Date.now=()=>now+60000;
  await workspace.present();
  assert.equal(calls.length,1);
  assert.equal(first.value,'169');
  const submit=()=>$('quota-policy-form').listeners.submit({preventDefault(){}});
  const idle=$('quota-idle-enabled'),observe=$('quota-idle-observe'),grace=$('quota-idle-grace');
  assert.equal($('quota-idle-state').textContent,'已关闭');
  assert(!idle.checked && observe.disabled && grace.disabled && $('quota-idle-fields').hidden);
  idle.checked=true;idle.listeners.change();
  assert(!observe.disabled && !grace.disabled && !$('quota-idle-fields').hidden);
  assert.equal(observe.value,'15');assert.equal(grace.value,'10');
  for(const invalid of ['0','0.5','121','']){
    grace.value=invalid;await submit();assert.equal(calls.length,1);assert.equal(intents.length,0);
  }
  grace.value='5';
  await submit();
  assert.equal(intents.length,1);assert.equal(intents[0].command,'policy.update_quota_settings');
  assert.equal(intents[0].parameters.expected_current.id,'formal-1');
  assert.equal(intents[0].parameters.expected_runtime_fingerprint,'runtime-fp');
  assert.equal(intents[0].parameters.values.limits[0].limit.gpu_seconds,608400);
  const expectedIdle={mode:'enabled',observation_seconds:900,grace_seconds:300,utilization_below_percent:1,action:'release_reservation'};
  assert.deepEqual(structuredClone(intents[0].parameters.values.idle_reclaim),expectedIdle);
  assert.equal($('quota-policy-limits').children[0].children[1].textContent,'168 GPU 小时','Preparing a confirmation does not pretend the policy changed');
  assert.equal($('quota-policy-editor').hidden,false,'Closing the confirmation can return to the same edit');
  $('quota-policy-cancel').listeners.click();assert.equal($('quota-policy-editor').hidden,true);
  assert(!$('quota-policy-current').hidden && !$('quota-policy-history').hidden && !$('policy-refresh').hidden);
  assert.equal(intents.length,1,'Canceling local edits submits nothing');
  held=true;
  await workspace.present();
  assert.equal(calls.filter(c=>c.action==='quota_settings').length,2);
  assert($('quota-policy-edit').disabled);
  held=false;workspace.controls();Date.now=clock;
  $('quota-policy-edit').listeners.click();unchanged=true;await submit();unchanged=false;
  assert.equal(intents.length,1);assert.equal($('policy-message').textContent,'规则没有变化。');
  const edited=$('quota-policy-inputs').children[0].children[0].children[0];edited.value='170';preparedError={code:'CONFLICT'};
  await submit();assert.match($('policy-message').textContent,/已有更新/);assert.equal(edited.value,'170');assert.equal(intents.length,1);preparedError=null;
  $('quota-policy-cancel').listeners.click();
  snapshot=structuredClone(snapshot);snapshot.source.spec.quota.node_limits[0].limit.gpu_seconds=608400;snapshot.current={id:'settings-2',fingerprint:'new-fp'};snapshot.latest_catalog_version=2;
  snapshot.effective_idle_reclaim=expectedIdle;
  await workspace.saved({command:'policy.update_quota_settings'});
  assert.match($('quota-idle-state').textContent,/15 分钟.*5 分钟/);
  assert.match($('quota-idle-description').textContent,/监控异常.*不释放/);
  assert.equal($('quota-policy-limits').children[0].children[1].textContent,'169 GPU 小时');
  assert.equal($('quota-policy-editor').hidden,true);
  assert(!calls.some(row=>row.action==='quota_settings_history'),'History remains lazy');
  $('quota-policy-history').open=true;$('quota-policy-history').listeners.toggle();await settle();
  assert.equal(calls.filter(row=>row.action==='quota_settings_history').length,1);
  assert.equal($('quota-policy-history-list').children.length,1);
  $('quota-policy-history').listeners.toggle();await settle();assert.equal(calls.filter(row=>row.action==='quota_settings_history').length,1);
  $('quota-policy-edit').listeners.click();
  assert(idle.checked && !grace.disabled && grace.value==='5');
  idle.checked=false;idle.listeners.change();
  assert(observe.disabled && grace.disabled);
  const pendingEdit=$('quota-policy-inputs').children[0].children[0].children[0];pendingEdit.value='171';defer={};
  const pending=submit();await settle();epoch++;workspace.clear();defer.resolve();await pending;defer=null;
  assert.deepEqual(structuredClone(calls.at(-1).query.values.idle_reclaim),{mode:'disabled'});
  assert.equal(intents.length,1,'A response after sign-out cannot open a confirmation');assert.equal($('quota-policy-current').hidden,true);
  await workspace.open();$('quota-policy-edit').listeners.click();
  const prior=snapshot;snapshot=null;
  await assert.rejects(workspace.saved({command:'policy.update_quota_settings'}));
  assert(!$('policy-refresh').hidden && !$('policy-refresh').disabled);
  assert($('quota-policy-editor').hidden && $('quota-policy-history').hidden);
  snapshot=prior;
  snapshot.can_edit=false;await workspace.open();assert.equal($('quota-policy-edit').hidden,true);assert.equal($('quota-policy-history').hidden,true);
  $('quota-policy-edit').listeners.click();assert.equal($('quota-policy-editor').hidden,true,'A view-only account cannot enter edit through an old handler');
  held=true;await workspace.open();held=false;
  const policyHTML=layout.html.slice(layout.html.indexOf('<section id="policy-panel"'),layout.html.indexOf('<section id="extensions-panel"'));
  assert(!/policy-approve|policy-enforce|policy-samples|policy-publish|policy-source-json/.test(policyHTML),'The policy page exposes no draft, sample, approval or trial workflow');
  assert.match(policyHTML,/保存并生效/);
}
console.log('Quota settings: current-only reads, explicit confirmed save, cancel/no-op, current rules after save, lazy history, permission checks and stale-session cleanup passed');
