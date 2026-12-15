import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element,settle} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const monthly=fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-monthly.js',import.meta.url),'utf8');
class Item extends Element {
  get options(){return this.children;}
  get selectedOptions(){return this.children.filter(row=>row.value===this.value);}
  replaceChildren(...rows){super.replaceChildren(...rows);if(this.tagName==='select' && !rows.some(row=>row.value===this.value))this.value=rows[0]?.value || '';}
  closest(){return this.label ||= new Element('label');}
  removeAttribute(){}
}
class Choice extends Item {constructor(label,value){super('option');this.textContent=label;this.value=value;}}
for(const layout of layouts){
  const elements=new Map([...layout.usage_html.matchAll(/<(\w+)[^>]*\bid="([^"]+)"[^>]*>/g)].map(([,tag,id])=>[id,new Item(tag)]));
  const $=id=>elements.get(id);elements.set('usage-module',new Item());
  $('mode').replaceChildren(new Choice('我的用量','mine'),new Choice('节点用量','node'));
  const stub=()=>({active:false,load:async()=>{},reset(){},setBusy(){},configure(){},configureCombined(){},refreshNodes(){}});
  const calls=[],window={arisCalendarRange:()=>['2026-11-16','2026-11-22'],createSavedUsage:stub,createWeeklyUsage:stub,createGroupUsage:stub,createActivityUsage:stub};
  let pending=null;
  const fetch=async(path,request)=>{
    const query=JSON.parse(request.body);calls.push({path,query});
    if(pending)await pending;
    assert.match(path,/\/usage\/monthly\/query$/);
    return {ok:true,json:async()=>({...query,timezone:'America/Vancouver',read_at:'2026-12-15T00:00:00Z',saved_days:1,recorded_microseconds:0,retained_gap_microseconds:null,session_microseconds:null,fingerprint:'a'.repeat(64),days:[{day:query.month,state:'saved',coverage:'complete',recorded_microseconds:0}]})};
  };
  const document={getElementById:$,createElement:tag=>new Item(tag),createElementNS:(_ns,tag)=>new Item(tag)};
  const context=vm.createContext({window,document,fetch,URLSearchParams,Intl,Date,Option:Choice,AbortSignal,structuredClone,console});
  vm.runInContext(monthly,context);vm.runInContext(layout.usage_controller,context);
  const nodes=[{node_id:'node-a',mine:true,node:true},{node_id:'node-b',mine:true,node:false},{node_id:'admin-node',mine:false,node:true},{node_id:'node:&/中',mine:true,node:false}];
  const identity={csrf_token:'fixture',actor:{role:'admin',timezone:'UTC'},usage_access:{actor:{display_name:'Fixture',timezone:'UTC'},nodes,activity_preview_nodes:[],daily_summaries_available:true,weekly_reports_available:true,saved_snapshots_available:true}};
  const surface=window.arisUsage;surface.configure(identity,()=>{},()=>{});
  const open=async hash=>surface.present(await surface.prepare(hash));
  await open('monthly');assert.equal(calls.length,1);
  assert.equal($('usage-month').value,'2026-11');
  $('mode').value='node';
  assert.equal(surface.destination('monthly?node=node-b&month=2026-12').ready,false);
  await open('monthly?node=node-b&month=2026-12');
  assert.equal(calls.length,2);assert.equal(calls[1].query.node_id,'node-b');assert.equal(calls[1].query.month,'2026-12-01');assert.equal(calls[1].query.mode,'mine');
  assert.equal($('node').value,'node-b');assert.equal($('usage-month').value,'2026-12');assert.equal($('mode').value,'mine');
  assert.equal(surface.destination('monthly?node=node-b&month=2026-12').ready,true);
  await open('weekly');await open('monthly?node=node-b&month=2026-12');assert.equal(calls.length,2,'The same saved view can be restored');
  await open('monthly?node=node-a&month=2026-11');assert.equal(calls.length,3,'A different month/node cannot reuse an old month');
  assert.match($('monthly-period').textContent,/node-a.*2026-11/);
  for(const query of ['node=node-a','month=2026-11','node=missing&month=2026-11','node=admin-node&month=2026-11','node=node-a&month=2026-00','node=node-a&month=2026-13','node=node-a&month=0001-01','node=node-a&month=9999-01','node=node-a&month=2026-11&month=2026-12','node=node-a&node=node-b&month=2026-11']){
    const count=calls.length;await open('monthly?'+query);
    assert.equal(calls.length,count,'Invalid personal links send no usage request');
    assert.equal($('monthly-days').children.length,0);assert.equal($('monthly-csv').disabled,true);assert.match($('message').textContent,/链接不可用/);
  }
  const recover=calls.length;
  await open('monthly?node=node-a&month=2026-11');
  assert.equal(calls.length,recover+1,'An invalid link cleared the result; the next valid matching link must read again');
  assert.equal($('monthly-days').children.length,1);assert.equal($('monthly-csv').disabled,false);assert.equal($('message').textContent,'');
  await open('monthly?node=node-b&month=2026-11&mode=node&owner=other-person');
  assert.equal(calls.at(-1).query.mode,'mine');assert(!('owner' in calls.at(-1).query),'Link parameters cannot request another owner or a node total');
  await open('monthly?node='+encodeURIComponent('node:&/中')+'&month=2024-02');
  assert.equal(calls.at(-1).query.node_id,'node:&/中');assert.equal(calls.at(-1).query.month,'2024-02-01');
  const count=calls.length;let release;pending=new Promise(resolve=>release=resolve);
  const older=surface.prepare('monthly?node=node-a&month=2026-10');await settle();
  let latest=true;const superseded=surface.prepare('monthly?node=node-a&month=2026-09',()=>latest);latest=false;
  release();await older;await superseded;pending=null;
  assert.equal(calls.length,count+1,'A superseded waiting route does not query');
  surface.present('monthly');
  let finish;pending=new Promise(resolve=>finish=resolve);
  const signingOut=surface.prepare('monthly?node=node-b&month=2026-10');await settle();surface.clear();finish();await signingOut;
  assert.equal($('monthly-days').children.length,0);assert.equal($('monthly-csv').disabled,true,'A late linked response after logout cannot restore usage');
}
console.log('Monthly links: exact node/month, personal-only view, cached route changes, invalid/unavailable scopes, encoded nodes, superseded navigation and logout passed');
