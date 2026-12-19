import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {randomUUID} from 'node:crypto';

class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.dataset={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  addEventListener(name,callback){this.listeners[name]=callback;}
  setAttribute(){}
  removeAttribute(name){delete this[name];}
  focus(){}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const walk=node=>node.children.flatMap(child=>child instanceof Element?[child,...walk(child)]:[]);
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(value=>[value[1],new Element()]));
  const $=id=>elements.get(id),window={},document={getElementById:()=>null,createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),querySelectorAll:()=>[]};
  const Option=function(text,value){const node=new Element('option');node.textContent=text;node.value=value;return node;};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,Option,setTimeout,clearTimeout,crypto:{randomUUID}});
  const session={epoch:1,session:{actor:{user_id:'owner',timezone:'UTC'}}},calls=[],reviews=[];
  const due=new Date(Date.now()+600000).toISOString(),now=new Date().toISOString();
  const original={id:'old-reminder',version:1,state:'scheduled',due_at:due,text:'Original body',repeat:{series_version:1,rule:{frequency:'daily',timezone:'UTC'}}};
  const proposal={operation:'replace',command:'reminder.replace_own',write_executed:false,reminder:original,parameters:{previous:{id:original.id,expected_version:1,expected_series_version:1},replacement:{id:'new-reminder',text:'Updated body',due_at:due,repeat:original.repeat.rule}}};
  const conversation={id:'dialogue',title:'Edit reminder',connection_id:'model',version:1,updated_at:now};
  const run={id:'answer',conversation_id:conversation.id,connection_id:'model',turn_index:1,prompt:'Change reminder',answer:'Prepared a preview.',state:'completed',purpose:'nova',created_at:now,evidence:[{id:'source',tool:'nova.reminders.replace_preview',read_at:now,facts:proposal}],reminder_suggestions:[{operation:'replace',evidence_id:'source',expires_at:new Date(Date.now()+300000).toISOString()}]};
  run.purpose='resources';run.evidence[0].task={plan_id:'read-plan',task_id:'preview',depends_on:['mine'],state:'available',references:{id:{task_id:'mine',path:['reminders',0,'id']}}};
  run.evidence.unshift({id:'mine',tool:'nova.reminders.mine',read_at:now,facts:{reminders:[original]},task:{plan_id:'read-plan',task_id:'mine',depends_on:[],state:'available'}});
  const quota={node_id:'node-a',mode:'enforced',source_version:1,period:{start_at:now,end_at:due},limit:{kind:'limited',gpu_seconds:604800},recorded_weighted_gpu_seconds:{numerator:7200,denominator:1},recorded_balance:{remaining_upper_bound_gpu_seconds:{numerator:594000,denominator:1},verified_short_gaps_included:true}};
  run.evidence.push({id:'quota',tool:'nova.quota.mine',read_at:now,facts:quota},{id:'unlimited',tool:'nova.quota.mine',read_at:now,facts:{...quota,limit:{kind:'unlimited'},recorded_balance:null}},{id:'no-policy',tool:'nova.quota.mine',read_at:now,facts:{node_id:'node-b',state:'not_selected',mode:'shadow'}});
  run.evidence[2].task={plan_id:'quota-workflow',task_id:'quota',depends_on:[],state:'available',workflow:{plugin_id:'plugin.fixture.quota',name:'本人额度查询',version:'1.2.0',fingerprint:'a'.repeat(64),revision:2}};
  const savedWeek={timezone:'America/Vancouver',saved_at:now,coverage:'partial',recorded_microseconds:3600000000,retained_gap_microseconds:0,session_microseconds:3600000000,total_usage_microseconds:null,version:{source:'published'},days:[{day:'2026-11-16',available:true,recorded_microseconds:3600000000,session_microseconds:3600000000},{day:'2026-11-17',available:false,recorded_microseconds:null,session_microseconds:null}]};
  run.evidence.push({id:'saved-week',tool:'lyra.reports.weekly.mine',read_at:now,facts:{node_id:'node-a',week:'2026-11-16',state:'saved',report:savedWeek}},{id:'missing-week',tool:'lyra.reports.weekly.mine',read_at:now,facts:{node_id:'node-a',week:'2026-11-09',state:'not_saved',report:null}},{id:'empty-week',tool:'lyra.reports.weekly.mine',read_at:now,facts:{node_id:'node-b',week:'2026-11-16',state:'saved',report:{...savedWeek,recorded_microseconds:0,session_microseconds:0}}});
  const savedDay={coverage:'partial',recorded_microseconds:3600000000,retained_gap_microseconds:null,session_microseconds:null,total_usage_microseconds:null,start_at:'2026-11-16T07:00:00Z',end_at:'2026-11-17T07:00:00Z'};
  run.evidence.push({id:'saved-day',tool:'lyra.reports.daily.mine',read_at:now,facts:{node_id:'node-a',day:'2026-11-16',timezone:'America/Vancouver',state:'saved',source:'calendar_day',report:savedDay}},{id:'missing-day',tool:'lyra.reports.daily.mine',read_at:now,facts:{node_id:'node-a',day:'2026-11-17',state:'not_saved',report:null}},{id:'zero-day',tool:'lyra.reports.daily.mine',read_at:now,facts:{node_id:'node-a',day:'2026-11-16',timezone:'America/Vancouver',state:'saved',source:'saved_weekly_report',version:{source:'published'},report:{...savedDay,coverage:'complete',recorded_microseconds:0,total_usage_microseconds:0,retained_gap_microseconds:0,session_microseconds:0}}});
  let blocked=false,changed=false,delayed=null,canManage=false;
  const request=async(path,body)=>{
    calls.push(body);
    if(body.action==='connections')return {connections:[{id:'model',label:'Fixture',model:'test',enabled:true,owned:true}],conversations:[conversation],recent_runs:[],active_run:null,can_manage_shared:canManage};
    if(body.action==='conversation')return {conversation,runs:[run],before_turn:null,can_continue:true,purpose:'nova'};
    if(body.action==='reminder_suggestion'){
      if(changed)throw Object.assign(Error('Changed'),{status:409});
      if(delayed)return new Promise(resolve=>{delayed=resolve;});
      return {proposal};
    }
    throw Error('Unexpected action '+body.action);
  };
  const slots=[],readNodes=[],watchChecks=[];
  let hardware={node_id:'node-a',observed_at:now,status:'ONLINE',telemetry_status:'CURRENT',
    gpus:[{index:1,state:'busy',utilization_percent:98,memory_used_mib:1024,memory_total_mib:2048}]},delayedRead;
  const readHardware=async node=>{readNodes.push(node);return delayedRead?new Promise(resolve=>{delayedRead=resolve;}):{hardware};};
  const idleAlert=(data,valid)=>{watchChecks.push(valid);return document.createElement('button');};
  const quotaReads=[];
  let resolveQuota;
  const readQuota=async node=>{quotaReads.push(node);return new Promise(resolve=>{resolveQuota=resolve;});};
  const surface=window.ARISModels({$,request,session:()=>session,readHardware,readQuota,idleAlert,findSlots:(node,hint)=>slots.push(hint?{node,...hint}:node),reviewReminder:value=>reviews.push(value),held:()=>blocked});
  await surface.open();
  Object.assign(session.session,{reservation_history_available:true,nodes:['node-a','node-b'],reservation_booking:{create_nodes:['node-a','node-c']}});
  const originalEvidence=run.evidence;
  run.evidence=['node-a','node-b','node-a','node-c'].map(node_id=>({tool:'vega.hardware.general',read_at:now,facts:{node_id,status:'STALE',gpus:[]}}));
  await surface.open();surface.present();
  const slotLinks=()=>walk($('models-messages')).filter(button=>/^找 .* 空档$/.test(button.textContent));
  assert.deepEqual(slotLinks().map(b=>b.textContent),['找 node-a 空档']);
  const live=walk($('models-messages')).filter(b=>/^查看 .* 现况$/.test(b.textContent));
  assert.deepEqual(live.map(b=>b.textContent),['查看 node-a 现况','查看 node-b 现况']);
  assert.equal(readNodes.length,0);
  const fresh=live[0];fresh.isConnected=true;
  const lines=()=>walk($('models-messages')).map(el=>el.textContent);
  await fresh.listeners.click();assert.deepEqual(readNodes,['node-a']);
  assert(lines().includes('GPU 1 · 使用中'));assert(lines().includes('1.0 / 2.0 GB'));
  assert(watchChecks[0]());
  hardware.telemetry_status='STALE';await fresh.listeners.click();
  assert(!watchChecks[0]());assert.equal(watchChecks.length,1);
  assert(!lines().includes('GPU 1 · 使用中'));assert(lines().includes('node-a · 暂无最新采样'));
  hardware.telemetry_status='CURRENT';
  delayedRead=true;const lateRead=fresh.listeners.click();await settle();
  assert(fresh.disabled);await fresh.listeners.click();assert.equal(readNodes.length,3);
  walk($('models-messages')).find(el=>el.textContent==='收起').listeners.click();
  delayedRead({hardware});await lateRead;delayedRead=null;
  assert(!lines().includes('GPU 1 · 使用中'));assert.equal(watchChecks.length,1);
  const link=slotLinks()[0];link.isConnected=true;
  blocked=true;link.listeners.click();blocked=false;
  session.session.reservation_history_available=false;link.listeners.click();
  session.session.reservation_history_available=true;assert.deepEqual(slots,[]);
  link.listeners.click();assert.deepEqual(slots,['node-a']);
  surface.leave();link.listeners.click();assert.equal(slots.length,1);
  session.session.reservation_booking.max_duration_seconds=7200;
  const query={gpu_uuid:'gpu-a',start_at:now,end_at:new Date(Date.parse(now)+600000).toISOString()};
  const assessment={query,code:'CONFLICT',resource:{node_id:'node-a',gpu_uuid:'gpu-a'}};
  const createPreview={tool:'nova.reservations.create_preview',read_at:now,facts:{proposal:{operation:'create',assessment,parameters:{purpose:'test'}}}};
  const check={tool:'nova.reservations.availability',read_at:now,facts:assessment};
  for(const evidence of [[...run.evidence,createPreview],[check]]){
    run.evidence=evidence;await surface.open();surface.present();
    const buttons=walk($('models-messages')).filter(el=>el.textContent.startsWith('找 node-a'));
    assert.deepEqual(buttons.map(b=>b.textContent),['找 node-a · 10 分钟空档']);
    buttons[0].isConnected=true;buttons[0].listeners.click();
    assert.deepEqual({...slots.pop()},{node:'node-a',from:Date.parse(now),minutes:10});
  }
  run.evidence=[{...check,facts:{...assessment,resource:{...assessment.resource,gpu_uuid:'other'}}},
    {...check,facts:{...assessment,code:'STALE_DATA'}},{...check,facts:{...assessment,resource:{...assessment.resource,node_id:'node-b'}}}];
  await surface.open();surface.present();
  assert(!walk($('models-messages')).some(el=>el.textContent.startsWith('找 node-')));
  Object.assign(session.session,{own_quota_nodes:['node-a'],usage_access:{weekly_reports_available:true,daily_weekly_reports_available:true,nodes:[{node_id:'node-a',mine:true}]}});
  run.evidence=originalEvidence;await surface.open();surface.present();
  const rechecks=walk($('models-messages')).filter(button=>/^核对 .* 本周额度$/.test(button.textContent));
  assert.deepEqual(rechecks.map(el=>el.textContent),['核对 node-a 本周额度']);
  const recheck=rechecks[0];recheck.isConnected=true;
  const beforeQuota=calls.length;
  const strip=new Element();strip.textContent='Quota snapshot';
  const readNow=recheck.listeners.click();
  await recheck.listeners.click();
  assert.deepEqual(quotaReads,['node-a']);
  resolveQuota({strip,assessedAt:now});await readNow;
  assert(lines().includes('Quota snapshot'));
  assert(walk($('models-messages')).some(el=>el.href===(layout.account==='/account'?'/usage':'/internal/usage/ui')+'#records?node=node-a&period=week'));
  assert.equal(calls.length,beforeQuota,'checking quota never resubmits the prompt');
  const lateQuota=recheck.listeners.click();
  session.session.own_quota_nodes=[];
  resolveQuota({strip,assessedAt:now});await lateQuota;
  assert(!lines().includes('Quota snapshot'));
  const texts=walk($('models-messages')).map(node=>node.textContent);
  assert(texts.includes('Nova · 修改提醒预览'));
  assert(texts.includes('组合查询 · 2 步'));assert(texts.some(text=>text.includes('Nova · 修改提醒预览 · 已完成')));assert(texts.includes('id 参数来自第 1 步：reminders → [0] → id'));
  assert(texts.includes('查询扩展：本人额度查询 · 版本 1.2.0'));
  assert(walk($('models-messages')).some(node=>node.tagName==='ol' && node.children.length===2),'reference details do not become extra numbered tasks');
  assert(texts.some(text=>text.startsWith('原提醒：') && text.includes('Original body')));
  assert(texts.some(text=>text.startsWith('更新为：') && text.includes('Updated body')));
  assert(texts.includes('Nova · 本人额度'));assert(texts.includes('当前周期额度：168.000 GPU 小时'));assert(texts.includes('剩余额度上界：165.000 GPU 小时'));
  assert(texts.includes('核实短空档已计入此边界。'));assert(texts.includes('当前策略不限额'));assert(texts.includes('此节点当时尚未选择策略，额度未核对。'));
  assert(texts.includes('node-b · 未选择策略'));
  assert(texts.includes('这是当时的本人额度核对，剩余上界不代表完整余额或可预约授权。'));
  assert(texts.includes('Lyra · 本人已保存周报'));assert(texts.includes('已记录 1.000 GPU 小时 · 核实短空档 0.000 GPU 小时 · 会话占用 1.000 GPU 小时'));
  assert(texts.includes('部分覆盖 · 完整用量 未知 · America/Vancouver'));assert(texts.includes('未保存'));assert(texts.includes('该周没有已保存的本人周报；这不表示用量为零。'));
  assert(texts.includes('已记录 0.000 GPU 小时 · 核实短空档 0.000 GPU 小时 · 会话占用 0.000 GPU 小时'));assert(texts.some(text=>text.includes('已发布修订')));
  assert(texts.includes('Lyra · 本人已保存日报'));assert(texts.includes('node-a · 2026-11-16 · 本人已保存日报 · America/Vancouver'));
  const dailyLinks=walk($('models-messages')).filter(node=>node.tagName==='a' && node.textContent==='查看当日 GPU 用量');
  assert(dailyLinks.some(node=>/^(?:\/internal\/usage\/ui|\/usage)#monthly\?node=node-a&month=2026-11&day=2026-11-16$/.test(node.href)));
  assert(dailyLinks.every(node=>!/[?&](?:owner|mode)=/.test(node.href)),'Personal source links never request another owner or node totals');
  assert(texts.includes('已记录 1.000 GPU 小时 · 核实短空档 未知 · 会话占用 未知'));assert(texts.includes('完整覆盖 · 完整用量 0.000 GPU 小时'));
  assert(texts.includes('该日没有已保存的本人日汇总；这不表示用量为零。'));assert(texts.some(text=>text.startsWith('周报生成前的已保存日汇总')));assert(texts.some(text=>text.startsWith('已发布周报修订中的日汇总')));
  const weeks=()=>walk($('models-messages')).filter(node=>node.href?.includes('#weekly?')).map(node=>node.href);
  assert(weeks().some(href=>href.endsWith('#weekly?node=node-a&scope=mine&week=2026-11-16')));
  assert(!weeks().some(href=>href.includes('scope=node')));
  session.session.usage_access.nodes[0].node=true;
  const originalQuota=run.evidence[2];canManage=true;
  run.evidence[2]={id:'node-week',tool:'lyra.reports.weekly.node',read_at:now,facts:{node_id:'node-a',week:'2026-11-16',state:'saved',report:{...savedWeek,users:[{display_name:'Private <b>name</b>',recorded_microseconds:3600000000,retained_gap_microseconds:null,session_microseconds:null}]}}};
  await surface.open();const nodeTexts=walk($('models-messages')).map(node=>node.textContent);assert(nodeTexts.includes('Lyra · 节点已保存周报'));assert(nodeTexts.includes('Private <b>name</b>'));assert(nodeTexts.includes('用户显示名为读取时的标签。'));assert(nodeTexts.includes('未知'));
  assert(weeks().some(href=>href.endsWith('#weekly?node=node-a&scope=node&week=2026-11-16')));
  assert(!walk($('models-messages')).some(node=>(node.innerHTML || '').includes('Private <b>name</b>')),'labels never become browser markup');
  run.evidence[2]={id:'node-day',tool:'lyra.reports.daily.node',read_at:now,facts:{node_id:'node-a',day:'2026-11-16',timezone:'America/Vancouver',state:'saved',source:'calendar_day',report:{...savedDay,users:[{display_name:'Daily private <b>name</b>',recorded_microseconds:3600000000,retained_gap_microseconds:null,session_microseconds:null}]}}};
  await surface.open();const dailyNodeTexts=walk($('models-messages')).map(node=>node.textContent);assert(dailyNodeTexts.includes('Lyra · 节点已保存日报'));assert(dailyNodeTexts.includes('node-a · 2026-11-16 · 节点已保存日报 · America/Vancouver'));assert(dailyNodeTexts.includes('Daily private <b>name</b>'));assert(dailyNodeTexts.includes('用户显示名为读取时的标签。'));
  assert(!walk($('models-messages')).some(node=>(node.innerHTML || '').includes('Daily private <b>name</b>')));
  run.evidence[2].facts={node_id:'node-a',day:'2026-11-17',state:'not_saved',report:null};await surface.open();assert(walk($('models-messages')).some(node=>node.textContent==='该日没有已保存的节点日汇总；这不表示用量为零。'));
  run.evidence[2]={id:'combined-week',tool:'lyra.reports.weekly.combined.node',read_at:now,facts:{node_ids:['node-a','node-b'],week:'2026-11-16',state:'partially_saved',gap_scope:'saved_subset',session_microseconds:null,report:{timezone:'UTC',coverage:'partial',verified_usage_microseconds:3600000000,total_usage_microseconds:null,verified_retained_gap_microseconds:0,nodes:[{node_id:'node-a',coverage:'partial',verified_usage_microseconds:3600000000,verified_retained_gap_microseconds:0},{node_id:'node-b',coverage:'missing',verified_usage_microseconds:null,verified_retained_gap_microseconds:null}]}}};
  await surface.open();const combinedTexts=walk($('models-messages')).map(node=>node.textContent);assert(combinedTexts.includes('Lyra · 跨节点已保存周报'));assert(combinedTexts.includes('已保存部分合计 1.000 GPU 小时 · 完整用量 未知'));assert(combinedTexts.includes('核实短空档（部分节点） 0.000 GPU 小时 · 会话占用 未知'));assert(combinedTexts.includes('未保存'));
  run.evidence[2].facts={node_ids:['node-a','node-b'],week:'2026-11-09',state:'not_saved',gap_scope:'not_assessed',session_microseconds:null,report:null};await surface.open();assert(walk($('models-messages')).some(node=>node.textContent==='所选节点该周还没有已保存的周报；这不表示用量为零。'));
  canManage=false;run.evidence[2]={id:'own-combined-week',tool:'lyra.reports.weekly.combined.mine',read_at:now,facts:{node_ids:['node-a','node-b'],week:'2026-11-16',state:'partially_saved',timezone:'America/Vancouver',recorded_microseconds:0,total_usage_microseconds:null,retained_gap_microseconds:null,gap_scope:'not_assessed',session_microseconds:null,nodes:[{node_id:'node-a',state:'saved',report:{...savedWeek,recorded_microseconds:0,session_microseconds:null}},{node_id:'node-b',state:'not_saved',report:null}]}};
  await surface.open();const ownCombinedTexts=walk($('models-messages')).map(node=>node.textContent);assert(ownCombinedTexts.includes('Lyra · 本人跨节点已保存周报'));assert(ownCombinedTexts.includes('本人已保存部分合计 0.000 GPU 小时 · 完整用量 未知'));assert(ownCombinedTexts.includes('各节点保存版本'));assert(ownCombinedTexts.includes('未保存'));assert(!ownCombinedTexts.includes('用户显示名为读取时的标签。'));
  run.evidence[2].facts={node_ids:['node-a','node-b'],week:'2026-11-09',state:'not_saved',recorded_microseconds:null,nodes:[]};await surface.open();assert(walk($('models-messages')).some(node=>node.textContent==='所选节点该周没有适用的本人保存周报；这不表示用量为零。'));
  run.evidence[2]={id:'saved-month',tool:'lyra.reports.monthly.mine',read_at:now,facts:{node_id:'node-a',month:'2026-11-01',timezone:'America/Vancouver',saved_days:7,days:Array(30).fill({}),recorded_microseconds:0,retained_gap_microseconds:null,session_microseconds:null}};
  await surface.open();const monthTexts=walk($('models-messages')).map(node=>node.textContent);assert(monthTexts.includes('Lyra · 本人月度用量'));assert(monthTexts.includes('node-a · 2026-11 · 本人每日汇总 · America/Vancouver'));assert(monthTexts.includes('已保存用量 0.000 GPU 小时 · 7 / 30 天有汇总'));
  assert(walk($('models-messages')).some(node=>node.tagName==='a' && node.textContent==='按月查看每日用量' && /^(?:\/internal\/usage\/ui|\/usage)#monthly\?node=node-a&month=2026-11$/.test(node.href)));
  run.evidence[2].facts={...run.evidence[2].facts,saved_days:0,recorded_microseconds:null};await surface.open();assert(walk($('models-messages')).some(node=>node.textContent==='已保存用量 未知 · 0 / 30 天有汇总'));
  canManage=false;run.evidence[2]=originalQuota;await surface.open();
  const button=walk($('models-messages')).find(node=>node.textContent==='核对修改提醒');assert(button);
  blocked=true;let before=calls.length;button.listeners.click();await settle();
  assert.equal(calls.length,before);assert.equal(reviews.length,0,'Another pending confirmation blocks handoff');
  blocked=false;button.listeners.click();await settle();
  assert.equal(calls.at(-1).action,'reminder_suggestion');assert.equal(calls.at(-1).evidence_id,'source');
  assert.equal(reviews.length,1);assert.equal(reviews[0].parameters.previous.id,original.id);
  assert(!calls.some(call=>call.command),'A model suggestion only hands off to the existing confirmation flow');
  changed=true;button.listeners.click();await settle();assert.equal(reviews.length,1);
  assert.match($('models-message').textContent,/已过期或提醒已改变/);
  changed=false;delayed=true;button.listeners.click();await settle();
  assert.equal(typeof delayed,'function');session.epoch++;session.session=null;surface.clear();
  delayed({proposal});await settle();assert.equal(reviews.length,1);assert.equal($('models-messages').children.length,0);
}
console.log('Assistant reminder edit: before/after facts, owner recheck handoff, held confirmation, stale suggestions and signed-out response cleanup passed');
