import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element,settle} from './helpers/member_page.mjs';

const script=fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-weekly.js',import.meta.url),'utf8');
const values=new Map(), calls=[], messages=[], reveals=[];
const el=id=>{if(!values.has(id))values.set(id,new Element());return values.get(id);};
class Item extends Element {
  remove(){this.removed=true;}
}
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
    if(fail)throw Error('unavailable');
    return new Promise(resolve=>{resolveDaily=()=>resolve({json:async()=>data});});
  }
  const original=q.version?.source==='original';
  return {json:async()=>({labels:{},view:{...data,original:{id},week,coverage:'complete',
    verified_usage_microseconds:(original?1:amount)*3600000000,total_usage_microseconds:null,
    verified_session_microseconds:null,start_at:week,end_at:'2026-12-14',saved_at:'2026-12-14',durations:[],
    version:{source:original?'original':'published'}}})};
};
const weekly=window.createWeeklyUsage({el,request,lock:value=>locked=value,isBusy:()=>locked,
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
const late=resolveDaily;
amount=5;fail=true;
await current.reload();await settle();
assert.equal(summary.textContent,'5 GPU 小时 · UTC');
assert.equal(el('weekly-total').textContent,'5');
assert.deepEqual(reveals,[[node_id,id]]);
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
console.log('Weekly navigation: non-blocking daily reads, lazy links, publication refresh and stale chart isolation passed');
