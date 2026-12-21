import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element,settle} from './helpers/member_page.mjs';

const script=fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-weekly.js',import.meta.url),'utf8');
const values=new Map(), calls=[], messages=[], reveals=[];
const el=id=>{if(!values.has(id))values.set(id,new Element());return values.get(id);};
class Item extends Element {
  remove(){
    for(const parent of values.values())parent.children=parent.children.filter(child=>child!==this);
  }
  setAttribute(key,v){this[key]=v;}
}
el('weekly-detail').append(el('weekly-trend'));
const document={createElement:t=>new Item(t),createElementNS:(_,t)=>new Item(t)};
let current,resolveDaily,locked=false,amount=3,fail=false,planReply,plans=false;
const window={arisReportCorrections:{
  clear(){},attach(args){current=args;},reveal(...args){reveals.push(args);}
}};
vm.runInNewContext(script,{window,document,Intl,Date,console});
const node_id='node-a', week='2026-12-07', id='report', timezone='UTC';
const request=async(path,q)=>{
  if(path==='weekly/plans')return new Promise(resolve=>{planReply=items=>resolve({json:async()=>({items})});});
  calls.push(q.source);
  const data={id,node_id,scope:q.mode,timezone,days:[]};
  if(path==='weekly/query')return {json:async()=>({items:[{id,week,timezone,coverage:'partial',recorded_microseconds:3600000000}]})};
  if(q.source==='daily_sources')return {json:async()=>data};
  if(q.source==='daily_usage'){
    assert.equal(q.include_gpus,true);
    data.devices={'2026-12-07':[{index:1,microseconds:22000000},{index:null,microseconds:10000000}],
      '2026-12-08':[{index:2,microseconds:1000000}]};
    data.days=Array.from({length:7},(_,i)=>({day:'2026-12-'+String(7+i).padStart(2,'0'),available:i!==2,
      verified_usage_microseconds:i===0?32000000:0,verified_retained_gap_microseconds:null,
      verified_session_microseconds:null,coverage:'partial'}));
    if(fail)throw Error('unavailable');
    return new Promise(resolve=>{resolveDaily=()=>resolve({json:async()=>data});});
  }
  const original=q.version?.source==='original';
  return {json:async()=>({labels:{},view:{...data,original:{id},week,coverage:'complete',
    verified_usage_microseconds:(original?1:amount)*3600000000,total_usage_microseconds:null,
    verified_session_microseconds:null,start_at:week,end_at:'2026-12-14',saved_at:'2026-12-14',durations:[],
    version:{source:original?'original':'published'}}})};
};
const selections=[];
const weekly=window.createWeeklyUsage({el,request,selectDate:day=>selections.push(day),lock:value=>locked=value,isBusy:()=>locked,
  message:(value,error)=>{if(error)messages.push(value);},selection:()=>({node_id,mode:'node'}),
  plansAvailable:()=>plans,dailyReportsAvailable:()=>true,recordedReportsAvailable:()=>false,openSavedDay(){}});
