import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

process.env.TZ='America/Vancouver';
class Element {
  constructor(){this.children=[];this.listeners={};this.value='';this.hidden=false;this.textContent='';this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  setAttribute(){}
  scrollIntoView(){}
  addEventListener(name,fn){this.listeners[name]=fn;}
}
const content=node=>[node.textContent,...node.children.map(content)].join(' ');
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map(),$=id=>{if(!elements.has(id))elements.set(id,new Element());return elements.get(id);};
  const document={createElement:()=>new Element(),getElementById:$,querySelectorAll:()=>[],addEventListener(){}},window={};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,setTimeout});
  let state={epoch:1,session:{actor:{user_id:'member'}}};
  const pending=[],call=input=>new Promise(resolve=>pending.push({input,resolve}));
  const panel=window.ARISModelUsage({$,call,session:()=>state});
  const value=count=>({scope:'own',start_at:'2025-11-02T07:00:00Z',end_at:'2025-11-03T08:00:00Z',in_progress:0,by_model:[],totals:{attempts:count,known_input_tokens:count*10,known_output_tokens:0,completed:count,failed:0,interrupted:0,missing_input_reports:0,missing_output_reports:0,missing_cost_reports:count,known_cost_usd:'0'}});
  $('models-usage-period').value='all';$('models-usage-scope').value='own';
  panel.refresh();$('models-usage-period').value='today';$('models-usage-period').listeners.change();
  assert.equal(pending.length,2);assert.equal(new Date(pending[1].input.start_at).getHours(),0);
  pending[1].resolve(value(2));await settle();pending[0].resolve(value(1));await settle();
  assert.match(content($('models-usage')),/调用尝试 2/,'Late previous filters must not replace current data');
  assert.match($('models-usage-range').textContent,/America\/Vancouver/);
  $('models-usage-period').value='custom';$('models-usage-period').listeners.change();
  $('models-usage-start').value='2025-11-03';$('models-usage-end').value='2025-11-02';
  await panel.refresh();assert.equal(pending.length,2);assert.equal($('models-usage-export').disabled,true);
  $('models-usage-start').value='2025-11-02';panel.refresh();
  assert.equal(pending.length,3);
  assert.equal(new Date(pending[2].input.end_at)-new Date(pending[2].input.start_at),25*3600*1000,'Inclusive local dates preserve a 25-hour DST day');
  pending[2].resolve(value(3));await settle();
  $('models-usage-export').listeners.click();assert.equal(pending[3].input.action,'usage_export');
  assert.equal(pending[3].input.start_at,value(3).start_at);assert.equal(pending[3].input.end_at,value(3).end_at);
  state={epoch:2,session:null};panel.clear();pending[3].resolve({filename:'ignored.csv',content:'private'});await settle();
  assert.equal($('models-usage').children.length,0);assert.equal($('models-usage-export').disabled,true,'Logout cancels delayed downloads');
  state={epoch:3,session:{actor:{user_id:'member'}}};$('models-usage-scope').value='workspace';panel.configure(false);
  assert.equal($('models-usage-scope').value,'own');assert.equal($('models-usage-scope-label').hidden,true);
  state.session.actor.timezone='Asia/Tokyo';panel.configure(false);
  $('models-usage-period').value='custom';
  $('models-usage-start').value='2025-11-02';$('models-usage-end').value='2025-11-02';
  panel.refresh();
  assert.equal(pending[4].input.start_at,'2025-11-01T15:00:00.000Z');
  assert.equal(pending[4].input.end_at,'2025-11-02T15:00:00.000Z');
  pending[4].resolve(value(4));await settle();
  assert.match($('models-usage-range').textContent,/Asia\/Tokyo/);
  $('models-usage-period').value='previous_week';$('models-usage-period').listeners.change();
  assert.equal(Date.parse(pending[5].input.end_at)-Date.parse(pending[5].input.start_at),7*86400000);
  pending[5].resolve(value(5));await settle();
  const hours=(zone,date)=>{
    const span=window.arisCalendarWindow(zone,date,date);
    return (Date.parse(span.end_at)-Date.parse(span.start_at))/3600000;
  };
  assert.equal(hours('America/Toronto','2026-03-08'),23);
  assert.equal(hours('America/Toronto','2026-11-01'),25);
  assert.equal(hours('America/Sao_Paulo','2018-11-04'),23);
  assert.throws(()=>hours('Pacific/Apia','2011-12-30'));
  assert.throws(()=>hours('UTC','2025-02-29'));
  const dialogueCalls=[],dialogueCall=input=>new Promise(resolve=>dialogueCalls.push({input,resolve}));
  const dialogue=window.ARISConversationUsage({$,call:dialogueCall,session:()=>state});
  dialogue.select('first');await dialogue.refreshVisible();assert.equal(dialogueCalls.length,0,'Collapsed dialogue usage does not read');
  $('models-conversation-usage').open=true;$('models-conversation-usage').listeners.toggle();assert.equal(dialogueCalls.length,1);
  dialogue.select('second');assert.equal($('models-conversation-usage').open,false);
  $('models-conversation-usage').open=true;$('models-conversation-usage').listeners.toggle();assert.equal(dialogueCalls.length,2);
  const dialogueValue=(id,count)=>({...value(count),conversation_id:id,accepted_questions:count,read_at:'2025-11-03T08:00:00Z'});
  dialogueCalls[1].resolve(dialogueValue('second',2));await settle();dialogueCalls[0].resolve(dialogueValue('first',1));await settle();
  assert.match(content($('models-conversation-usage-rows')),/已受理问题 2/,'Late previous dialogues must not overwrite current usage');
  assert.match(content($('models-conversation-usage-rows')),/费用估算 未知/);
  $('models-conversation-usage-refresh').listeners.click();$('models-conversation-usage-refresh').listeners.click();assert.equal(dialogueCalls.length,3,'An in-progress read is not duplicated');
  const priced=dialogueValue('second',3);priced.totals.cost_basis='configured_estimate';priced.totals.known_cost_usd='0.123456';
  dialogueCalls[2].resolve(priced);await settle();assert.match($('models-conversation-usage-note').textContent,/已知估算 \$0.123456/);
  $('models-conversation-usage-refresh').listeners.click();
  state={epoch:4,session:null};dialogue.clear();dialogueCalls[3].resolve(dialogueValue('second',4));await settle();
  assert.equal($('models-conversation-usage-rows').children.length,0);assert($('models-conversation-usage').hidden);
}
console.log('Model usage: filter races, invalid dates, 25-hour day, exact export period, lazy dialogue reads, dialogue races and logout cancellation passed');
