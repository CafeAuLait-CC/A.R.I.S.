import assert from 'node:assert/strict';
import fs from 'node:fs';
import {Element,page,settle} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
let checks=0;
for(const layout of layouts){
  for(const role of ['member','admin'])for(const policyAvailable of [false,true]){
    const {$}=await page(layout,{role,policyAvailable});
    assert.equal($('workbench-admin').hidden,role!=='admin');
    assert.equal($('policy-tab').hidden,!policyAvailable);
    assert.equal($('workbench-management').hidden,role!=='admin' && !policyAvailable);
  }
  {
    const {$,control}=await page(layout,{onlyCurrent:true});
    await $('load-browser-logins').listeners.click[0]();
    assert($('logout-other-sessions').hidden);
    $('logout-other-sessions').listeners.click[0]();
    assert(!$('logout-others-dialog').open);
    control.onlyCurrent=false;
    await $('load-browser-logins').listeners.click[0]();
    assert(!$('logout-other-sessions').hidden && !$('logout-other-sessions').disabled);
  }
  {
    const {hooks,$,control}=await page(layout);
    assert($('account-password-form').hidden && $('profile-save').disabled);
    $('profile-name').value='  Operator  ';$('profile-form').listeners.input[0]();
    $('profile-form').listeners.submit[0]({preventDefault(){}});
    assert.equal(control.submitted,0);assert(!hooks.state.intent);
    $('profile-name').value='';$('profile-form').listeners.input[0]();
    assert($('profile-save').disabled && !$('profile-undo').hidden);
    $('profile-name').value='Changed';$('profile-form').listeners.input[0]();
    assert(!$('profile-save').disabled);
    $('profile-undo').listeners.click[0]();
    assert.equal($('profile-name').value,'Operator');assert($('profile-save').disabled);
    $('account-edit').listeners.click[0]();assert(!$('account-password-form').hidden);
    $('account-password').value='fixture';$('account-edit').listeners.click[0]();
    assert($('account-password-form').hidden);assert.equal($('account-password').value,'');
    assert.equal(control.submitted,0);checks++;
  }
  {
    const {hooks,$,control,tick}=await page(layout,{role:'member'});
    const zone=$('profile-zone'),change=value=>{zone.value=value;zone.listeners.change[0]();};
    assert.equal(zone.value,'UTC');
    assert(zone.children.length<=12);
    zone.listeners.focus[0]();zone.listeners.pointerdown[0]();
    const values=zone.children.map(item=>item.value);
    assert.equal(values.length,new Set(values).size);
    assert(values.includes('America/Vancouver') && values.includes('Europe/Paris'));
    change('America/Vancouver');
    assert.match($('profile-zone-hint').textContent,/时间预览.*重新加载/);
    assert(!$('profile-save').disabled);
    $('profile-undo').listeners.click[0]();
    assert.equal(zone.value,'UTC');assert($('profile-save').disabled);
    change('America/Vancouver');
    hooks.state.selected.add('fixture');
    const submit=()=>$('profile-form').listeners.submit[0]({preventDefault(){}});
    submit();assert(!hooks.state.intent);assert.match($('notice').textContent,/批量选择/);
    hooks.state.selected.clear();submit();
    assert.equal(hooks.state.intent.parameters.profile.timezone,'America/Vancouver');
    assert.equal(hooks.state.session.actor.timezone,'UTC');
    assert($('review-content').children.some(row=>row.textContent.includes('从 UTC 切换至 America/Vancouver')));
    assert.equal(control.submitted,0);
    hooks.operate('confirm');await settle();
    assert.equal(control.submitted,1);assert.equal(control.confirmed,1);
    control.sessionZone='America/Vancouver';control.phase='succeeded';await tick();
    assert.equal(hooks.state.session.actor.timezone,control.sessionZone);
    assert.equal(hooks.state.view,'profile');assert(!hooks.state.intent);
    assert.equal(zone.value,control.sessionZone);assert($('profile-save').disabled);
    assert(!$('review-dialog').open);
  }
  {
    const opened=[];
    const {hooks,$}=await page(layout,{watch:id=>opened.push(id)});
    hooks.state.session={...hooks.state.session,gpu_watch_nodes:['node-a']};
    hooks.state.view='shortcuts';
    let live=true;
    const busy={index:1,state:'busy',name:'GPU Fixture',memory_used_mib:10,memory_total_mib:128,temperature_c:30,utilization_percent:75};
    const facts={node_id:'node-a',status:'ONLINE',telemetry_status:'CURRENT',gpus:[{...busy,index:0},busy]};
    const button=(changes={})=>hooks.workspaceHardware({facts:{...facts,...changes}},()=>live).querySelector('.quiet');
    assert(!hooks.workspaceHardware({facts}).querySelector('button'),'stored results are read only');
    for(const changes of [{node_id:'node-b'},{status:'OFFLINE'},{telemetry_status:'STALE'},{gpus:[]},{gpus:[busy,{state:'unknown'}]},{gpus:[busy,{state:'idle'}]}])assert(!button(changes));
    const devices=hooks.workspaceHardware({facts},()=>live).querySelectorAll('.workspace-device');
    assert.equal(devices.length,2);
    assert(!hooks.workspaceHardware({facts:{...facts,telemetry_status:'STALE'}},()=>live).querySelector('button'));
    devices[1].listeners.click[0]();
    assert($('gpu-dialog').open);assert.equal($('gpu-title').textContent,'node-a · GPU 1');
    $('gpu-dialog').close();
    live=false;devices[0].listeners.click[0]();assert(!$('gpu-dialog').open);live=true;
    const watch=button();
    assert.equal(watch.textContent,'空闲时提醒我');
    watch.listeners.click[0]();
    live=false;watch.listeners.click[0]();
    live=true;hooks.state.view='general';watch.listeners.click[0]();
    hooks.state.view='shortcuts';hooks.state.session.gpu_watch_nodes=[];watch.listeners.click[0]();
    hooks.state.session.gpu_watch_nodes=['node-a'];hooks.state.epoch++;watch.listeners.click[0]();
    assert.deepEqual(opened,['node-a']);
  }
  {
    const requests=[];
    const p=await page(layout,{overview:async query=>{
      requests.push(query);
      return {body:{facts:{labels:[],page:{reservations:[],next_cursor:!query.upcoming_only && !query.cursor?'more':null}}}};
    }});
    p.hooks.state.session.workspace_overview_available=true;
    await p.$('overview-reservations').listeners.click[0]();
    assert.equal(requests.at(-1).by_start,true);
    assert.equal(requests.at(-1).upcoming_only,true);assert(p.$('reservation-pages').hidden);
    assert.match(p.$('reservation-message').textContent,/即将开始/);
    await p.$('reservations-all').listeners.click[0]();
    assert.equal(requests.at(-1).by_start,undefined);
    assert.equal(requests.at(-1).upcoming_only,false);assert(!p.$('reservation-pages').hidden);
    p.$('next-reservations').listeners.click[0]();await settle();assert.equal(requests.at(-1).cursor,'more');
    assert(!p.$('reservation-pages').hidden && !p.$('previous-reservations').disabled);
    let release,signal,pressed;
    p.$('reservations-all').setAttribute=(name,value)=>{if(name==='aria-pressed')pressed=value;};
    const saved=p.control.overview;
    p.control.overview=async(query,request)=>{
      signal=request.signal;await new Promise(resolve=>{release=resolve;});return saved(query);
    };
    const slow=p.$('reservations-upcoming').listeners.click[0]();
    await settle();
    p.control.overview=saved;
    await p.$('reservations-all').listeners.click[0]();
    assert(signal.aborted);
    assert.equal(requests.at(-1).cursor,null);
    release();await slow;
    assert(!p.$('reservation-pages').hidden,'late empty upcoming response cannot hide the current history pages');
    assert.equal(pressed,'true');
    assert.equal(p.control.submitted,0);checks+=3;
  }
  for(const operation of ['create','stop','reschedule'])for(const action of ['cancel','save','scope',...(operation==='reschedule'?['changed']:[])]){
    const p=await page(layout,{changeSubscription:action==='changed',...(action==='scope'?{scope:{type:'node',id:'node-a'}}:{})});let saved=false;
    const fresh={id:'new-plan',source:{plugin_id:'plugin.aris.node_status',version:'1.0.0',fingerprint:'a'.repeat(64),revision:0},parameters:{node_id:'node-a'},first_at:'2099-02-02T09:00:00Z',repeat:{frequency:'weekly',timezone:'UTC',until:null}};
    const previous={id:'old-plan',expected_version:3},parameters=operation==='create'?fresh:operation==='stop'?previous:{previous,replacement:fresh};
    p.hooks.begin('plugin.'+operation+'_read_subscription',parameters,[],null,{title:'查询安排',scope:{type:'global',id:'*'},lines:['GPU 状态','原安排保留历史'],onSaved:()=>{saved=true;}});
    assert(p.$('review-dialog').open);assert.equal(p.$('review-title').textContent,'确认定时查询');assert.equal(p.control.submitted,0);
    p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
    if(action==='cancel')assert.equal(p.control.submitted,0);
    else if(['scope','changed'].includes(action)){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
    else{assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert(saved);assert.equal(p.$('review-status').textContent,operation==='stop'?'定时查询已停止。':operation==='reschedule'?'定时查询安排已更新。':'定时查询已保存。');}
    checks++;
  }
  for(const action of ['cancel','save','lost','revoked','stale-list']){
    const p=await page(layout,{moreLogins:true,holdLogins:action==='stale-list',holdLogout:action==='save',logoutLost:action==='lost',logoutDenied:action==='revoked'});
    assert.equal(p.calls.filter(call=>call.path.includes('view=logins')).length,0,'sign-in list is on demand, without polling');
    const loading=p.$('load-browser-logins').listeners.click[0]();await settle();
    if(action==='stale-list'){
      p.hooks.state.epoch++;p.control.releaseLogins();await loading;
      assert.equal(p.$('browser-logins-list').children.length,0,'late list cannot cross a session change');checks++;continue;
    }
    await loading;assert.equal(p.$('browser-logins-list').children[0].children.length,2);
    assert(p.$('browser-logins-message').textContent.includes('最近 20 次其他登录'));
    assert.match(p.$('browser-logins-message').textContent,/^UTC/);
    const times=p.$('browser-logins-list').children[0].children[0].children;
    assert.match(times[1].textContent,/01:00:00/);assert.match(times[2].dateTime,/^2099-/);
    assert.equal(p.$('load-browser-logins').textContent,'刷新登录记录');
    const before=p.calls.length;
    p.$('logout-other-sessions').listeners.click[0]();
    assert(p.$('logout-others-dialog').open);assert.equal(p.calls.length,before,'confirmation opens without preparing a server request');
    if(action==='cancel'){
      p.$('cancel-logout-others').listeners.click[0]();assert(!p.$('logout-others-dialog').open);assert.equal(p.control.logoutOthers || 0,0);
    }else{
      const saving=p.$('confirm-logout-others').listeners.click[0]();await settle();
      if(action==='save'){
        assert(p.$('confirm-logout-others').disabled);assert(p.$('browser-logins-message').textContent.includes('正在退出其他登录'));
        p.control.releaseLogout();
      }
      await saving;assert.equal(p.control.logoutOthers,1);assert(!p.$('logout-others-dialog').open);
      if(action==='lost')assert(p.$('browser-logins-message').textContent.includes('核对结果'));
      else if(action==='revoked'){assert.equal(p.hooks.state.session,null);assert.equal(p.$('browser-logins-message').textContent,'');}
      else{assert(p.$('browser-logins-message').textContent.includes('已退出其他登录'));assert(p.hooks.state.session,'the current login is kept');}
      const mutation=p.calls.find(call=>call.path===layout.account+'/logout');assert.deepEqual(JSON.parse(mutation.body),{others:true});
    }
    checks++;
  }
  for(const [operation,action] of [['cancel','save'],['replace','save'],['cancel','cancel'],['replace','expired'],['cancel','stale'],['replace','changed']]){
    const p=await page(layout,{changeHandoff:action==='changed'});p.$('workspace-detail').hidden=false;
    const repeating=operation==='cancel',rule={frequency:'daily',interval:1,time:'09:00',timezone:'UTC'};
    const previous={text:'<script>Original private reminder</script>',due_at:'2099-02-01T09:00:00Z',...(repeating?{repeat:{rule,state:'scheduled'}}:{})};
    const proposal={command:'plugin.'+(operation==='cancel'?'cancel_reminder':'replace_reminder'),token:'original-change-draft',expires_at:action==='expired'?'2020-01-01T00:00:00Z':'2099-01-01T00:00:00Z',preview:{operation,reminder:previous,parameters:operation==='replace'?{replacement:{text:previous.text,due_at:'2099-02-02T09:00:00Z'}}:{id:'original-reminder'}}};
    const card=p.hooks.workflowChange(proposal),button=card.children.find(node=>node.tagName==='button');
    assert(card.children.some(node=>node.textContent===previous.text),'original text uses plain DOM text');
    if(operation==='replace')assert(card.children.some(node=>node.textContent==='更新为：'));
    else assert(card.children.some(node=>node.textContent.includes('已发送记录保留')));
    if(action==='stale')p.hooks.state.epoch++;
    button.listeners.click[0]();assert.equal(p.control.submitted,0,'review opens locally');
    if(['expired','stale'].includes(action)){assert(!p.$('review-dialog').open);checks++;continue;}
    assert(p.$('review-dialog').open);assert.equal(p.$('review-title').textContent,'确认提醒');
    assert(!p.$('review-content').children.some(node=>node.textContent.includes(proposal.token)));
    p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
    if(action==='cancel')assert.equal(p.control.submitted,0);
    else if(action==='changed'){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
    else{assert.equal(p.control.command,proposal.command);assert.deepEqual(p.control.parameters,{token:proposal.token});assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert.equal(p.$('review-status').textContent,repeating?'重复提醒已停止。':'提醒已更新。');assert(button.hidden);button.listeners.click[0]();assert.equal(p.control.submitted,1);}
    checks++;
  }
  {
    const p=await page(layout,{overview:async query=>{
      assert.equal(query.intent,'read_workflow');
      return {body:{state:'completed',tasks:[],read_at:new Date().toISOString()}};
    }});
    p.hooks.state.session.workspace_overview_available=true;
    p.hooks.state.view='profile';
    p.$('workspace-detail').hidden=false;
    const selects=id=>{
      p.hooks.setWorkflowCatalog([{manifest:layout.workflow_manifests.find(m=>m.plugin_id===id),fingerprint:'a'.repeat(64)}]);
      p.$('workspace-workflow').value=id;
    };
    const count=()=>p.calls.filter(call=>call.body?.includes('"read_workflow"')).length;
    selects('plugin.aris.node_status');
    p.hooks.displayMember('shortcuts');await settle();
    assert.equal(count(),1);
    p.hooks.state.view='shortcuts';p.hooks.displayMember('shortcuts');await settle();
    assert.equal(count(),1);
    p.hooks.state.view='profile';selects('plugin.aris.quick_reminder');
    p.hooks.displayMember('shortcuts');await settle();
    assert.equal(count(),1,'returning to a proposal never runs it');
    checks++;
  }
  {
    const focused=[];
    const manifest=layout.workflow_manifests.find(m=>m.plugin_id==='plugin.aris.personal_overview');
    const p=await page(layout,{findSlots:(node,settings)=>{focused.push([node,settings.find]);return false;},
      overview:async()=>({body:{state:'completed',read_at:new Date().toISOString(),tasks:[
        {tool:'nova.reservations.mine',fact:{facts:{page:{reservations:[]},labels:[]}}},
      ]}})});
    const identity=p.hooks.state.session;
    Object.assign(identity,{workspace_overview_available:true,reservation_history_available:true,
      reservation_booking:{create_nodes:['node-a']}});
    p.hooks.state.view='shortcuts';
    p.$('workspace-detail').hidden=false;
    p.hooks.setWorkflowCatalog([{manifest,fingerprint:'f'.repeat(64)}]);
    p.$('workspace-workflow').value=manifest.plugin_id;
    await p.hooks.workflowFields();
    p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]').find(f=>f.dataset.workflowParameter==='node_id').value='node-a';
    await p.hooks.refreshPersonalWorkspace();
    const find=p.$('workspace-facts').querySelector('.workspace-slots');
    assert.equal(find.textContent,'找 node-a 预约空档');
    find.listeners.click[0]();
    identity.reservation_booking.create_nodes=[];find.listeners.click[0]();
    await p.hooks.refreshPersonalWorkspace();
    assert(!p.$('workspace-facts').querySelector('.workspace-slots'));
    identity.reservation_booking.create_nodes=['node-a'];find.listeners.click[0]();
    assert.deepEqual(focused,[['node-a',true]]);
    assert.equal(p.control.submitted,0);checks++;
  }
  {
    const workflows=['node_status','personal_overview','own_reminders','quick_reminder','own_quota','own_agenda']
      .map((name,i)=>({manifest:layout.workflow_manifests.find(m=>m.plugin_id==='plugin.aris.'+name),fingerprint:String(i).repeat(64)}));
    const reads=[];let hold=false,finish,signal;
    const p=await page(layout,{overview:async (query,request)=>{
      if(query.intent==='read_workflow_catalog')return {body:{workflows}};
      if(query.state==='upcoming')return {body:{page:{reminders:[],read_at:new Date().toISOString()}}};
      reads.push(query.request.plugin_id);
      if(hold){
        hold=false;signal=request.signal;
        await new Promise(resolve=>finish=resolve); // simulate a transport ignoring cancellation
      }
      if(query.request.plugin_id==='plugin.aris.own_agenda')return {body:{
        state:'completed',read_at:new Date().toISOString(),
        tasks:[{tool:'nova.reservations.mine',fact:{facts:{labels:[],page:{reservations:[],next_cursor:null}}}}],
      }};
      if(query.request.plugin_id==='plugin.aris.own_reminders')return {body:{
        state:'completed',read_at:new Date().toISOString(),
        tasks:[{tool:'nova.reminders.mine',fact:{facts:{reminders:[]}}}],
      }};
      return {body:{state:'completed',tasks:[],read_at:new Date().toISOString()}};
    }});
    Object.assign(p.hooks.state.session,{workspace_overview_available:true,reservation_history_available:true,reminders_available:true,own_quota_nodes:[]});
    p.$('workspace-detail').hidden=false;
    await p.hooks.refreshPersonalWorkspace();
    const row=p.$('workspace-access');
    assert(!row.hidden);
    assert.deepEqual(row.querySelectorAll('button').map(node=>node.textContent),['个人概览','GPU 状态','预约日程','待办提醒']);
    const more=row.querySelector('select');
    assert.equal(more.children.length,2);
    const pending=row.querySelectorAll('button').at(-1);
    const node=p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]').find(input=>input.dataset.workflowParameter==='node_id');
    node.value='node-a';
    hold=true;
    const stale=p.hooks.refreshPersonalWorkspace();
    await settle();
    assert.equal(signal.aborted,false);
    await pending.listeners.click[0]();
    assert.equal(signal.aborted,true);
    finish();await stale;
    assert.equal(p.$('workspace-refresh').disabled,false);
    assert.equal(p.$('workspace-workflow').value,'plugin.aris.own_reminders');
    assert.equal(reads.at(-1),'plugin.aris.own_reminders');
    assert.equal(p.$('workspace-refresh').textContent,'刷新结果');
    p.hooks.state.view='shortcuts';
    const create=p.$('workspace-facts').querySelector('button');
    assert.equal(create.textContent,'新建提醒');
    await create.listeners.click[0]();await settle();
    assert(p.$('reminders-dialog').open);p.$('reminders-dialog').close();
    await row.querySelectorAll('button').find(b=>b.textContent==='预约日程').listeners.click[0]();
    assert.equal(reads.at(-1),'plugin.aris.own_agenda');
    assert(p.$('workspace-facts').querySelectorAll('p').some(el=>el.textContent.includes('目前没有进行中或即将开始的预约')));
    const prior=reads.length;
    more.value='plugin.aris.quick_reminder';await more.listeners.change[0]();
    assert.equal(more.dataset.active,'true');
    await create.listeners.click[0]();assert(!p.$('reminders-dialog').open);
    assert(p.$('workspace-description').textContent);
    p.hooks.state.epoch++;
    await pending.listeners.click[0]();
    assert.equal(reads.length,prior,'action selection and stale shortcuts cannot run workflows');
    assert.equal(p.control.submitted,0);checks++;
  }
  {
    const p=await page(layout);
    p.$('workspace-detail').hidden=false;
    const session=p.hooks.state.session;session.workspace_overview_available=true;
    session.nodes=['node-a','node-b'];
    const menu=p.$('workspace-workflow');
    const fields=() => p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]');
    const choose=async(name,revision='a')=>{
      const manifest=layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.'+name);
      menu.value=manifest.plugin_id;
      p.hooks.setWorkflowCatalog([{manifest,fingerprint:revision.repeat(64)}]);await p.hooks.workflowFields();
    };
    await choose('node_status');fields().find(f=>f.dataset.workflowParameter==='node_id').value='node-b';
    await choose('own_reminders');await choose('personal_saved_week');
    assert.equal(fields().find(f=>f.dataset.workflowParameter==='node_id').value,'node-b');
    const base=layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.quick_reminder');
    const custom=async(id,revision)=>{
      const manifest={...base,plugin_id:id,parameters:[{name:'memo',title:'备注',default:null,choices:[]}]};
      menu.value=id;p.hooks.setWorkflowCatalog([{manifest,fingerprint:revision.repeat(64)}]);await p.hooks.workflowFields();
    };
    await custom('plugin.example.alpha','a');fields()[0].value='private';
    await custom('plugin.example.alpha','a');assert.equal(fields()[0].value,'private');
    await custom('plugin.example.alpha','b');assert.equal(fields()[0].value,'');
    fields()[0].value='other';
    await custom('plugin.example.beta','b');assert.equal(fields()[0].value,'');
    assert.equal(p.control.submitted,0);checks++;
  }
  for(const changed of [true,false]){
    const base=layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.quick_reminder');
    const manifest={...base,parameters:[{name:'memo',title:'备注',default:'Default',choices:[]}]};
    const requests=[];
    const p=await page(layout,{overview:async query=>{
      requests.push(query);
      if(query.intent==='read_workflow_catalog')return {body:{workflows:[{manifest,fingerprint:(changed?'b':'a').repeat(64)}]}};
      return {body:{state:'completed',tasks:[],read_at:new Date().toISOString()}};
    }});
    p.$('workspace-detail').hidden=false;
    Object.assign(p.hooks.state.session,{workspace_overview_available:true,reminders_available:true});
    p.$('workspace-workflow').value=manifest.plugin_id;
    p.hooks.setWorkflowCatalog([{manifest,fingerprint:'a'.repeat(64)}]);
    await p.hooks.workflowFields();
    p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]')[0].value='Private';
    await p.$('workspace-filters').listeners.submit[0]({preventDefault(){}});
    assert.equal(requests.length,changed?1:2);
    if(changed)assert.match(p.$('workspace-status').textContent,/重新|核对/);
    else assert.equal(requests.at(-1).request.parameters.memo,'Private');
    assert.equal(p.control.submitted,0);checks++;
  }
  for(const mode of ['fresh','removed','stale','same','unsupported','away']){
    const template=layout.workflow_manifests.find(m=>m.plugin_id==='plugin.aris.node_status');
    const manifest={...template,plugin_id:'plugin.custom.changed',name:'新版示例',version:'2.1.0',parameters:[{name:'sample',title:'参数',default:'新默认值',choices:[]}]};
    const source={plugin_id:manifest.plugin_id,revision:3,fingerprint:'a'.repeat(64)};
    const item={manifest,fingerprint:mode==='same'?source.fingerprint:'b'.repeat(64)};
    const seen=[];
    const p=await page(layout,{overview:async query=>{
      seen.push(query.intent);
      return {body:{workflows:mode==='removed'?[]:[item]}};
    }});
    p.hooks.state.session.workspace_overview_available=true;
    p.$('shortcuts-panel').hidden=false;p.$('workspace-detail').hidden=true;
    p.$('workspace-parameters').append({dataset:{workflowParameter:'sample'},value:'旧参数',matches:()=>true});
    const next=p.hooks.openUpdatedTemplate(source,()=>true,()=>mode!=='unsupported');
    if(mode==='stale')p.hooks.state.epoch++;
    if(mode==='away')p.$('shortcuts-panel').hidden=true;
    if(mode==='stale')await assert.rejects(next,/session changed/);
    else await next;
    assert.deepEqual(seen,['read_workflow_catalog']);
    assert.equal(p.control.submitted,0);
    if(mode==='fresh'){
      assert(!p.$('workspace-detail').hidden);
      assert.equal(p.$('workspace-workflow').value,manifest.plugin_id);
      assert.match(p.$('workspace-status').textContent,/2.1.0/);
      assert.equal(p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]')[0].value,'新默认值');
    }else{
      assert(p.$('workspace-detail').hidden);
      assert.equal(p.$('workspace-parameters').children[0].value,'旧参数');
    }
    checks++;
  }
  for(const [period,expected] of [['day',['2026-12-12','2026-12-11']],['week',['2026-11-30','2026-11-23']]]){
    const reads=[];
    // Monday UTC, still Sunday in the account timezone.
    class Clock extends Date{constructor(...args){super(...(args.length?args:['2026-12-14T02:00:00Z']));}}
    const p=await page(layout,{Date:Clock,overview:body=>{
      reads.push(body);
      return {body:{state:'completed',tasks:[],read_at:'2026-12-14T02:00:00Z'}};
    }});
    const session=p.hooks.state.session;
    session.actor.timezone='America/Phoenix';session.workspace_overview_available=true;
    p.$('workspace-detail').hidden=false;
    const manifest=layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.personal_saved_'+period);
    p.hooks.setWorkflowCatalog([{manifest,fingerprint:'a'.repeat(64)}]);
    p.$('workspace-workflow').value=manifest.plugin_id;
    await p.hooks.workflowFields();
    const parameters=p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]');
    parameters.find(input=>input.dataset.workflowParameter==='node_id').value='node-a';
    assert.equal(parameters.find(input=>input.dataset.workflowParameter===period).value,expected[0]);
    const [previous,next,...controls]=p.$('workspace-period').querySelectorAll('button');
    assert.equal(controls.length,2);assert.equal(reads.length,0);
    assert.equal(next.disabled,true);
    await next.listeners.click[0]();assert.equal(reads.length,0);
    for(const [index,control] of controls.entries()){
      await control.listeners.click[0]();
      assert.equal(reads.length,index+1);
      assert.equal(reads[index].intent,'read_workflow');
      assert.deepEqual(reads[index].request.parameters,{node_id:'node-a',[period]:expected[index]});
    }
    await p.$('workspace-filters').listeners.submit[0]({preventDefault(){}});
    assert.equal(reads.length,3);assert.equal(reads[2].intent,'read_workflow');
    assert.equal(reads[2].request.fingerprint,'a'.repeat(64));
    assert(!next.disabled);
    await next.listeners.click[0]();assert.equal(reads[3].request.parameters[period],expected[0]);
    assert(next.disabled);
    await previous.listeners.click[0]();assert.equal(reads[4].request.parameters[period],expected[1]);
    const date=parameters.find(input=>input.dataset.workflowParameter===period);
    if(period==='week'){
      date.value='2026-01-04';date.oninput();assert.equal(date.value,'2026-01-04');
      date.listeners.change[0]();assert.equal(date.value,'2025-12-29');
      date.value='2026-02-30';date.listeners.change[0]();assert.equal(date.value,'2026-02-30');
    }
    await p.hooks.workflowFields();
    await controls[0].listeners.click[0]();
    await previous.listeners.click[0]();
    assert.equal(reads.length,5);
    checks++;
  }
  for(const period of ['day','week']){
    const p=await page(layout);p.$('workspace-detail').hidden=false;
    const manifest=layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.personal_saved_'+period);
    assert(manifest,'saved report is a real server template');
    p.hooks.setWorkflowCatalog([{manifest,fingerprint:'f'.repeat(64)}]);p.$('workspace-workflow').value=manifest.plugin_id;
    const before=p.calls.length;await p.hooks.workflowFields();
    const field=p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]').find(input=>input.dataset.workflowParameter===period);
    assert.equal(field.type,'date');assert.match(field.value,/^\d{4}-\d{2}-\d{2}$/);assert(field.required);field.value='2026-11-16';assert.equal(field.value,'2026-11-16');
    assert.equal(p.calls.length,before,'choosing a calendar date does not send queries');assert.equal(p.control.submitted,0);
    p.hooks.state.session.workspace_overview_available=true;p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]').find(input=>input.dataset.workflowParameter==='node_id').value='node-a';field.value='2026-02-30';await p.hooks.refreshPersonalWorkspace();assert.match(p.$('workspace-status').textContent,/有效日期/);assert.equal(p.calls.length,before);if(period==='week'){field.value='2026-11-17';await p.hooks.refreshPersonalWorkspace();assert.match(p.$('workspace-status').textContent,/周一/);assert.equal(p.calls.length,before);}field.value='2026-11-16';
    const content=node=>[node.textContent,...node.children.map(content)].join(' '),tool='lyra.reports.'+(period==='day'?'daily':'weekly')+'.mine';
    const facts={assessment_scope:period==='day'?'saved_personal_day':'saved_personal_week',node_id:'node-a',[period]:'2026-11-16',timezone:'America/Vancouver',state:'saved',report:{coverage:'partial',timezone:'America/Vancouver',recorded_microseconds:0,total_usage_microseconds:null,retained_gap_microseconds:0,session_microseconds:null}};
    const card=content(p.hooks.workspaceSavedReport({tool,facts}));
    const access={weekly_reports_available:true,daily_weekly_reports_available:true,nodes:[{node_id:'node-a',mine:true}]};
    p.hooks.state.session.usage_access=access;
    const savedLink=overrides=>p.hooks.workspaceSavedReport({tool,facts:{...facts,...overrides}}).querySelector('a');
    const ref=period==='day'?{day:'2026-11-22',source:'saved_weekly_report'}:{};
    assert.equal(savedLink(ref).href,(layout.account==='/account'?'/usage':'/internal/usage/ui')+
      '#weekly?node=node-a&scope=mine&week=2026-11-16'+(period==='day'?'&day=2026-11-22':''));
    assert(!savedLink({[period]:'2026-11-31',source:'saved_weekly_report'}));
    assert(!savedLink({day:'2026-11-22',source:'calendar_day'}));
    if(period==='day'){
      const now=new Date();now.setUTCDate(now.getUTCDate()-1);
      const daily={source:'calendar_day',timezone:'UTC',day:now.toISOString().slice(0,10),report:{...facts.report,timezone:'UTC'}};
      assert.equal(savedLink(daily).href,(layout.account==='/account'?'/usage':'/internal/usage/ui')+
        '#records?node=node-a&period=day&day='+daily.day+'&zone=UTC');
      assert(!savedLink({...daily,timezone:'America/Vancouver'}));
      assert(!savedLink({...daily,day:'2024-05-10'}));
      access.nodes[0].mine=false;assert(!savedLink(daily));
    }
    access.nodes[0].mine=false;assert(!savedLink(ref));
    assert.match(card,/0 GPU 小时/);assert.match(card,/完整用量未知/);assert.match(card,/会话占用 未知/);assert.match(card,/部分覆盖/);assert.match(card,/温哥华时间/);
    const summary=overrides=>content(p.hooks.workspaceSavedReport({tool,facts:{...facts,report:{...facts.report,...overrides}}}));
    const zero=summary({coverage:'complete',total_usage_microseconds:0,session_microseconds:0});
    assert.equal(zero.match(/0 GPU 小时/g).length,1);
    assert.match(zero,/会话占用与记录相同/);
    if(period==='week')assert.match(zero,/2026-11-16 – 2026-11-22/);
    const small=summary({recorded_microseconds:120000000,retained_gap_microseconds:1000000,session_microseconds:121000000});
    assert.match(small,/0.033 GPU 小时/);assert.match(small,/核实短空档 < 0.001 GPU 小时/);assert.match(small,/会话占用 0.034 GPU 小时/);
    assert.match(content(p.hooks.workspaceSavedReport({tool,facts:{...facts,state:'not_saved',report:null}})),/不代表用量为零/);
    assert.match(content(p.hooks.workspaceSavedReport({tool,reason:'access_denied'})),/没有此项查看权限/);
    assert.equal(p.control.submitted,0);checks+=4;
  }
  {
    const reads=[];
    const p=await page(layout,{overview:body=>new Promise(resolve=>reads.push({body,resolve}))});
    p.hooks.state.session.workspace_overview_available=true;
    p.$('workspace-detail').hidden=false;
    const ids=['plugin.aris.own_reminders','plugin.aris.delay_reminder'];
    p.hooks.setWorkflowCatalog(ids.map((id,index)=>({
      manifest:layout.workflow_manifests.find(item=>item.plugin_id===id),fingerprint:String(index).repeat(64)
    })));
    const menu=p.$('workspace-workflow'),refresh=p.$('workspace-refresh');
    menu.value=ids[0];
    const first=menu.listeners.change[0]();await settle();
    menu.value=ids[1];
    const second=menu.listeners.change[0]();await settle();
    assert.deepEqual(reads.map(r=>r.body.request.plugin_id),[ids[0],ids[0]]);
    reads[0].resolve({body:{state:'completed',read_at:new Date().toISOString(),tasks:[]}});
    await first;
    assert(refresh.disabled);
    assert.equal(p.$('workspace-status').textContent,'');
    assert.equal(p.$('workspace-facts').children.length,0);
    reads[1].resolve({body:{tasks:[{tool:'nova.reminders.mine',state:'available',fact:{facts:{reminders:[],next_cursor:null}}}]}});
    await second;
    assert.match(p.$('workspace-status').textContent,/没有可修改/);
    assert.equal(refresh.disabled,false);
    assert.equal(p.control.submitted,0);checks++;
  }
  for(const action of ['available','empty','stale']){
    const values=action==='empty'?[]:[{id:'own-reminder',text:'<b>Own pending reminder</b>',due_at:'2099-02-01T09:00:00Z',state:'scheduled'},{id:'old-reminder',text:'Old cancelled reminder',due_at:'2099-02-01T09:00:00Z',state:'cancelled'}];
    const p=await page(layout,{workflowReminders:values,holdReminderList:action==='stale',moreReminders:action==='available'});p.$('workspace-detail').hidden=false;
    const manifest=layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.delay_reminder');
    p.hooks.setWorkflowCatalog([manifest,layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.own_reminders')].map(manifest=>({manifest,fingerprint:'f'.repeat(64)})));p.$('workspace-workflow').value=manifest.plugin_id;
    const loading=p.hooks.workflowFields();await settle();
    const input=p.$('workspace-parameters').querySelectorAll('[data-workflow-parameter]').find(node=>node.dataset.workflowParameter==='reminder_id');
    assert(input);assert.equal(p.control.submitted,0);
    const reads=p.calls.filter(call=>call.path===layout.account+'/general');assert.equal(reads.length,1);assert.equal(JSON.parse(reads[0].body).request.plugin_id,'plugin.aris.own_reminders');
    if(action==='stale'){p.hooks.state.epoch++;p.control.releaseReminders();await loading;assert(input.disabled);assert.equal(input.children[0].textContent,'正在读取本人待办提醒…');}
    else{await loading;assert.equal(input.value,'','selecting a target requires the member');assert.equal(input.disabled,action==='empty');assert.equal(input.children.length,action==='empty'?1:2);if(action==='available'){assert.equal(input.children[1].value,'own-reminder');assert(input.children[1].textContent.includes(values[0].text));assert(p.$('workspace-status').textContent.includes('20 条'));}else assert(p.$('workspace-status').textContent.includes('没有可修改'));}
    checks++;
  }
  for(const action of ['cancel','save','changed','scope','expired','stale']){
    const p=await page(layout,{changeBatch:action==='changed',...(action==='scope'?{scope:{type:'node',id:'node-a'}}:{})});
    p.$('workspace-detail').hidden=false;
    const proposals=[0,1].map(index=>({token:String(index).repeat(64),expires_at:action==='expired'?'2020-01-01T00:00:00Z':'2099-01-01T00:00:00Z',preview:{operation:'create',parameters:{text:'Reminder '+index,due_at:'2099-02-0'+(index+1)+'T12:00:00Z'}}}));
    const card=p.hooks.workflowBatch(proposals),button=card.children.find(node=>node.tagName==='button');
    if(action==='stale')p.hooks.state.epoch++;
    for(const click of button.listeners.click)click();
    assert.equal(p.control.submitted,0);
    if(['expired','stale'].includes(action)){assert.equal(p.hooks.state.intent,null);if(action==='expired')assert(p.$('workspace-status').textContent.includes('过期'));checks++;continue;}
    assert.equal(p.$('review-title').textContent,'确认提醒');assert(p.$('review-content').children.some(node=>node.textContent.includes('Reminder 1')));
    p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
    if(action==='cancel')assert.equal(p.control.submitted,0);
    else if(['changed','scope'].includes(action)){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
    else {assert.equal(p.control.command,'plugin.create_reminders');assert.deepEqual(p.control.parameters.tokens,proposals.map(proposal=>proposal.token));p.control.phase='succeeded';await p.tick();assert.equal(p.$('review-status').textContent,'2 条提醒已创建。');assert(button.hidden);}
    checks++;
  }
  {
    const p=await page(layout),content=node=>[node.textContent,...node.children.map(content)].join(' ');
    p.hooks.ownQuota.configure(['node-a']);
    const quota={owner_id:'operator',node_id:'node-a',state:'not_selected'};
    assert.match(content(p.hooks.workspaceQuota({facts:quota})),/我的当前周额度.*尚未选择可用策略/);
    assert.doesNotMatch(content(p.hooks.workspaceQuota({facts:{...quota,owner_id:'other',state:'unlimited'}})),/不限额/);
    const recent=(status,hour)=>({status,gpu_uuid:'a',start_at:'2026-12-01T'+hour+':00:00Z',end_at:'2026-12-01T'+hour+':30:00Z'});
    const bookings=reservations=>p.hooks.workspaceReservations({facts:{labels:[{gpu_uuid:'a',node_id:'node-a',index:0}],page:{reservations,next_cursor:'more'}}},'2026-12-01T12:00:00Z');
    const old=[recent('cancelled','16'),recent('active','11'),recent('completed','10')];
    const upcoming=bookings([recent('confirmed','15'),...old,recent('confirmed','13')]);
    assert.match(content(upcoming),/13:00.*15:00.*历史预约（3）.*已取消.*时段已过.*已结束.*查看全部预约/);
    assert(!upcoming.querySelector('.workspace-history').open);
    assert.match(content(bookings(old)),/近期记录中没有.*历史预约（3）.*仅显示最近/);
    const reminder=p.hooks.workspaceReminders({facts:{reminders:[{text:'<script>private reminder</script>',due_at:'2026-12-03T00:00:00Z',state:'scheduled'}],next_cursor:'more'}});
    assert.match(content(reminder),/等待提醒/);assert.match(content(reminder),/前 20 条/);assert(reminder.querySelector('.reminder-body').textContent==='<script>private reminder</script>' && !reminder.querySelector('script'),'reminder content is plain text');
    assert.match(content(p.hooks.workspaceReminders({facts:{reminders:[],next_cursor:null}})),/当前没有待办提醒/);
    assert.match(content(p.hooks.workspaceReminders({reason:'access_denied'})),/没有此项查看权限/);assert.equal(p.control.submitted,0);checks+=2;
  }
  for(const action of ['cancel','save','changed','scope']){
    const p=await page(layout,{changeRestoration:action==='changed',...(action==='scope'?{scope:{type:'node',id:'node-a'}}:{})});let saved=false;
    p.hooks.begin('plugin.restore_read_workflow',{plugin_id:'plugin.fixture.status',expected_revision:2,source_revision:1,source_fingerprint:'a'.repeat(64),version:'2.0.1',approved_permissions:['vega.hardware.general'],enabled:false},[],null,{title:'恢复扩展历史版本',lines:['从修订1恢复为新版本2.0.1'],onSaved:()=>{saved=true;}});
    assert.equal(p.control.submitted,0);assert.equal(p.$('review-title').textContent,'确认扩展变更');
    p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
    if(action==='cancel')assert.equal(p.control.submitted,0);
    else if(['changed','scope'].includes(action)){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
    else{assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert(saved);assert.equal(p.$('review-status').textContent,'扩展已恢复为新版本。');}
    checks++;
  }
  for(const action of ['cancel','save','changed','scope']){
    const p=await page(layout,{changeWatch:action==='changed',...(action==='scope'?{scope:{type:'node',id:'node-a'}}:{})});
    let saved=false;
    p.hooks.begin('gpu_watch.create_own',{id:'11111111-1111-4111-8111-111111111111',node_id:'node-a',expires_at:'2026-12-01T23:00:00Z'},[],null,{title:'确认开启 GPU 空闲提醒',scope:{type:'global',id:'*'},lines:['node-a','仅提醒本人一次'],onSaved:()=>{saved=true;}});
    assert.equal(p.control.submitted,0);assert.equal(p.$('review-title').textContent,'确认提醒');
    p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
    if(action==='cancel')assert.equal(p.control.submitted,0);
    else if(['changed','scope'].includes(action)){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
    else{assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert(saved);assert.equal(p.$('review-status').textContent,'GPU 空闲提醒已开启。');}
    checks++;
  }
  for(const action of ['cancel','save','changed','scope','expired','stale']){
    const p=await page(layout,{changeHandoff:action==='changed',scope:action==='scope'?{type:'global',id:'*'}:{type:'node',id:'node-a'}});
    p.$('workspace-detail').hidden=false;
    const start=new Date(Date.now()+1200000).toISOString(),end=new Date(Date.now()+1800000).toISOString();
    const proposal={command:'plugin.create_reservation',token:'original-booking-draft',expires_at:new Date(Date.now()+(action==='expired'?-1000:300000)).toISOString(),preview:{resource_label:{node_id:'node-a',index:0,model:'Fixture A6000'},proposal:{parameters:{start_at:start,end_at:end,purpose:'My booking draft'},assessment:{code:'AVAILABLE'}}}};
    const card=p.hooks.workflowBooking(proposal),button=card.children.find(value=>value.tagName==='button');
    if(action==='stale')p.hooks.state.epoch++;
    button.listeners.click[0]();assert.equal(p.control.submitted,0);
    if(['expired','stale'].includes(action))assert(!p.$('review-dialog').open);
    else{
      assert(p.$('review-dialog').open);assert.equal(p.$('review-title').textContent,'确认预约变更');
      assert(p.$('review-content').children.some(value=>value.textContent==='用途：My booking draft'));
      assert(!p.$('review-content').children.some(value=>value.textContent.includes(proposal.token)));
      p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
      if(action==='cancel')assert.equal(p.control.submitted,0);
      else if(['changed','scope'].includes(action)){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
      else{
        assert.equal(p.control.confirmed,1);assert.deepEqual(p.control.parameters,{token:proposal.token});p.control.phase='succeeded';await p.tick();
        assert.equal(p.$('review-status').textContent,'预约已创建。');assert(button.hidden);
        button.listeners.click[0]();assert.equal(p.control.submitted,1);
      }
    }
    checks++;
  }
  for(const action of ['cancel','save','changed','expired','stale','repeat-save','repeat-cancel']){
    const p=await page(layout,{changeHandoff:action==='changed'});
    p.$('workspace-detail').hidden=false;
    const proposal={command:'plugin.create_reminder',token:'original-signed-draft',expires_at:new Date(Date.now()+(action==='expired'?-1000:300000)).toISOString(),preview:{operation:'create',parameters:{text:'My reminder draft',due_at:new Date(Date.now()+900000).toISOString(),...(action.startsWith('repeat-')?{repeat:{frequency:'weekly',timezone:'America/New_York',until:null}}:{})}}};
    const card=p.hooks.workflowProposal(proposal),button=card.children.find(v=>v.tagName==='button');
    if(action==='stale')p.hooks.state.epoch++;
    button.listeners.click[0]();
    assert.equal(p.control.submitted,0,'a preview never saves before confirmation');
    if(['expired','stale'].includes(action)){
      assert(!p.$('review-dialog').open);
      if(action==='expired')assert(p.$('workspace-status').textContent.includes('已过期'));
    } else {
      assert(p.$('review-dialog').open);assert.equal(p.$('review-title').textContent,'确认提醒');
      assert(p.$('review-content').children.some(v=>v.textContent==='My reminder draft'));
      assert(!p.$('review-content').children.some(v=>v.textContent.includes(proposal.token)));
      if(action.startsWith('repeat-'))assert(p.$('review-content').children.some(v=>v.textContent.includes('每周') && v.textContent.includes('America/New_York') && v.textContent.includes('持续至停止')));
      p.hooks.operate(['cancel','repeat-cancel'].includes(action)?'withdraw':'confirm');await settle();
      if(['cancel','repeat-cancel'].includes(action))assert.equal(p.control.submitted,0);
      else if(action==='changed'){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
      else {
        assert.deepEqual(p.control.parameters,{token:proposal.token});assert.equal(p.control.confirmed,1);
        p.control.phase='succeeded';await p.tick();
        assert.equal(p.$('review-status').textContent,action==='repeat-save'?'重复提醒已创建。':'提醒已创建。');assert(button.hidden);
        assert(card.children.some(v=>v.textContent===(action==='repeat-save'?'重复提醒已创建。':'提醒已创建。')));
        button.listeners.click[0]();assert.equal(p.control.submitted,1,'saved drafts cannot be submitted again');
      }
    }
    checks++;
  }
  for(const [command,action] of [['reservation.admin_cancel','确认取消预约'],['reservation.admin_release','确认释放预约'],['identity.manage_node_reservations','确认修改权限']]){
    const p=await page(layout);let returned=0;
    p.hooks.begin(command,{},[],null,{title:action,lines:[],scope:{type:'global',id:'*'},returnToForm(){returned++;}});
    assert.equal(p.$('confirm-review').textContent,action);
    p.hooks.operate('withdraw');p.$('review-dialog').listeners.close[0]();
    assert.equal(returned,1);assert.equal(p.control.submitted,0);assert(!p.hooks.state.intent);
  }
  for(const command of ['reservation.admin_cancel','reservation.admin_release']){
    let refreshed=0;const p=await page(layout);
    p.hooks.begin(command,{reservation_id:'fixture-reservation',expected_owner_id:'member-a',expected_version:3,reason:'Administrator test'},[],null,{title:'确认管理员预约操作',lines:['Member A','不会停止 GPU 程序'],scope:{type:'global',id:'*'},onSaved:async()=>{refreshed++;}});
    assert.equal(p.control.submitted,0);assert(!p.$('review-content').children.some(v=>v.textContent==='本人的预约'));
    p.hooks.operate('confirm');await settle();assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert.equal(refreshed,1);
    assert(p.$('review-status').textContent.includes(command==='reservation.admin_cancel'?'已取消这笔预约':'已释放剩余预约时段'));checks++;
  }
  {
    const p=await page(layout,{changeAdminOwner:true});p.hooks.begin('reservation.admin_cancel',{reservation_id:'fixture-reservation',expected_owner_id:'member-a',expected_version:3,reason:'Administrator test'},[],null,{title:'确认管理员预约操作',lines:['Member A'],scope:{type:'global',id:'*'}});
    p.hooks.operate('confirm');await settle();assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal,'a changed owner blocks confirmation');checks++;
  }
  {
    const p=await page(layout);let returns=0;
    p.hooks.begin('maintenance.publish_calendar',{node_id:'node-a',windows:[],targets:[]},[],null,
      {title:'确认维护日历',lines:['已有预约保持不变'],scope:{type:'node',id:'node-a'},returnToForm(){returns++;}});
    assert.equal(p.$('withdraw-review').textContent,'返回修改');
    assert.equal(p.$('confirm-review').textContent,'确认保存维护日历');
    p.hooks.operate('withdraw');p.$('review-dialog').listeners.close[0]();
    assert.equal(returns,1);assert.equal(p.control.submitted,0);assert(!p.hooks.state.intent);
  }
  for(const changeMaintenance of [false,true]){
    let refreshed=0;
    const p=await page(layout,{changeMaintenance,scope:{type:'node',id:'node-a'}});
    p.hooks.begin('maintenance.publish_calendar',{node_id:'node-a',coverage:{start_at:'2026-11-19T00:00:00Z',end_at:'2026-11-26T00:00:00Z'},windows:[],targets:[]},[],null,{title:'确认维护日历',lines:['已有预约保持不变'],scope:{type:'node',id:'node-a'},onSaved:async()=>{refreshed++;}});
    assert.equal(p.control.submitted,0);p.hooks.operate('confirm');await settle();
    if(changeMaintenance){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
    else{assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert.equal(refreshed,1);assert.equal(p.$('review-status').textContent,'维护日历已保存。');}
    checks++;
  }
  for(const changeNode of [false,true]){
    const p=await page(layout,{changeNode});
    p.hooks.begin('identity.manage_node_reservations',{expected_revision:2,policy_fingerprint:'a'.repeat(64),changes:[{user_id:'member-id',node_ids:['node-a'],expected_fingerprint:'b'.repeat(64)}]},[],null,{title:'确认节点预约权限',lines:['Member：允许 node-a'],scope:{type:'global',id:'*'}});
    assert.equal(p.control.submitted,0);
    p.hooks.operate('confirm');await settle();
    if(changeNode){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal,'changed node selection blocks confirmation');}
    else {assert.equal(p.control.confirmed,1);p.control.phase='succeeded';await p.tick();assert.equal(p.$('review-status').textContent,'节点预约权限已保存。');}
    checks++;
  }
  {
    const p=await page(layout,{loseSubmit:true,scope:{type:'node',id:'node-a'}});
    p.hooks.begin('usage.review_shared_week',{day:'2026-11-21'},[],null,{title:'共享用量',lines:[],scope:{type:'node',id:'node-a'}});
    p.hooks.operate('confirm');await settle();
    assert.match(p.$('review-status').textContent,/正在自动核对/);
    assert(!p.$('review-status').classList.contains('error'));
    p.$('review-dialog').close();p.$('review-dialog').listeners.close[0]();
    assert(!p.$('resume-review').hidden);
    await p.tick();p.control.phase='succeeded';await p.tick();
    assert.equal(p.$('resume-review').textContent,'查看保存结果');
    const count=p.calls.length;p.$('resume-review').listeners.click[0]();await settle();
    assert.equal(p.calls.length,count,'opening the receipt does not submit or read again');
    assert.equal(p.$('review-status').textContent,'共享用量核对结果已保存。');
    checks++;
  }
  for(const [command,success] of [
    ['usage.publish_report_correction','报告修订已保存。'],
    ['usage.cancel_report_correction','准备已停止，原报告保持不变。'],
    ['usage.review_shared_week','共享用量核对结果已保存。'],
    ['usage.seal_shared_day','所选共享时段的来源已保存。'],
  ]){
    let refreshed=0;
    const p=await page(layout,{scope:{type:'node',id:'node-a'}});
    p.hooks.begin(command,{day:'2026-11-21',work_id:'fixture-work'},[],null,{title:'确认报告修订',lines:['保留原始结果'],scope:{type:'node',id:'node-a'},onSaved:async()=>{refreshed++;}});
    assert.equal(p.control.submitted,0);
    p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,1);
    p.control.phase='succeeded';await p.tick();
    assert.equal(refreshed,1);
    assert.equal(p.$('review-status').textContent,success);
    checks++;
  }
  {
    const p=await page(layout,{scope:{type:'node',id:'node-a'}});
    p.hooks.begin('usage.seal_shared_day',{day:'2026-11-21',first_seq:103456,last_seq:103499},[],null,{title:'保存共享来源',lines:['所选时段'],scope:{type:'node',id:'node-a'}});
    assert.equal(p.$('review-title').textContent,'确认保存共享来源');
    p.hooks.operate('withdraw');await settle();
    assert.equal(p.control.submitted,0);assert.equal(p.control.confirmed,0);checks++;
  }
  {
    const p=await page(layout,{scope:{type:'node',id:'node-a'},changeReport:true});
    p.hooks.begin('usage.publish_report_correction',{day:'2026-11-21',work_id:'fixture-work'},[],null,{title:'确认报告修订',lines:[],scope:{type:'node',id:'node-a'}});
    p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0);
    assert(p.hooks.state.intent.terminal,'a changed report target blocks confirmation');
    checks++;
  }
  assert(!layout.html.includes('id="account-remember"'));
  assert(!layout.source.includes("$('account-remember')"));
  assert(!layout.html.includes('Administrator migration'));
  assert(layout.html.indexOf('id="login-intro"')<layout.html.indexOf('id="auth-activate"'));
  assert(layout.html.indexOf('id="auth-activate"')<layout.html.indexOf('id="login-form"'));
  assert(layout.html.indexOf('id="login-form"')<layout.html.indexOf('id="auth-reset"'));
  {
    let now=Date.now();
    class Clock extends Date {static now(){return now;}}
    const p=await page(layout,{signedOut:true,Date:Clock});
    p.$('login-username').value='test-only';p.$('login-password').value='fixture-password-123';
    p.$('login-form').listeners.submit[0]({preventDefault(){}});await settle();
    assert.equal(p.$('notice').textContent,'Please sign in to continue');
    assert(p.$('notice').classList.contains('error'));
    p.$('auth-reset').listeners.click[0]();
    assert(p.$('notice').hidden,'switching to password reset clears the previous login error');
    assert.equal(p.$('invitation-username').value,'test-only');
    assert(!p.$('invitation-password').value);
    p.$('invitation-username').listeners.keydown[0]({key:'Enter',preventDefault(){}});
    assert(!p.calls.some(call=>call.path===layout.account+'/invitation'),'keyboard focus does not send a code');
    p.$('invitation-form').listeners.submit[0]({preventDefault(){}});await settle();
    assert(!p.$('notice').hidden,'current validation errors remain visible');
    p.$('invitation-username').value='test-only';
    await p.$('send-invitation').listeners.click[0]();
    assert(p.$('notice').hidden,'successful code delivery must not retain an earlier error');
    assert.equal(p.$('notice').classList.contains('error'),false);
    assert.equal(p.$('invitation-fields').hidden,false);
    assert.equal(p.$('invitation-message').textContent,'Check Slack for your invitation code.');
    assert.match(p.$('send-invitation').textContent,/60s/);
    now+=53000;await p.tick();assert.match(p.$('send-invitation').textContent,/7s/);
    await p.$('send-invitation').listeners.click[0]();
    assert.equal(p.calls.filter(call=>call.path===layout.account+'/invitation').length,1);
    now+=7000;await p.tick();
    assert.equal(p.$('send-invitation').textContent,'Resend invitation code');
    assert(!p.$('send-invitation').disabled);
    p.$('invitation-code').value='incorrect';
    await p.$('invitation-form').listeners.submit[0]({preventDefault(){}});
    assert.equal(p.$('notice').textContent,'Enter the six-digit invitation code from Slack.');
    assert(!p.$('notice').hidden,'actual errors in the reset flow remain visible');checks++;
  }
  {
    const p=await page(layout,{blockSubmit:true});
    p.hooks.begin('reservation.cancel',{reservation_id:'mine'},[],{label:'node-a · GPU 0',window:'10:00 – 11:00'});
    p.hooks.operate('confirm');await settle();
    p.$('review-dialog').close();p.$('review-dialog').listeners.close[0]();
    assert(!p.$('resume-review').hidden);
    p.control.release();await settle();
    assert.equal(p.control.submitted,1);
    assert.equal(p.control.confirmed,1);
    assert.equal(p.control.cancelled,0);
  }
  for(const [command,confirm,back] of [
    ['reminder.create_own','创建提醒','返回'],['reminder.replace_own','修改提醒','返回'],
    ['reminder.cancel_own','取消提醒','保留提醒'],['gpu_watch.cancel_own','取消空闲提醒','保留提醒'],
    ['plugin.stop_read_subscription','停止定时查询','继续定时查询'],
    ['plugin.reschedule_read_subscription','修改定时查询','返回'],
  ]){
    const p=await page(layout);
    p.$('reminder-text').value='Keep this draft';
    p.hooks.begin(command,{},[],null,{title:confirm,lines:['A reminder']});
    assert.equal(p.$('confirm-review').textContent,'确认'+confirm);
    assert.equal(p.$('withdraw-review').textContent,back);
    if(command==='reminder.replace_own')p.$('review-dialog').close();
    else p.hooks.operate('withdraw');
    assert(!p.$('review-dialog').open);
    p.$('review-dialog').listeners.close[0]();
    assert.equal(p.hooks.state.intent,null);
    assert.equal(p.$('reminder-text').value,'Keep this draft');
    assert(p.$('resume-review').hidden);
    assert.equal(p.control.submitted,0);assert.equal(p.control.cancelled,0);
  }
  for(const [action,label,back] of [
    ['create','新建预约','返回'],['extend','延长预约','返回'],['shorten','缩短预约','返回'],
    ['cancel','取消预约','保留预约'],['release','释放预约','保留预约'],
  ]){
    const p=await page(layout);
    p.$('booking-purpose').value='Draft';
    p.hooks.begin('reservation.'+action,{purpose:'Draft'},[],{label:'node-a · GPU 0',window:'10:00 – 11:00',previousEnd:'10:30'});
    if(['shorten','extend'].includes(action))assert(p.$('review-content').children.some(item=>item.textContent==='原结束时间 10:30'));
    assert.equal(p.$('confirm-review').textContent,'确认'+label);
    assert.equal(p.$('withdraw-review').textContent,back);
    if(action==='extend')p.$('review-dialog').close();
    else p.hooks.operate('withdraw');
    assert(!p.$('review-dialog').open);
    p.$('review-dialog').listeners.close[0]();
    assert.equal(p.hooks.state.intent,null);
    assert.equal(p.$('booking-purpose').value,'Draft');
    assert(p.$('resume-review').hidden);
    assert.equal(p.control.submitted,0);assert.equal(p.control.cancelled,0);
  }
  {
    const p=await page(layout);p.begin();
    assert.equal(p.$('review-title').textContent,'核对个人资料');assert.equal(p.$('withdraw-review').textContent,'返回');
    assert(p.$('review-dialog').open);assert.equal(p.$('confirm-review').disabled,false);
    assert.equal(p.$('review-dialog').classList.contains('preparing'),false);
    assert(p.$('review-content').children.length);assert.equal(p.control.submitted,0);
    p.hooks.operate('withdraw');await settle();
    assert.equal(p.control.submitted,0);assert.equal(p.control.cancelled,0);
    assert(!p.$('review-dialog').open);p.$('review-dialog').listeners.close[0]();
    assert.equal(p.hooks.state.intent,null);checks++;
  }
  {
    const p=await page(layout,{blockSubmit:true});p.begin();p.hooks.operate('confirm');
    assert.equal(p.$('review-status').textContent,'正在保存个人资料…');assert.equal(p.control.submitted,1);assert.equal(p.control.confirmed,0);
    p.control.release();await settle();assert.equal(p.control.confirmed,1);
    assert.notEqual(p.$('review-status').textContent,'个人资料已保存。');
    p.control.phase='succeeded';await p.tick();assert.equal(p.$('review-status').textContent,'个人资料已保存。');checks++;
  }
  {
    const p=await page(layout,{changeDetails:true});p.begin();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.awaitingUser);
    assert.equal(p.$('withdraw-review').textContent,'撤回申请');
    assert(p.$('review-status').textContent.includes('内容有变化'));
    assert(p.$('review-content').children.some(node=>node.textContent.includes('changed@example.test')));
    p.hooks.operate('confirm');await settle();assert.equal(p.control.confirmed,1);checks++;
  }
  {
    const p=await page(layout,{changeDetails:true});p.begin();p.hooks.operate('confirm');await settle();
    p.hooks.operate('withdraw');await settle();assert.equal(p.control.cancelled,1);assert.equal(p.control.confirmed,0);
    await p.tick();assert(p.hooks.state.intent.terminal);assert(p.$('review-status').textContent.includes('未保存更改'));checks++;
  }
  {
    const p=await page(layout,{loseSubmit:true});p.begin();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0);await p.tick();
    const submissions=p.calls.filter(call=>call.path===layout.commands);
    assert.equal(submissions.length,2);assert.equal(submissions[0].headers['Idempotency-Key'],submissions[1].headers['Idempotency-Key']);
    assert.equal(p.control.confirmed,1);checks++;
  }
  {
    const p=await page(layout,{wrongCommand:true});p.begin();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0);assert(p.$('confirm-review').disabled);assert(!p.hooks.state.intent.terminal);checks++;
  }
  {
    const p=await page(layout,{defaults:true});p.beginMember();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,1,'optional no-op defaults and the policy stamp do not require a second click');checks++;
  }
  {
    const p=await page(layout,{changeRole:true});p.beginMember();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0,'an added privilege change requires new consent');
    assert(p.hooks.state.intent.awaitingUser);assert(!p.$('confirm-review').disabled);checks++;
  }
  {
    const p=await page(layout,{phase:'failed'});p.begin();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);
    assert(p.$('review-status').textContent.includes('未保存更改。'));checks++;
  }
  for(const visited of [false,true]){
    const p=await page(layout);
    const visits=()=>p.calls.filter(call=>call.path===layout.account+'/directory').length;
    const directory=new URL('#members',p.location),profile=new URL('#profile',p.location);
    if(visited){
      await p.hooks.navigate(directory,{push:true});await settle();
      await p.hooks.navigate(profile,{push:true});await settle();
    }
    const before=visits();
    await p.hooks.applySavedChanges({command:'identity.edit_own_profile',selected:[],needsRefresh:true});
    assert.equal(visits(),before,'no admin directory read on a personal save');
    assert.equal(p.$('members-body').children.length,0);
    await p.hooks.navigate(directory,{push:true});await settle();
    assert.equal(visits(),before+1,'explicit reentry reads a fresh roster');
    checks++;
  }
  {
    const directoryMembers=['active','active','suspended'].map((status,i)=>({
      user_id:'member-'+i,external_id:'UX'+i,status,profile:{display_name:'Fixture '+i,timezone:'UTC'},
      mappings:[{node_id:'node-a',os_username:'linux'+i}]
    }));
    const memberAccess=directoryMembers.map(({user_id},i)=>({user_id,login_username:'login'+i,password_ready:i===1}));
    const waiting=await page(layout,{directoryMembers,memberAccess,holdDirectory:true});
    const show=waiting.hooks.navigate(new URL('#members',waiting.location),{push:true});
    await settle();
    assert.equal(waiting.hooks.state.view,'members');
    assert(waiting.hooks.state.directoryBusy && waiting.$('select-visible').disabled);
    assert(!waiting.$('filter').disabled && !waiting.$('sign-out').disabled);
    waiting.$('filter').value='linux1';waiting.$('filter').listeners.input[0]();
    await waiting.hooks.navigate(new URL('#profile',waiting.location),{push:true});
    assert(!waiting.$('account-edit').disabled);
    waiting.control.releaseDirectory();await show;await settle();
    assert.equal(waiting.hooks.state.view,'profile');
    assert(!waiting.hooks.state.directoryBusy);
    assert.equal(waiting.$('members-body').children.filter(row=>!row.hidden)[0].dataset.id,'UX1');
    const p=await page(layout,{directoryMembers,memberAccess});
    p.$('active-only').checked=true;await p.hooks.load('registered');
    const visible=()=>p.$('members-body').children.filter(row=>!row.hidden).map(row=>row.dataset.id).join(',');
    assert.equal(visible(),'UX0,UX1');
    for(const [query,key] of [['LINUX0','UX0'],['login1','UX1'],['','UX0,UX1']]){
      p.$('filter').value=query;p.$('filter').listeners.input[0]();assert.equal(visible(),key);
    }
    for(const [status,key] of [['ready','UX1'],['pending','UX0'],['suspended','UX2']]){
      p.$('member-activation').value=status;p.$('member-activation').listeners.change[0]();assert.equal(visible(),key);
    }
    assert(p.$('member-slack-active').hidden);
    const beforeFilters=p.calls.length;
    const checkbox=p.$('members-body').children.find(row=>!row.hidden).querySelector('input');
    checkbox.checked=true;checkbox.listeners.change[0]();
    p.$('member-activation').value='all';p.$('member-activation').listeners.change[0]();
    assert.equal(visible(),'UX0,UX1,UX2');
    assert.equal(p.$('selection-count').textContent,'已选 1 人');
    assert(!p.$('member-filter-reset').hidden);
    p.$('member-filter-reset').listeners.click[0]();
    assert(p.$('member-filter-reset').hidden);
    assert.equal(visible(),'UX0,UX1');
    assert.match(p.$('selection-count').textContent,/列表外 1 人/);
    assert.equal(p.calls.length,beforeFilters);
    assert.equal(p.control.submitted,0);
    await p.hooks.load('registered',true);
    assert(!p.$('previous-members').hidden);
    await p.$('previous-members').listeners.click[0]();
    assert.equal(JSON.parse(p.calls.at(-1).body).after,null);
    assert(p.$('previous-members').hidden);

  }
  {
    const p=await page(layout,{slackAvailable:true});
    const count=source=>p.calls.filter(call=>call.path===layout.account+'/'+source).length;
    await p.hooks.load('registered');
    p.$('filter').value='kept-search';p.$('active-only').checked=false;
    await p.hooks.load('slack');
    assert(!p.$('member-slack-active').hidden && p.$('member-activation-label').hidden);
    p.$('filter').value='slack-search';
    await p.hooks.load('registered');
    assert.equal(count('directory'),1);
    assert.equal(count('slack-members'),1);
    assert.equal(p.$('filter').value,'kept-search');
    assert.equal(p.$('active-only').checked,false);
    assert.equal(p.hooks.state.next,'second-page');
    await p.hooks.load('registered',true);
    assert.equal(JSON.parse(p.calls.at(-1).body).after,'second-page');
    await p.hooks.load('slack');
    assert.equal(p.$('filter').value,'slack-search');
    assert.equal(p.hooks.state.next,'slack-page');
    await p.hooks.load('registered');
    assert.equal(p.hooks.state.next,null);
    assert.equal(count('directory'),2);
    await p.hooks.load('registered',false,true);
    assert.equal(count('directory'),3,'manual refresh reads the current source once');
    await p.hooks.applySavedChanges({command:'identity.manage_members',selected:new Set()});
    assert.equal(count('directory'),4,'a saved change refreshes the visible source once');
    await p.hooks.load('registered');
    assert.equal(count('directory'),4);
    await p.hooks.load('slack');
    assert.equal(count('slack-members'),2,'saved changes invalidate the other source');
    await p.hooks.load('registered');await p.hooks.load('slack');
    assert.equal(count('directory'),4);
    assert.equal(count('slack-members'),2);
    checks++;
  }
  {
    let now=Date.now(),reads=0,preparing=0,shown=0;
    const week={};
    const calendar={configure(){},clear(){},beginNavigation(){preparing++;return week;},
      load(_reuse,_center,entry){assert.equal(entry,week);shown++;}};
    const events={};
    const p=await page(layout,{calendar,onDocument:(name,fn)=>(events[name] ||= []).push(fn),quotaNodes:['node-a'],Date:class extends Date{static now(){return now;}},
      overview:async()=>{reads++;return {body:{owner_id:'operator',node_id:'node-a',state:'not_selected'}};}});
    p.$('own-quota-node').value='node-a';
    p.control.holdSession=true;now+=61000;
    const target=new URL('#reservations',p.location);
    const moving=p.hooks.navigate(target,{push:true});
    await settle();
    assert.equal(reads,1,'quota is fetched alongside a required session check');
    assert.equal(preparing,1);assert.equal(shown,0);
    assert.equal(p.$('own-quota-result').children.length,0);
    p.control.releaseSession();await moving;await settle();
    assert.equal(p.location.hash,'#reservations');
    assert.equal(reads,1);assert(p.$('own-quota-result').children.length>0);
    assert.equal(preparing,1);assert.equal(shown,1);
    const change=hidden=>{p.document.hidden=hidden;events.visibilitychange.forEach(fn=>fn());};
    change(true);now+=59999;change(false);await settle();
    assert.equal(reads,1,'quick returns do not query the quota again');
    change(true);now+=1001;change(false);await settle();
    assert.equal(reads,1,'wait for the normal permission recheck on the same calendar');
    p.control.releaseSession();await settle();
    assert.equal(reads,2,'a long absence refreshes the selected quota');
    change(false);await settle();
    assert.equal(reads,2);assert.equal(preparing,1);assert.equal(shown,1,'preserve the calendar viewport');
    checks++;
  }
  {
    let release;
    const waiting=new Promise(resolve=>{release=resolve;});
    let loaded=false,remember;
    const usage={
      configure(_session,_go,_expire,replace){remember=replace;},destination:()=>({view:'records',ready:loaded}),
      prepare:()=>waiting,present(){loaded=true;return 'records';},close(){},clear(){},
    };
    const phone={matches:false,addEventListener(event,handler){this[event]=handler;}};
    let now=Date.now();
    const p=await page(layout,{usage,phone,Date:class extends Date{static now(){return now;}}});
    const shell=p.$('workbench-rail'), profile=p.$('profile-panel');
    assert.equal(profile.hidden,false);
    const menu=p.$('workbench-menu'),toggle=()=>menu.listeners.click[0]();
    const chat=p.$('chat-scroll');chat.clientHeight=200;chat.scrollTop=790;chat.scrollHeight=1000;
    toggle();assert(shell.classList.contains('compact-nav'));assert.equal(menu.title,'展开主导航');assert.equal(chat.scrollTop,1000);
    chat.scrollTop=200;toggle();assert.equal(chat.scrollTop,200);assert(!shell.classList.contains('compact-nav'));
    toggle();phone.matches=true;phone.change();assert(!shell.classList.contains('compact-nav'));
    toggle();assert(shell.classList.contains('is-open'));
    phone.matches=false;phone.change();assert(!shell.classList.contains('is-open'));assert(shell.classList.contains('compact-nav'));
    const profileUrl=new URL(p.location), path=layout.account==='/account'?'/usage':'/internal/usage/ui';
    const switchView=p.hooks.navigate(new URL(path,p.location),{push:true});
    await settle();
    assert(p.$('workspace').hidden,'hide the previous content while the destination loads');
    assert.equal(p.$('workbench-loading').hidden,false);
    assert.equal(p.$('workbench-loading-message').textContent,'正在加载…');
    assert(p.$('usage-module').hidden);
    assert.equal(p.location.href,profileUrl.href);
    release('records');await switchView;
    assert(p.$('workbench-loading').hidden);
    assert.equal(p.$('usage-module').hidden,false);
    assert.equal(p.location.pathname,path);
    remember('weekly?node=node-a&scope=mine&week=2026-12-07');
    assert.equal(p.location.hash,'#weekly?node=node-a&scope=mine&week=2026-12-07');
    await p.hooks.navigate(profileUrl,{push:true});
    remember('weekly');
    assert.equal(p.location.href,profileUrl.href);
    assert.equal(p.$('workbench-rail'),shell);assert(shell.classList.contains('compact-nav'));
    assert.equal(profile.hidden,false);
    await p.hooks.navigate(new URL(path,p.location),{push:true});
    assert(p.$('workbench-loading').hidden,'returning to a loaded module avoids another loading view');
    assert.equal(p.calls.filter(call=>call.path===layout.account+'/session').length,1);
    now+=61000;
    p.control.holdSession=true;
    const slow=p.hooks.navigate(profileUrl,{push:true});
    assert(p.$('workbench-loading').hidden,'no flash on a fast recheck');
    await p.tick();
    assert.equal(p.$('workbench-loading').hidden,false);
    assert(p.$('usage-module').hidden);
    assert.equal(p.location.pathname,path,'the URL changes only on success');
    const latest=p.hooks.navigate(new URL(path,p.location),{push:true});
    p.control.releaseSession();await Promise.all([slow,latest]);
    assert.equal(p.location.pathname,path);
    assert.equal(p.$('usage-module').hidden,false);
    assert(p.$('workbench-loading').hidden);
    assert.equal(p.calls.filter(call=>call.path===layout.account+'/session').length,2,'concurrent switches share a check');
    now+=61000;
    p.control.sessionFailure=true;
    const failed=p.hooks.navigate(profileUrl,{push:true});
    p.control.releaseSession();await failed;
    const retry=p.$('workbench-loading-retry');
    assert.equal(retry.hidden,false);
    p.control.holdSession=false;
    await retry.onclick();
    assert.equal(p.location.href,profileUrl.href);
    assert.equal(retry.onclick,null);
    assert(p.$('workbench-loading').hidden);
    checks++;
  }
}
console.log(`Member confirmation and navigation: ${checks} workflow checks passed across both URL layouts`);
