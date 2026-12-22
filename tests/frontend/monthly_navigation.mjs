import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element,settle} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const weeklyScript=fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-weekly.js',import.meta.url),'utf8');
const monthly=fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-monthly.js',import.meta.url),'utf8');
class Item extends Element {
  attributes={};
  setAttribute(key,value){this.attributes[key]=String(value);}
  cloneNode(){return new Item(this.tagName);}
  get options(){return this.children;}
  get selectedOptions(){return this.children.filter(row=>row.value===this.value);}
  replaceChildren(...rows){super.replaceChildren(...rows);if(this.tagName==='select' && !rows.some(row=>row.value===this.value))this.value=rows[0]?.value || '';}
  closest(){return this.label ||= new Element('label');}
  removeAttribute(){}
  reportValidity(){return true;}
}
class Choice extends Item {constructor(label,value){super('option');this.textContent=label;this.value=value;}}
for(const layout of layouts){
  const elements=new Map([...layout.usage_html.matchAll(/<(\w+)[^>]*\bid="([^"]+)"[^>]*>/g)].map(([,tag,id])=>[id,new Item(tag)]));
  const $=id=>elements.get(id);elements.set('usage-module',new Item());
  $('mode').replaceChildren(new Choice('我的用量','mine'),new Choice('节点用量','node'));
  const stub=()=>({active:false,load:async()=>{},reset(){},setBusy(){},configure(){},configureCombined(){},refreshNodes(){}});
  const calls=[],window={arisCalendarRange:(_,kind)=>kind==='seven'?['2026-11-15','2026-11-21']:['2026-11-16','2026-11-22'],createSavedUsage:stub,createWeeklyUsage:stub,createGroupUsage:stub,createActivityUsage:stub};
  const archiveReads=[];
  window.createActivityUsage=({selection})=>({...stub(),cancel:()=>false,load(){archiveReads.push(selection());}});
  const weeklyReads=[];
  let deferWeekly=false;
  window.createWeeklyUsage=({request,selection})=>({
    ...stub(),
    async load(more,review,automatic){
      if(!deferWeekly)return;
      assert(automatic && !review && !more);
      const params=selection();
      try{await request('weekly/query',params);}catch{}
    },
  });
  let pending=null,blocked=null;
  const fetch=async(path,request)=>{
    if(path.endsWith('/weekly/query')){
      return new Promise(resolve=>weeklyReads.push({query:JSON.parse(request.body),signal:request.signal,resolve}));
    }
    const query=JSON.parse(request.body);calls.push({path,query});
    if(path.endsWith('/usage/query')){
      const log=calls.at(-1);log.signal=request.signal;
      return new Promise(resolve=>{
        log.success=(amount=0,extra={})=>resolve({ok:true,json:async()=>({
          report:{node_id:query.node_id,timezone:'UTC',start_at:'2026-11-22T00:00:00Z',end_at:'2026-11-22T14:00:00Z',
            gpu_count:amount?1:0,days:[{date:'2026-11-22',recorded_microseconds:amount}],recorded_microseconds:amount,owners:[]},
          labels:{},gpu_indices:{fixture:2},presentation:'continuous',offset:0,has_more:false,interval_count:amount?1:0,
          intervals:amount?[{start_at:'2026-11-22T04:00Z',end_at:'2026-11-22T05:00Z',gpu_uuid:'fixture',recorded_microseconds:amount}]:[],...extra,
        })});
        log.fail=()=>resolve({ok:false,status:503,json:async()=>({error:{code:'UNAVAILABLE'}})});});
    }
    if(pending)await pending;
    if(blocked)return {ok:false,status:403,headers:{get:()=>blocked},json:async()=>({error:{code:'PERMISSION_DENIED'}})};
    if(path.endsWith('/monthly/day'))return {ok:true,json:async()=>({node_id:query.node_id,mode:query.mode,month:query.month,timezone:query.timezone,day:query.expected_day,gpus:[]})};
    assert.match(path,/\/usage\/monthly\/query$/);
    return {ok:true,json:async()=>({...query,timezone:'America/Vancouver',read_at:'2026-12-15T00:00:00Z',saved_days:2,recorded_microseconds:0,retained_gap_microseconds:null,session_microseconds:null,fingerprint:'a'.repeat(64),days:[1,2].map(day=>({day:query.month.slice(0,8)+String(day).padStart(2,'0'),state:'saved',coverage:'complete',recorded_microseconds:0,retained_gap_microseconds:null,session_microseconds:null}))})};
  };
  const document={getElementById:$,createElement:tag=>new Item(tag),createElementNS:(_ns,tag)=>new Item(tag)};
  const context=vm.createContext({window,document,fetch,URLSearchParams,Intl,Date,Option:Choice,AbortSignal,AbortController,structuredClone,console});
  const weeklyStub=window.createWeeklyUsage;
  vm.runInContext(weeklyScript,context);window.createWeeklyUsage=weeklyStub;
  vm.runInContext(monthly,context);vm.runInContext(layout.usage_controller,context);
  const nodes=[{node_id:'node-a',mine:true,node:true},{node_id:'node-b',mine:true,node:false},{node_id:'admin-node',mine:false,node:true},{node_id:'node:&/中',mine:true,node:false}];
  const identity={csrf_token:'fixture',actor:{role:'admin',timezone:'UTC'},usage_access:{actor:{display_name:'Fixture',timezone:'UTC'},nodes,activity_preview_nodes:[],daily_summaries_available:true,weekly_reports_available:true,saved_snapshots_available:true}};
  identity.usage_access.daily_weekly_reports_available=true;
  identity.report_correction_nodes=['node-a','node-b'];
  const surface=window.arisUsage;surface.configure(identity,()=>{},()=>{});
  const route='weekly?node=node-a&week=2026-11-23&report=12345678-1234-1234-1234-123456789012';
  for(const check of ['sources','ledger','shared']){
    assert.equal(surface.destination(route+'&check='+check).review?.check,check);
  }
  assert.equal(surface.destination(route+'&check=sources&check=ledger').review?.check,undefined);
  assert.equal(surface.destination(route+'&check=publish').review?.check,undefined);
  assert.equal(surface.destination(route.replace('node-a','node-b')+'&check=shared').review,null);
  const open=async hash=>surface.present(await surface.prepare(hash));
  const links=[];
  surface.configure(identity,()=>{},()=>{},value=>links.push(value));
  const mine='weekly?node=node-b&scope=mine&week=2026-12-07';
  await open(mine);await settle();
  assert.equal($('mode').value,'mine');assert.equal($('node').value,'node-b');
  assert.equal($('start').value,'2026-12-07');assert.equal($('end').value,'2026-12-13');
  assert.equal(links.length,0);
  await $('report-period-back').listeners.click[0]();
  assert.equal(links.at(-1),'weekly?node=node-b&scope=mine&week=2026-11-30');
  $('node').value='node-a';$('node').listeners.change[0]();await settle();
  assert.equal(links.at(-1),'weekly?node=node-a&scope=mine&week=2026-11-30');
  await open('weekly?node=node-a&scope=node&week=2026-11-16');await settle();
  assert.equal($('mode').value,'node');assert.equal($('range').value,'previous_week');
  assert.equal(surface.destination(mine+'&day=2026-12-13').weekLink.day,'2026-12-13');
  for(const bad of [mine+'&day=2026-12-14',mine+'&day=2026-12-06',mine+'&day=2026-12-08&day=2026-12-09',
    mine.replace('12-07','11-30')+'&day=2026-11-31',mine+'&node=node-a',mine+'&scope=node',mine.replace('mine','node'),mine.replace('12-07','12-08'),route+'&scope=mine',mine.replace('node-b','admin-node')]){
    const target=surface.destination(bad);assert(target.weekLink.error && !target.review);
  }
  surface.clear();surface.configure(identity,()=>{},()=>{},value=>links.push(value));
  assert.equal($('mode').value,'mine','new login defaults to personal usage even after a node view');
  await open(route+'&check=shared');
  assert.equal($('mode').value,'node');assert.equal($('start').value,'2026-11-23');
  surface.close();
  assert.equal(surface.destination('weekly').ready,false);
  await open('weekly');await settle();
  assert.equal($('mode').value,'mine');assert.equal($('range').value,'previous_week');
  $('node').value='node-b';
  await open(route);
  await open(route+'&check=ledger');
  await open('weekly');await settle();
  assert.equal($('node').value,'node-b','consecutive reviews must preserve the original view');
  assert.equal($('mode').value,'mine');
  surface.clear();surface.configure(identity,()=>{},()=>{});
  await open(route+'&check=sources');
  await open('monthly');assert.equal(calls.length,1);
  assert.equal(calls[0].query.mode,'mine','new tabs must not inherit review scope');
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
  for(const query of ['node=node-a','month=2026-11','node=missing&month=2026-11','node=admin-node&month=2026-11','node=node-a&month=2026-00','node=node-a&month=2026-13','node=node-a&month=0001-01','node=node-a&month=9999-01','node=node-a&month=2026-11&month=2026-12','node=node-a&node=node-b&month=2026-11','day=2026-11-01','node=node-a&month=2026-11&day=','node=node-a&month=2026-11&day=2026-12-01','node=node-a&month=2026-11&day=2026-11-31','node=node-a&month=2026-02&day=2026-02-29','node=node-a&month=2026-11&day=2026-11-01&day=2026-11-02']){
    const count=calls.length;await open('monthly?'+query);
    assert.equal(calls.length,count,'Invalid personal links send no usage request');
    assert.equal($('monthly-days').children.length,0);assert.equal($('monthly-csv').disabled,true);assert.match($('message').textContent,/链接不可用/);
  }
  const recover=calls.length;
  await open('monthly?node=node-a&month=2026-11');
  assert.equal(calls.length,recover+1,'An invalid link cleared the result; the next valid matching link must read again');
  assert.equal($('monthly-days').children.length,2);assert.equal($('monthly-csv').disabled,false);assert.equal($('message').textContent,'');
  await open('monthly?node=node-b&month=2026-11&mode=node&owner=other-person');
  assert.equal(calls.at(-1).query.mode,'mine');assert(!('owner' in calls.at(-1).query),'Link parameters cannot request another owner or a node total');
  await open('monthly?node='+encodeURIComponent('node:&/中')+'&month=2024-02');
  assert.equal(calls.at(-1).query.node_id,'node:&/中');assert.equal(calls.at(-1).query.month,'2024-02-01');
  await open('monthly?node=node-a&month=2026-11&day=2026-11-01');
  assert.match(calls.at(-1).path,/\/monthly\/day$/);assert.equal(calls.at(-1).query.expected_day.day,'2026-11-01');
  assert.equal($('monthly-day-detail').hidden,false);assert.equal(surface.destination('monthly?node=node-a&month=2026-11&day=2026-11-01').ready,true);
  let same=calls.length;await open('weekly');await open('monthly?node=node-a&month=2026-11&day=2026-11-01');assert.equal(calls.length,same,'The exact same selected day can be restored');
  await open('monthly?node=node-a&month=2026-11&day=2026-11-02');assert.equal(calls.length,same+1);assert.match(calls.at(-1).path,/\/monthly\/day$/);
  assert.equal(calls.at(-1).query.expected_day.day,'2026-11-02');
  same=calls.length;await open('monthly?node=node-a&month=2026-11&day=2026-11-03');assert.equal(calls.length,same);assert.equal($('monthly-day-detail').hidden,true);assert.match($('message').textContent,/没有可查看/);
  const count=calls.length;let release;pending=new Promise(resolve=>release=resolve);
  const older=surface.prepare('monthly?node=node-a&month=2026-10');await settle();
  let latest=true;const superseded=surface.prepare('monthly?node=node-a&month=2026-09',()=>latest);latest=false;
  release();await older;await superseded;pending=null;
  assert.equal(calls.length,count+1,'A superseded waiting route does not query');
  surface.present('monthly');
  let complete;pending=new Promise(resolve=>complete=resolve);let live=true;
  const beforeCancelledDay=calls.length, cancelledDay=surface.prepare('monthly?node=node-b&month=2026-08&day=2026-08-01',()=>live);await settle();live=false;complete();await cancelledDay;pending=null;
  assert.equal(calls.length,beforeCancelledDay+1,'A superseded source link does not issue a day read');assert.equal($('monthly-day-detail').hidden,true);
  const beforeRecover=calls.length;await open('monthly');assert.equal(calls.length,beforeRecover+1,'An empty cached month after cancellation must reload');
  let finish;pending=new Promise(resolve=>finish=resolve);
  const signingOut=surface.prepare('monthly?node=node-b&month=2026-10');await settle();surface.clear();finish();await signingOut;
  assert.equal($('monthly-days').children.length,0);assert.equal($('monthly-csv').disabled,true,'A late linked response after logout cannot restore usage');
  surface.configure(identity,()=>{},()=>{},value=>links.push(value));
  const firstView=await surface.prepare('records');
  surface.present(firstView);await settle();
  const original=calls.at(-1);
  assert.match(original.path,/usage\/query$/);assert(!$('node').disabled);
  assert($('query').disabled && $('results').hidden);
  $('node').value='node-b';$('node').listeners.change[0]();await settle();
  const nextRead=calls.at(-1);assert.equal(nextRead.query.node_id,'node-b');
  assert(original.signal.aborted && !nextRead.signal.aborted);
  original.fail();await settle();assert($('query').disabled);
  assert.match($('message').textContent,/正在读取/);
  surface.close();assert(nextRead.signal.aborted);
  nextRead.fail();await settle();assert($('message').hidden);
  surface.present(await surface.prepare('records'));await settle();
  assert.notEqual(calls.at(-1),nextRead);calls.at(-1).fail();await settle();
  assert(!$('query').disabled && !$('message').hidden);
  surface.present(await surface.prepare('records?node=node-b&period=today'));await settle();
  const today=calls.at(-1);
  assert.equal(today.query.mode,'mine');assert.equal(today.query.node_id,'node-b');
  assert.equal(today.query.window.start_date,today.query.window.end_date);
  today.success();await settle();
  assert(!$('results').hidden && !$('empty').hidden && !$('export').disabled);
  assert($('daily-charts').hidden && $('record-pages').hidden && $('record-table').hidden);
  assert.equal($('total').textContent,'0');
  assert(!$('report-period-actions').hidden && $('report-period-forward').disabled);
  assert.match($('report-period-back').textContent,/前一天/);
  $('report-period-back').listeners.click[0]();await settle();
  const yesterday=calls.at(-1);
  assert.equal($('range').value,'yesterday');
  assert.equal(links.at(-1),'records?node=node-b&period=day&day=2026-11-21&zone=UTC');
  assert.equal(yesterday.query.window.start_date,'2026-11-21');
  assert.equal(yesterday.query.window.end_date,'2026-11-21');
  assert(!$('report-period-forward').disabled);
  $('report-period-back').listeners.click[0]();await settle();
  const earlier=calls.at(-1);assert(yesterday.signal.aborted);
  assert.equal(earlier.query.window.start_date,'2026-11-20');assert.equal($('range').value,'custom');
  earlier.success();yesterday.success(3600000000);await settle();assert.equal($('total').textContent,'0');
  $('range').value='yesterday';$('range').listeners.change[0]();await settle();
  assert.equal(calls.at(-1).query.window.start_date,'2026-11-21');
  calls.at(-1).success();await settle();
  $('report-period-forward').listeners.click[0]();await settle();
  assert.equal(calls.at(-1).query.node_id,'node-b');assert.equal($('range').value,'today');
  assert.equal(links.at(-1),'records?node=node-b&period=today');
  calls.at(-1).success(3600000000);await settle();assert($('report-period-forward').disabled);
  assert.equal($('trend-title').textContent,'使用时段');
  assert.equal($('trend').querySelector('strong').textContent,'GPU 2');
  assert.equal($('trend').querySelector('title').textContent,'GPU 2 · 04:00 – 05:00');
  surface.present(await surface.prepare('records?node=node-a&period=week'));await settle();
  const week=calls.at(-1);assert.equal(week.query.node_id,'node-a');assert($('report-period-actions').hidden);
  assert.notEqual(week.query.window.start_date,week.query.window.end_date);
  week.success(3600000000,{report:{node_id:'node-a',timezone:'UTC',start_at:'2026-11-16T00:00Z',end_at:'2026-11-22T14:00Z',
    gpu_count:1,days:[{date:'2026-11-16',recorded_microseconds:0},{date:'2026-11-22',recorded_microseconds:3600000000}],recorded_microseconds:3600000000,owners:[]}});await settle();
  const columns=()=>$('trend').querySelectorAll('.week-column');
  assert.equal($('trend-title').textContent,'每日用量 · GPU 小时');
  assert.equal(columns().length,7);
  assert.equal(columns()[0].querySelector('strong').textContent,'0');
  assert(columns()[1].querySelector('.week-track').classList.contains('week-no-data'));
  assert.equal(columns()[6].querySelector('strong').textContent,'1');
  const dateRange=window.arisCalendarRange;
  const monday='2026-12-28',tuesday='2026-12-29';
  const firstDays=(amounts)=>({report:{node_id:'node-a',timezone:'UTC',start_at:monday+'T00:00Z',
    end_at:(amounts.length===1?monday:tuesday)+'T14:00Z',gpu_count:amounts.some(Boolean)?1:0,
    days:amounts.map((hours,i)=>({date:i?tuesday:monday,recorded_microseconds:hours*3600000000})),
    recorded_microseconds:amounts.reduce((sum,h)=>sum+h,0)*3600000000,owners:[]}});
  for(const amounts of [[0],[1],[11.2,2]]){
    const end=amounts.length===1?monday:tuesday;
    window.arisCalendarRange=(zone,kind)=>kind==='week'?[monday,end]:dateRange(zone,kind);
    $('range').value='week';$('range').listeners.change[0]();await settle();
    const read=calls.at(-1);
    assert.equal(read.query.window.end_date,end,'no future data requested');
    assert.equal(links.at(-1),'records?node=node-a&period=week');
    read.success(amounts[0]*3600000000,firstDays(amounts));await settle();
    assert(!$('daily-charts').hidden);
    assert.deepEqual(columns().map(c=>c.children[2].textContent),['周一','周二','周三','周四','周五','周六','周日']);
    assert.equal(columns()[6].querySelector('small').textContent,'01/03');
    assert.equal(columns()[0].querySelector('strong').textContent,String(amounts[0]));
    assert.equal($('trend').querySelectorAll('button').length,amounts.length);
    for(const day of columns().slice(amounts.length)){
      assert.equal(day.querySelector('strong').textContent,'—');
      assert(!day.querySelector('rect') && !day.listeners.click);
      assert(!day.querySelector('.week-track').classList.contains('week-no-data'));
    }
  }
  const drill=columns()[1].listeners.click[0]();await settle();
  assert.equal(calls.at(-1).query.window.start_date,tuesday);
  calls.at(-1).success();await drill;
  const back=$('trend-back').listeners.click[0]();await settle();
  assert.equal(calls.at(-1).query.window.kind,'utc');
  assert(!('chartWeek' in calls.at(-1).query));
  calls.at(-1).success(1,firstDays([11.2,2]));await back;
  assert.equal($('range').value,'week');assert.equal(columns().length,7);
  window.arisCalendarRange=dateRange;
  $('range').value='custom';$('start').value='2026-11-16';$('end').value='2026-11-22';
  $('query').listeners.click[0]();await settle();
  calls.at(-1).success(3600000000,{report:{node_id:'node-a',timezone:'UTC',start_at:'2026-11-16T00:00Z',end_at:'2026-11-22T14:00Z',
    gpu_count:1,days:[{date:'2026-11-16',recorded_microseconds:0},{date:'2026-11-22',recorded_microseconds:3600000000}],recorded_microseconds:3600000000,owners:[]}});await settle();
  assert.equal($('trend-title').textContent,'每日用量');
  const [hits,plot]=$('trend').querySelector('svg').children;
  assert.equal(plot.attributes['pointer-events'],'none','bars and dates pass clicks to the background');
  assert.deepEqual(plot.querySelectorAll('rect').map(bar=>bar.attributes.height),['0','134']);
  assert.deepEqual(plot.querySelectorAll('text').slice(-2).map(label=>label.textContent),['11-16','11-22']);
  assert.equal(hits.children.length,2);
  for(const [i,hit] of hits.children.entries()){
    assert.equal(hit.attributes.class,'trend-day-hit');
    assert.equal(hit.attributes.tabindex,'0');
    assert.equal(hit.attributes.role,'button');
    assert(hit.querySelector('title').textContent.startsWith(i?'2026-11-22':'2026-11-16'));
  }
  assert(!$('results').hidden && $('empty').hidden && !$('daily-charts').hidden && !$('record-table').hidden);
  assert($('record-pages').hidden && $('records').children.length===1);
  const sameDay='records?node=node-b&period=day&day=2026-11-20&zone=UTC';
  surface.present(await surface.prepare(sameDay));await settle();
  const onDay=calls.at(-1);
  assert.equal(onDay.query.mode,'mine');assert.equal(onDay.query.node_id,'node-b');
  assert.equal(onDay.query.window.start_date,'2026-11-20');assert.equal(onDay.query.window.end_date,'2026-11-20');
  onDay.success(3600000000,{has_more:true,interval_count:80});await settle();
  assert($('daily-charts').hidden && !$('record-table').hidden && !$('record-pages').hidden,'partial detail pages never draw a full timeline');
  for(const link of [sameDay+'&day=2026-11-21',sameDay+'&zone=UTC',sameDay.replace('UTC','America%2FVancouver'),
    ...['2026-02-30','2026-11-22','2026-11-15'].map(day=>sameDay.replace('2026-11-20',day)),
    'records?node=admin-node&period=week','records?node=node-a&node=node-b&period=week','records?node=node-b&period=invalid']){
    surface.present(await surface.prepare(link));await settle();
    assert.equal(calls.at(-1),onDay,'bad personal links never request node totals');
    assert($('results').hidden && !$('query').disabled);
    assert.match($('message').textContent,/链接不可用/);
  }
  surface.clear();surface.configure(identity,()=>{},()=>{});
  await open('monthly');
  assert(!$('report-period-actions').hidden);
  assert($('report-period-forward').disabled);
  await $('report-period-back').listeners.click[0]();
  assert.equal(calls.at(-1).query.month,'2026-10-01');assert(!$('report-period-forward').disabled);
  $('usage-month').value='2026-01';$('usage-month').listeners.change[0]();await settle();
  assert.equal(calls.at(-1).query.month,'2026-01-01');
  $('node').value='node-b';$('node').listeners.change[0]();await settle();
  assert.equal(calls.at(-1).query.node_id,'node-b');
  await $('report-period-back').listeners.click[0]();
  assert.equal(calls.at(-1).query.month,'2025-12-01');
  await open('weekly');
  await $('report-period-back').listeners.click[0]();
  assert.equal($('start').value,'2026-11-09');assert.equal($('end').value,'2026-11-15');
  $('end').value='2026-11-14';$('end').listeners.change[0]();
  assert($('report-period-actions').hidden);
  assert.match($('message').textContent,/点击查询/);
  surface.clear();surface.configure(identity,()=>{},()=>{});
  deferWeekly=true;
  const reportView=await surface.prepare('weekly');
  assert.equal(weeklyReads.length,0,'filters become visible before the first read');
  surface.present(reportView);
  assert.equal(weeklyReads.length,1);assert($('weekly-results').inert);
  assert($('query').disabled && !$('node').disabled && !$('usage-format').disabled);
  $('node').value='node-b';$('node').listeners.change[0]();
  assert(weeklyReads[0].signal.aborted);
  assert.equal(weeklyReads[1].query.node_id,'node-b');
  weeklyReads[0].resolve({ok:true});await settle();assert($('query').disabled);
  surface.close();assert(weeklyReads[1].signal.aborted);
  await open('weekly');assert.equal(weeklyReads.length,3);
  weeklyReads[1].resolve({ok:true});weeklyReads[2].resolve({ok:true});await settle();
  assert(!$('query').disabled && !$('weekly-results').inert);
  surface.clear();
  identity.usage_access.activity_preview_nodes=['node-a','admin-node'];
  surface.configure(identity,()=>{},()=>{});
  const history=await surface.prepare('activity');
  assert.equal(archiveReads.length,0);
  surface.present(history);
  assert.deepEqual(archiveReads,['node-a']);
  $('node').value='admin-node';$('node').listeners.change[0]();
  assert.deepEqual(archiveReads,['node-a','admin-node']);
  surface.clear();
  surface.configure(identity,()=>{},()=>{});
  blocked='text/html; charset=UTF-8';
  const fallback=()=>$('message').querySelectorAll('a').map(a=>a.href);
  const url='monthly?node=node-b&month=2026-11';
  await open(url);
  assert.deepEqual(fallback(),['2026-10-26','2026-11-02','2026-11-09','2026-11-16'].map(monday=>'/internal/usage/ui#weekly?node=node-b&scope=mine&week='+monday));
  await open(url+'&day=2026-11-01');
  assert.deepEqual(fallback(),['/internal/usage/ui#weekly?node=node-b&scope=mine&week=2026-10-26&day=2026-11-01']);
  await open(url+'&day=2026-11-24');
  assert.deepEqual(fallback(),[]);
  await open('monthly?node=node%3A%26%2F%E4%B8%AD&month=2026-10');
  assert.equal(fallback().length,5);
  assert.match(fallback()[0],/node=node%3A%26%2F%E4%B8%AD&scope=mine/);
  $('node').value='admin-node';$('node').listeners.change[0]();await settle();
  assert.equal(fallback().length,5);
  assert(fallback().every(link=>link.includes('node=admin-node&scope=node&')));
  blocked='application/json';await open(url);
  assert.deepEqual(fallback(),[]);
  assert.match($('message').textContent,/权限/);
  surface.clear();identity.usage_access.daily_weekly_reports_available=false;
  surface.configure(identity,()=>{},()=>{});blocked='text/html';await open(url);
  assert.deepEqual(fallback(),[]);
  surface.clear();
}
console.log('Saved day links: exact personal node/month/day, calendar validation, cached day changes, missing days, superseded routing, cleared views and logout passed');
