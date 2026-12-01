import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.open=false;this.classList={toggle(){},add(){},remove(){}};}
  get options(){return this.children;}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  addEventListener(name,callback){this.listeners[name]=callback;}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(setImmediate);};
const content=node=>[node.textContent,...node.children.map(content)].join(' ');
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[]};
  const Option=function(text,value){const node=new Element('option');node.textContent=text;node.value=value;return node;};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,Option});
  let state={epoch:1,session:{actor:{user_id:'admin'}}};
  const pending=[],call=input=>new Promise(resolve=>pending.push({input,resolve}));
  const panel=window.ARISDailyModelBudget({$,call,session:()=>state});
  const value=(version,admin=true)=>({version,can_manage:admin,can_start:true,state:version?'available':'unlimited',settings:{timezone:'America/Vancouver',daily_limit_tokens:version?100:0,daily_limit_usd:'0'},start_at:'2026-12-01T07:00:00Z',end_at:'2026-12-02T07:00:00Z',read_at:'2026-12-01T10:00:00Z',totals:{known_input_tokens:15,known_output_tokens:5,known_cost_usd:'0.00002',missing_input_reports:0,missing_output_reports:0,missing_cost_reports:0},in_progress:0});
  panel.configure(true);await panel.refreshVisible();assert.equal(pending.length,0,'Collapsed budgets do not read');
  $('models-daily-budget').open=true;$('models-daily-budget').listeners.toggle();assert.equal(pending.length,1);
  pending[0].resolve(value(0));await settle();assert.match(content($('models-budget-totals')),/今日已知 Token 20/);
  $('models-budget-tokens').value='100';$('models-budget-tokens').listeners.input();await panel.refreshVisible();assert.equal(pending.length,1,'Answer refreshes preserve an edited budget');
  $('models-budget-form').listeners.submit({preventDefault(){}});assert($('models-budget-dialog').open);
  assert.equal(pending.length,1,'Review is immediate and local');$('models-budget-cancel').listeners.click();assert(!$('models-budget-dialog').open);
  assert.equal(pending.length,1,'Cancel does not send');
  $('models-budget-form').listeners.submit({preventDefault(){}});$('models-budget-confirm').listeners.click();$('models-budget-confirm').listeners.click();
  assert.equal(pending.length,2);assert.equal(pending[1].input.action,'save_daily_budget');
  assert.equal(pending[1].input.request.expected_version,0);assert.equal(pending[1].input.request.settings.daily_limit_tokens,100);
  assert.equal($('models-budget-saving').textContent,'正在保存…');assert($('models-budget-confirm').disabled);
  pending[1].resolve(value(1));await settle();assert(!$('models-budget-dialog').open);
  assert.equal($('models-budget-status').textContent,'预算已保存。');assert.equal(pending.length,2,'Successful saves need no manual refresh');
  $('models-budget-refresh').listeners.click();panel.configure(false);pending[2].resolve(value(1));await settle();
  assert($('models-budget-form').hidden);assert.equal($('models-budget-totals').children.length,0,'Role change discards a delayed administrator total');
  $('models-daily-budget').open=true;$('models-daily-budget').listeners.toggle();pending[3].resolve(value(1,false));await settle();
  assert.equal($('models-budget-totals').children.length,0);assert($('models-budget-form').hidden);
  $('models-budget-refresh').listeners.click();state={epoch:2,session:null};panel.clear();pending[4].resolve(value(1));await settle();
  assert.equal($('models-budget-summary').textContent,'');assert.equal($('models-budget-totals').children.length,0);
}
console.log('Daily model budget: lazy reads, immediate local confirmation, no-send cancel, exact version saving, dirty drafts, member privacy and cleared-session replies passed');