weekly.active=true;
await weekly.load();
assert.deepEqual(messages,[]);
assert(!locked && resolveDaily,'the main weekly result is usable during the daily read');
const summary=el('weekly-list').querySelector('small');
assert.equal(summary.textContent,'3 GPU 小时 · UTC');
assert.equal(el('weekly-total').textContent,'3');
assert(!calls.includes('daily_sources'));
el('weekly-coverage').open=true;await el('weekly-coverage').ontoggle();
assert.equal(calls.filter(value=>value==='daily_sources').length,1);
assert.equal(el('weekly-coverage').ontoggle,null);
resolveDaily();await settle();
const graph=el('weekly-trend').querySelector('.weekly-daily-bars');
assert(graph);
assert.match(graph.querySelector('.week-unit').textContent,/GPU 秒.*斜纹/);
const bars=graph.querySelectorAll('rect');
assert.equal(bars.length,6,'no fake zero for a missing day');
assert.equal(bars[0].height,'80');
assert.equal(bars[1].height,'0');
const dateButtons=graph.querySelectorAll('button');
assert(dateButtons.every(button=>button['aria-pressed']==='false'),'no day selected by default');
assert.equal(graph.querySelectorAll('.week-device').length,0);
assert.match(graph.querySelector('.week-focus').textContent,/选择日期/);
dateButtons[0].listeners.click[0]();
assert.equal(dateButtons[0]['aria-pressed'],'true');
assert.match(graph.querySelector('.week-devices').children[0].textContent,/当天进程驻留时间/);
assert.equal(graph.querySelector('.week-device').children[0].textContent,'GPU 1');
assert.equal(graph.querySelector('.week-device').children[2].textContent,'68.8%');
assert.equal(graph.querySelector('.week-device').children[3].textContent,'22 秒');
assert.equal(graph.querySelectorAll('.week-device')[1].children[0].textContent,'编号未知');
const devices=graph.querySelector('.week-devices');
assert.equal(devices.querySelector('meter'),null);
assert.deepEqual(devices.querySelectorAll('rect').map(bar=>bar.width),['68.75%','31.25%']);
assert(graph.querySelector('.week-focus').children.some(child=>child.textContent==='进程驻留 32 秒'));
dateButtons[1].listeners.click[0]();
assert.equal(dateButtons[0]['aria-pressed'],'false');
assert.equal(dateButtons[1]['aria-pressed'],'true');
assert.equal(graph.querySelectorAll('.week-device').length,0);
assert.equal(calls.filter(value=>value==='daily_usage').length,1);
await current.reload();await settle();
const late=resolveDaily;
amount=5;fail=true;
await current.reload();await settle();
assert.equal(summary.textContent,'5 GPU 小时 · UTC');
assert.equal(el('weekly-total').textContent,'5');
assert.deepEqual(reveals,[[node_id,id],[node_id,id]]);
assert(el('weekly-trend').querySelectorAll('button').some(button=>button.textContent==='重试每日用量'));
late();await settle();
assert(!el('weekly-trend').querySelector('.weekly-daily-bars'),'late chart must stay discarded');
current.openVersion({source:'original'});await settle();
assert.equal(el('weekly-total').textContent,'1');
assert.equal(summary.textContent,'5 GPU 小时 · UTC','historical views leave the published total intact');
assert.deepEqual(messages,[]);
assert(el('weekly-directory').hidden);
weekly.configureCombined(true,'UTC');
assert(!el('combined-week-panel').hidden && !el('combined-week-panel').open);
plans=true;
const loading=weekly.load();await settle();
assert(!locked,'plans must not delay the weekly report');
await loading;
planReply([]);await settle();
assert(el('weekly-plans').hidden);
await weekly.load();
weekly.reset();
planReply(null);await settle();
assert(el('weekly-plans').hidden,'discard delayed plan results after clearing the view');
plans=false;
const automatic=weekly.load(false,null,true);
assert(!locked,'automatic weekly view keeps filters usable');
weekly.reset();
await automatic;
assert(el('weekly-detail').hidden && el('weekly-directory').hidden,'discard stale report after switching filters');
assert.equal(selections.at(-1),'2026-12-08');
fail=false;
for(const day of ['2026-12-08','2026-12-09']){
  await weekly.load(false,null,true,day);resolveDaily();await settle();
  const chart=el('weekly-trend').querySelector('.weekly-daily-bars');
  const buttons=chart.querySelectorAll('button');
  assert.equal(buttons[0]['aria-pressed'],'false','a linked day cannot fall back to the peak');
  if(day==='2026-12-08')assert.equal(buttons[1]['aria-pressed'],'true');
  else assert.match(chart.querySelector('.week-focus').textContent,/2026-12-09.*不可用/);
}
console.log('Weekly navigation: non-blocking daily reads, lazy links, publication refresh and stale chart isolation passed');
