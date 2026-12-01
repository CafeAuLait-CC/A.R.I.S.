import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {randomUUID} from 'node:crypto';

class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.dataset={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  addEventListener(name,callback){this.listeners[name]=callback;}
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
  let blocked=false,changed=false,delayed=null;
  const request=async(path,body)=>{
    calls.push(body);
    if(body.action==='connections')return {connections:[{id:'model',label:'Fixture',model:'test',enabled:true,owned:true}],conversations:[conversation],recent_runs:[],active_run:null,can_manage_shared:false};
    if(body.action==='conversation')return {conversation,runs:[run],before_turn:null,can_continue:true,purpose:'nova'};
    if(body.action==='reminder_suggestion'){
      if(changed)throw Object.assign(Error('Changed'),{status:409});
      if(delayed)return new Promise(resolve=>{delayed=resolve;});
      return {proposal};
    }
    throw Error('Unexpected action '+body.action);
  };
  const surface=window.ARISModels({$,request,session:()=>session,reviewReminder:value=>reviews.push(value),held:()=>blocked});
  await surface.open();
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
