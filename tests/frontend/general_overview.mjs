import assert from 'node:assert/strict';
import fs from 'node:fs';
import {page,settle} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const contents=node=>[node.textContent || '',...node.children.map(child=>typeof child==='string'?child:contents(child))].join(' ');
function hardware(node,count=2){return {node_id:node,status:'ONLINE',telemetry_status:'CURRENT',observed_at:'2026-12-04T12:00:00Z',heartbeat_at:'2026-12-04T12:00:00Z',system_observed_at:'2026-12-04T12:00:00Z',system_freshness:'CURRENT',cpu_percent:10,memory_total_bytes:32*2**30,memory_available_bytes:16*2**30,gpus:Array.from({length:count},(_,index)=>({index,name:'Fixture GPU',state:'busy',memory_used_mib:1024,memory_total_mib:49152,utilization_percent:90,temperature_c:70}))};}
const failure=status=>({status,body:{error:{code:'DEPENDENCY_UNAVAILABLE',message:'Unavailable'}}});
let checks=0;
for(const layout of layouts){
  {
    const {hooks}=await page(layout,{overviewOnly:true});
    const saved=hardware('node-a'),inventory=new Map();
    const frame={...saved,disks_freshness:'CURRENT',disks_observed_at:'2026-12-04T11:30:00Z',
      disks_truncated:true,disks:[{mount_points:['/mnt/data'],total_bytes:2**40,used_bytes:2**39}]};
    const project=next=>hooks.previewHardware(saved,next,inventory);
    const current=project(frame),readout=contents(hooks.systemResources(current,true));
    assert.match(readout,/data.*50%.*仅显示部分磁盘.*磁盘采样 11:30:00/);
    assert.doesNotMatch(readout,/暂无磁盘采样/);
    const stale=project({...frame,disks_freshness:'STALE'});
    assert.equal(stale.gpus[0].state,'busy');
    assert.equal(stale.disks[0].used_bytes,null);
    assert.match(contents(hooks.systemResources(stale,true)),/暂不可用.*磁盘采样已过期/);
    const offline=project({...frame,status:'OFFLINE'});
    assert.equal(offline.disks[0].total_bytes,null);assert.equal(offline.cpu_percent,null);
    assert.equal(offline.gpus[0].state,'unknown');
    assert.equal(project(null).disks.length,0);
    const history=new Map();
    const record=(second,value,name='Fixture GPU')=>hooks.trackUtilization(history,{...current,
      observed_at:new Date(Date.parse(current.observed_at)+second*1000).toISOString(),
      gpus:[{...current.gpus[0],name,utilization_percent:value}]});
    const points=()=>history.get('node-a').get(0)?.points;
    for(let second=0;second<80;second++)record(second,second);
    assert.equal(points().length,61);assert.equal(points()[0].value,19);
    record(79,0);assert.equal(points().length,61);assert.equal(points().at(-1).value,0);
    const display=hooks.systemResources(current,true);
    hooks.refreshGpuReadout(display,current,current.gpus[0],history);
    assert.match(contents(display),/最近 60 秒利用率.*峰值 78%/);
    record(86,5);assert.equal(points().length,1);
    record(87,10,'replacement');assert.equal(points().length,1);
    record(88,null);assert.equal(points(),undefined);
    record(89,25);record(88,0);assert.equal(points().length,1);
    hooks.trackUtilization(history,offline);assert.equal(history.size,0);
    hooks.refreshGpuReadout(display,offline,offline.gpus[0],history);
    assert(!display.querySelector('.gpu-live-plot'));
  }
  for(const mode of ['healthy','partial','denied','stale','wrong-node','recovered']){
    let p,broken=true;
    const events=[];
    p=await page(layout,{overviewOnly:true,overview:async(query,request)=>{
      events.push(query);
      assert.equal(request.headers.Accept,'application/vnd.aris.hardware+json');
      assert.deepEqual(Object.keys(query),['node_id']);
      if(query.node_id==='node-a'){
        if(mode==='stale')p.hooks.state.epoch++;
        if(broken && ['partial','recovered'].includes(mode))return failure(503);
        if(mode==='denied')return failure(403);
        if(mode==='wrong-node')return {body:hardware('another-node')};
      }
      return {body:hardware(query.node_id,query.node_id==='node-a'?2:3)};
    }});
    Object.assign(p.hooks.state.session,{nodes:['node-a','node-b'],live_preview_available:true});
    p.$('general-node').value='';
    await p.hooks.refreshOverview();
    assert.equal(events.length,2,'each node uses one hardware-only read');
    const nodes=()=>p.$('general-data').querySelectorAll('.node-panel').map(element=>element.dataset.nodeId);
    if(mode==='stale'){
      assert.deepEqual(nodes(),[],'late data cannot enter another session');
    }else if(mode==='healthy'){
      assert.deepEqual(nodes(),['node-a','node-b']);
      assert.equal(p.$('general-data').querySelectorAll('.gpu-row').length,5);
      assert(!contents(p.$('overview-stats')).includes('已记录用量'));
      assert.equal(p.$('general-message').textContent,'');
    }else{
      assert.deepEqual(nodes(),['node-b']);
      assert.match(p.$('general-message').textContent,/node-a.*暂不可用/);
      if(mode==='recovered'){
        broken=false;await p.hooks.refreshOverview();
        assert.deepEqual(nodes(),['node-a','node-b']);
        assert.equal(p.$('general-message').textContent,'');
      }
    }
    checks++;
  }
  {
    const ui=await page(layout,{overviewOnly:true,overview:async query=>{
      if(query.intent==='reservation_choices')return {body:{facts:{labels:['node-a','node-b'].map(node_id=>({node_id,index:1,gpu_uuid:node_id+'-1',model:'Fixture'}))}}};
      const frame=hardware(query.node_id);
      frame.gpus[0].temperature_c=null;
      frame.gpus[1].temperature_c=71.5;
      if(query.node_id==='node-b')frame.telemetry_status='STALE';
      return {body:frame};
    }});
    const account=ui.hooks.state.session;
    Object.assign(account,{nodes:['node-a','node-b'],reservation_booking:{create_nodes:['node-b'],min_notice_seconds:60,max_advance_seconds:86400,max_duration_seconds:3600}});
    ui.$('general-node').value='';
    await ui.hooks.refreshOverview();
    const rows=ui.$('general-data').querySelectorAll('.gpu-row');
    assert.match(contents(ui.$('general-data').querySelector('.gpu-columns')),/利用率.*温度.*显存/);
    assert.deepEqual(rows.map(row=>row.querySelector('.gpu-temperature').textContent),['—','71.5 °C','—','—']);
    rows[1].listeners.click[0]();
    assert.match(contents(ui.$('gpu-detail')),/71.5 °C/);
    assert(!contents(ui.$('gpu-detail')).includes('预约这张 GPU'));
    ui.$('gpu-dialog').close();
    rows[3].listeners.click[0]();
    const book=ui.$('gpu-detail').querySelector('.gpu-detail-actions').children[0];
    assert.equal(book.textContent,'预约这张 GPU');
    book.listeners.click[0]();await settle();
    assert(!ui.$('gpu-dialog').open && ui.$('booking-dialog').open);
    assert.equal(ui.$('booking-target').value,'node-b-1');
    assert.equal(ui.control.submitted,0);
    ui.$('booking-dialog').close();
    book.listeners.click[0]();
    assert(!ui.$('booking-dialog').open);
  }
  {
    const events={};
    let now=1000,reads=0,fail=false;
    const ui=await page(layout,{overviewOnly:true,
      Date:class extends Date{static now(){return now;}},
      onDocument:(event,listener)=>(events[event] ||= []).push(listener),
      overview:async query=>{
        reads++;
        if(fail)return failure(503);
        const frame=hardware(query.node_id);
        frame.gpus[0].temperature_c=60+reads;
        return {body:frame};
      }});
    const change=hidden=>{ui.document.hidden=hidden;events.visibilitychange.forEach(fn=>fn());};
    ui.location.hash='#general';ui.$('general-node').value='node-a';
    change(false);await settle();
    ui.$('general-data').querySelector('.gpu-row').listeners.click[0]();
    assert.match(contents(ui.$('gpu-detail')),/61 °C/);
    now+=29999;change(true);change(false);await settle();
    assert.equal(reads,1,'quick tab switches reuse the same view');
    change(true);now++;await settle();assert.equal(reads,1);
    change(false);change(false);
    assert.match(contents(ui.$('gpu-detail')),/正在更新/);
    await settle();assert.equal(reads,2);
    assert.match(contents(ui.$('gpu-detail')),/62 °C/);
    now+=60000;fail=true;ui.control.holdSession=true;
    change(true);change(false);await settle();
    assert.equal(reads,2,'check the session before reading hardware on a long absence');
    ui.control.releaseSession();await settle();
    assert.equal(reads,3);assert.match(contents(ui.$('gpu-detail')),/暂时无法读取/);
    assert.doesNotMatch(contents(ui.$('gpu-detail')),/62 °C/);
    ui.$('gpu-dialog').close();ui.location.hash='#profile';change(false);await settle();
    now+=30000;change(true);change(false);await settle();assert.equal(reads,3);
  }
  {
    const events={},streams=[];
    let now=1000,reads=0;
    const ui=await page(layout,{overviewOnly:true,
      Date:class extends Date{static now(){return now;}},
      onDocument:(event,listener)=>(events[event] ||= []).push(listener),
      overview:async query=>{reads++;return {body:hardware(query.node_id)};},
      preview:(query,{signal})=>{
        const stream={signal,query};
        streams.push(stream);
        return {ok:true,status:200,headers:{get:()=>'application/x-ndjson'},
          body:{getReader:()=>({read:()=>new Promise(resolve=>stream.send=resolve),releaseLock(){}})}};
      }});
    const change=hidden=>{ui.document.hidden=hidden;events.visibilitychange.forEach(fn=>fn());};
    const send=async(stream,temperature)=>{
      const frame=hardware('node-a');
      frame.gpus[0].temperature_c=temperature;
      const data=temperature===null?{error:'PERMISSION_DENIED'}:{nodes:[frame]};
      stream.send({value:new TextEncoder().encode(JSON.stringify(data)+'\n')});await settle();
    };
    ui.location.hash='#general';ui.$('general-node').value='node-a';
    change(false);await settle();
    const toggle=ui.$('overview-live-toggle');
    toggle.listeners.click[0]();await settle();
    await send(streams[0],61);
    ui.$('general-data').querySelector('details').open=true;
    ui.$('general-data').querySelector('.gpu-row').listeners.click[0]();
    const detail=()=>contents(ui.$('gpu-detail'));
    change(true);now+=60000;await send(streams[0],62);
    assert.match(detail(),/61 °C/,'no background redraw');
    change(false);await settle();
    assert.equal(streams.length,1);assert.equal(streams[0].signal.aborted,false);
    assert.match(detail(),/62 °C/);
    assert(ui.$('general-data').querySelector('details').open);
    change(true);now+=120000;
    const timer=[...ui.timers.values()].find(t=>t.delay===120000);
    timer.fn();await settle();
    assert(streams[0].signal.aborted);assert.equal(streams.length,1);
    assert.doesNotMatch(detail(),/62 °C/);
    ui.control.holdSession=true;change(false);await settle();
    assert.equal(streams.length,1,'wait for the session check');
    ui.control.releaseSession();ui.control.holdSession=false;await settle();
    change(false);await settle();
    assert.equal(streams.length,2);assert.deepEqual(streams[1].query,{node_ids:['node-a']});
    await send(streams[1],63);
    await send(streams[0],99);
    assert.match(detail(),/63 °C/,'late data from the aborted stream is ignored');
    change(true);now+=40000;change(false);await settle();
    assert(streams[1].signal.aborted,'a frozen tab can miss its watchdog');
    assert.doesNotMatch(detail(),/63 °C/);
    await send(streams[2],64);
    assert.match(detail(),/64 °C/);
    change(true);streams[2].send({done:true});await settle();
    assert(![...ui.timers.values()].some(t=>t.delay===3000),'no background reconnect');
    change(false);await settle();assert.equal(streams.length,4);
    assert.equal(reads,1,'live returns never reload the archive');
    change(true);await send(streams[3],null);
    assert(toggle.disabled);change(false);await settle();
    assert.equal(streams.length,4,'permission denial ends the subscription');
  }
  let release;
  {
    let releaseNode;
    const delayed=await page(layout,{overviewOnly:true,overview:async query=>{
      if(query.node_id==='node-a')await new Promise(resolve=>{releaseNode=resolve;});
      return {body:hardware(query.node_id)};
    }});
    Object.assign(delayed.hooks.state.session,{nodes:['node-a','node-b'],live_preview_available:true});
    delayed.$('general-node').value='';
    const done=delayed.hooks.refreshOverview();await settle();
    const cards=()=>delayed.$('general-data').querySelectorAll('.node-panel').map(item=>item.dataset.nodeId);
    assert.deepEqual(cards(),['node-b'],'a fast node is usable before the other node responds');
    assert(delayed.$('overview-live-toggle').disabled);
    assert.match(contents(delayed.$('general-data')),/node-a · 正在读取/);
    releaseNode();await done;
    assert.deepEqual(cards(),['node-a','node-b']);
    assert(!delayed.$('overview-live-toggle').disabled);
  }
  const retentionReads=[];
  const p=await page(layout,{overviewOnly:true,overview:async(query,request)=>{
    assert.equal(request.headers.Accept,'application/vnd.aris.retention+json');
    assert.deepEqual(Object.keys(query),['node_id']);
    retentionReads.push(query.node_id);
    if(query.node_id==='node-a')await new Promise(resolve=>{release=resolve;});
    return {body:{node_id:query.node_id,state:'available',automatic_configured:true,
      read_at:'2026-12-04T12:00:00Z',storage:{retained_payloads:'200',retired_payloads:'10',
        earliest_observed_at:'2026-11-23T00:00:00Z',latest_observed_at:'2026-12-04T12:00:00Z'},
      jobs:[{report_id:'fixture-report',week:'2026-11-23',state:'waiting',stage:'payloads',reason:'WAITING_EARLIER_WEEK'}]}};
  }});
  Object.assign(p.hooks.state.session,{retention_status_available:true,report_correction_nodes:['node-b'],
    usage_access:{daily_weekly_reports_available:true,nodes:[{node_id:'node-b',node:true}]}});
  p.$('retention-node').value='node-a';p.$('retention-detail').hidden=true;
  p.$('retention-toggle').listeners.click[0]();
  assert.deepEqual(retentionReads,['node-a']);
  p.$('retention-node').value='node-b';
  await p.$('retention-node').listeners.change[0]();
  release();await settle();
  assert.deepEqual(retentionReads,['node-a','node-b']);
  const jobs=contents(p.$('retention-jobs'));
  assert(jobs.includes('node-b') && jobs.includes('200') && !jobs.includes('node-a'));
  assert(jobs.includes('最早采样') && jobs.includes('最近采样'));
  const link=p.$('retention-jobs').querySelector('a');
  assert.match(link.href,/weekly\?node=node-b&week=2026-11-23&report=fixture-report/);
  const reviewJobs=['WAITING_SUCCESSOR_CHECKPOINT','WAITING_DAY_LEDGER_REVIEW','WAITING_SHARED_SOURCE_SEAL','WAITING_SHARED_WEEK_REVIEW'].map((reason,index)=>({
    week:['2026-12-07','2026-11-30','2026-11-23','2026-11-16'][index],
    report_id:'fixture-'+index,reason,state:'waiting',stage:'verify',
  }));
  const actionPage=await page(layout,{overviewOnly:true,overview:async()=>({body:{
    node_id:'node-a',state:'available',jobs:reviewJobs,read_at:'2026-12-18T19:00:00Z',
  }})});
  const ui=actionPage.$;
  const owner=actionPage.hooks.state.session;
  Object.assign(owner,{retention_status_available:true,report_correction_nodes:['node-a'],
    usage_access:{daily_weekly_reports_available:true,nodes:[{node_id:'node-a',node:true}]}});
  ui('retention-node').value='node-a';ui('retention-detail').hidden=false;
  await ui('retention-node').listeners.change[0]();
  const queue=ui('retention-jobs'),allLinks=queue.querySelectorAll('a');
  assert(contents(queue).includes('待核对的周报（3）') && contents(queue).includes('等待自动整理'));
  assert.deepEqual(allLinks.map(a=>new URL(a.href).hash.split('&check=')[1]),['ledger','sources','shared',undefined]);
  assert.deepEqual(allLinks.map(a=>a.textContent),['核对用量补记','核对共享 GPU 来源','核对共享 GPU 用量','查看本周报告修订']);
  owner.report_correction_nodes=[];
  await ui('retention-node').listeners.change[0]();
  assert.equal(queue.querySelectorAll('a').length,0);
  for(const mode of ['active','waiting','failed','invalid']){
    let reads=0;
    const base={total_tasks:2,completed_tasks:0,active_tasks:0,waiting_tasks:0,failed_tasks:0,updated_at:'2026-12-04T12:00:00Z'};
    const processing={...base,group:'processing_details',...(mode==='waiting'?{waiting_tasks:2}:mode==='failed'?{failed_tasks:1,waiting_tasks:1,next_due_at:'2099-01-01T00:00:00Z'}:{active_tasks:2})};
    if(mode==='invalid')processing.completed_tasks=2;
    const maintenance=[{...base,group:'sampling_analysis',completed_tasks:2},processing];
    const follow=await page(layout,{overviewOnly:true,overview:async()=>{
      reads++;
      return {body:{node_id:'node-a',state:'available',automatic_configured:true,read_at:'2026-12-04T12:00:00Z',
        jobs:[{week:'2026-11-23',state:'completed',stage:'done',updated_at:'2026-12-04T12:00:00Z',maintenance}]}};
    }});
    Object.assign(follow.hooks.state.session,{retention_status_available:true});
    follow.$('retention-node').value='node-a';follow.$('retention-detail').hidden=true;
    assert.equal(reads,0,'collapsed follow-up status stays lazy');
    follow.$('retention-toggle').listeners.click[0]();await settle();
    const text=contents(follow.$('retention-jobs'));
    assert(text.includes('原包与用量明细已整理'));
    if(mode==='invalid')assert(text.includes('后续明细进度暂时无法读取'));
    else{
      assert(text.includes('后续明细 · 2 / 4 项完成'));
      assert(text.includes(mode==='failed'?'需要检查':mode==='waiting'?'等待继续':'整理中'));
      assert.equal(follow.$('retention-jobs').querySelectorAll('details').length,1);
      assert(!text.includes('已保存任务已完成'));
      if(mode==='failed')assert(text.includes('等待任务下次继续'),'the saved due time does not promise automatic retry of the failed task');
    }
    assert.equal(reads,1,'showing saved follow-up tasks adds no polling or writes');
  }
}
console.log('GPU overview: '+checks+' hardware-only reads, scoped errors, recovery and stale-session cases passed.');
console.log('Retention: lazy scoped reads, report links, stale responses and distinct pending/failed follow-up progress passed in both layouts.');
