import assert from 'node:assert/strict';
import fs from 'node:fs';
import {Element,page,settle} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
let checks=0;
for(const layout of layouts){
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
    const reminder=p.hooks.workspaceReminders({facts:{reminders:[{text:'<script>private reminder</script>',due_at:'2026-12-03T00:00:00Z',state:'scheduled'}],next_cursor:'more'}});
    assert.match(content(reminder),/等待提醒/);assert.match(content(reminder),/前 20 条/);assert(reminder.children.some(node=>node.textContent==='<script>private reminder</script>'),'reminder content is plain text');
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
  for(const action of ['cancel','save','changed','expired','stale']){
    const p=await page(layout,{changeHandoff:action==='changed'});
    p.$('workspace-detail').hidden=false;
    const proposal={command:'plugin.create_reminder',token:'original-signed-draft',expires_at:new Date(Date.now()+(action==='expired'?-1000:300000)).toISOString(),preview:{operation:'create',parameters:{text:'My reminder draft',due_at:new Date(Date.now()+900000).toISOString()}}};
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
      p.hooks.operate(action==='cancel'?'withdraw':'confirm');await settle();
      if(action==='cancel')assert.equal(p.control.submitted,0);
      else if(action==='changed'){assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.terminal);}
      else {
        assert.deepEqual(p.control.parameters,{token:proposal.token});assert.equal(p.control.confirmed,1);
        p.control.phase='succeeded';await p.tick();
        assert.equal(p.$('review-status').textContent,'提醒已创建。');assert(button.hidden);
        assert(card.children.some(v=>v.textContent==='提醒已创建。'));
        button.listeners.click[0]();assert.equal(p.control.submitted,1,'saved drafts cannot be submitted again');
      }
    }
    checks++;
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
  for(const command of ['usage.publish_report_correction','usage.cancel_report_correction']){
    let refreshed=0;
    const p=await page(layout,{scope:{type:'node',id:'node-a'}});
    p.hooks.begin(command,{day:'2026-11-21',work_id:'fixture-work'},[],null,{title:'确认报告修订',lines:['保留原始结果'],scope:{type:'node',id:'node-a'},onSaved:async()=>{refreshed++;}});
    assert.equal(p.control.submitted,0);
    p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,1);
    p.control.phase='succeeded';await p.tick();
    assert.equal(refreshed,1);
    assert.equal(p.$('review-status').textContent,command==='usage.cancel_report_correction'?'准备已停止，原报告保持不变。':'报告修订已保存。');
    checks++;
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
    const p=await page(layout,{signedOut:true});
    p.$('login-username').value='test-only';p.$('login-password').value='fixture-password-123';
    p.$('login-form').listeners.submit[0]({preventDefault(){}});await settle();
    assert.equal(p.$('notice').textContent,'Please sign in to continue');
    assert(p.$('notice').classList.contains('error'));
    p.$('auth-reset').listeners.click[0]();
    assert(p.$('notice').hidden,'switching to password reset clears the previous login error');
    p.$('invitation-form').listeners.submit[0]({preventDefault(){}});await settle();
    assert(!p.$('notice').hidden,'current validation errors remain visible');
    p.$('invitation-username').value='test-only';
    await p.$('send-invitation').listeners.click[0]();
    assert(p.$('notice').hidden,'successful code delivery must not retain an earlier error');
    assert.equal(p.$('notice').classList.contains('error'),false);
    assert.equal(p.$('invitation-fields').hidden,false);
    assert.equal(p.$('invitation-message').textContent,'Check Slack for your invitation code.');
    p.$('invitation-code').value='incorrect';
    await p.$('invitation-form').listeners.submit[0]({preventDefault(){}});
    assert.equal(p.$('notice').textContent,'Enter the six-digit invitation code from Slack.');
    assert(!p.$('notice').hidden,'actual errors in the reset flow remain visible');checks++;
  }
  {
    const p=await page(layout);p.begin();
    assert(p.$('review-dialog').open);assert.equal(p.$('confirm-review').disabled,false);
    assert.equal(p.$('review-dialog').classList.contains('preparing'),false);
    assert(p.$('review-content').children.length);assert.equal(p.control.submitted,0);
    p.hooks.operate('withdraw');await settle();
    assert.equal(p.control.submitted,0);assert.equal(p.control.cancelled,0);
    assert(p.hooks.state.intent.terminal);assert(p.$('review-status').textContent.includes('Nothing was saved'));checks++;
  }
  {
    const p=await page(layout,{blockSubmit:true});p.begin();p.hooks.operate('confirm');
    assert.equal(p.$('review-status').textContent,'Saving…');assert.equal(p.control.submitted,1);assert.equal(p.control.confirmed,0);
    p.control.release();await settle();assert.equal(p.control.confirmed,1);
    assert.notEqual(p.$('review-status').textContent,'Changes saved.');
    p.control.phase='succeeded';await p.tick();assert.equal(p.$('review-status').textContent,'Changes saved.');checks++;
  }
  {
    const p=await page(layout,{changeDetails:true});p.begin();p.hooks.operate('confirm');await settle();
    assert.equal(p.control.confirmed,0);assert(p.hooks.state.intent.awaitingUser);
    assert(p.$('review-status').textContent.includes('Some details changed'));
    assert(p.$('review-content').children.some(node=>node.textContent.includes('changed@example.test')));
    p.hooks.operate('confirm');await settle();assert.equal(p.control.confirmed,1);checks++;
  }
  {
    const p=await page(layout,{changeDetails:true});p.begin();p.hooks.operate('confirm');await settle();
    p.hooks.operate('withdraw');await settle();assert.equal(p.control.cancelled,1);assert.equal(p.control.confirmed,0);
    await p.tick();assert(p.hooks.state.intent.terminal);assert(p.$('review-status').textContent.includes('Nothing was saved'));checks++;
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
    assert(p.$('review-status').textContent.includes('Changes were not saved.'));checks++;
  }
  {
    const p=await page(layout,{slackAvailable:true});
    const count=source=>p.calls.filter(call=>call.path===layout.account+'/'+source).length;
    await p.hooks.load('registered');
    p.$('filter').value='kept-search';p.$('active-only').checked=false;
    await p.hooks.load('slack');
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
    let release;
    const waiting=new Promise(resolve=>{release=resolve;});
    let loaded=false;
    const usage={
      configure(){},destination:()=>({view:'records',ready:loaded}),
      prepare:()=>waiting,present(){loaded=true;return 'records';},close(){},clear(){},
    };
    const p=await page(layout,{usage});
    const shell=p.$('workbench-rail'), profile=p.$('profile-panel');
    assert.equal(profile.hidden,false);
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
    await p.hooks.navigate(profileUrl,{push:true});
    assert.equal(p.$('workbench-rail'),shell);
    assert.equal(profile.hidden,false);
    await p.hooks.navigate(new URL(path,p.location),{push:true});
    assert(p.$('workbench-loading').hidden,'returning to a loaded module avoids another loading view');
    assert.equal(p.calls.filter(call=>call.path===layout.account+'/session').length,1);
    checks++;
  }
}
console.log(`Member confirmation and navigation: ${checks} workflow checks passed across both URL layouts`);
