import assert from 'node:assert/strict';
import fs from 'node:fs';
import {page} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const media='application/vnd.aris.workspace+json';
const contents=node=>[node.textContent || '',...node.children.map(child=>typeof child==='string'?child:contents(child))].join(' ');
function hardware(node,count=2){return {node_id:node,status:'ONLINE',telemetry_status:'CURRENT',observed_at:'2026-12-04T12:00:00Z',heartbeat_at:'2026-12-04T12:00:00Z',system_observed_at:'2026-12-04T12:00:00Z',system_freshness:'CURRENT',cpu_percent:10,memory_total_bytes:32*2**30,memory_available_bytes:16*2**30,gpus:Array.from({length:count},(_,index)=>({index,name:'Fixture GPU',state:'busy',memory_used_mib:1024,memory_total_mib:49152,utilization_percent:90,temperature_c:70}))};}
function usage(node,hours){return {node_id:node,recorded_microseconds:hours*3600000000,days:[{date:'2026-12-04',recorded_microseconds:hours*3600000000}]};}
const expired=()=>({status:410,body:{error:{code:'USAGE_DETAIL_EXPIRED',message:'Interval detail has expired'}}});
const failure=status=>({status,body:{error:{code:status===403?'PERMISSION_DENIED':'DEPENDENCY_UNAVAILABLE',message:'Synthetic unavailable read'}}});
function ready(p){Object.assign(p.hooks.state.session,{nodes:['node-a','node-b'],workspace_overview_available:true,live_preview_available:true,retention_status_available:false,saved_snapshots_available:false});p.$('general-node').value='';p.$('general-start').value='2026-11-30';p.$('general-end').value='2026-12-04';}
let checks=0;
for(const layout of layouts){
  for(const retired of [false,true]){
  const events=[];let broken=true;
  const p=await page(layout,{overviewOnly:true,overview:async(query,request)=>{
    events.push({query,request});
    if(query.intent==='hardware'){
      assert.equal(request.headers.Accept,media);
      assert.deepEqual(query,{intent:'hardware',node_id:'node-a'});
      return {body:{tool:'vega.hardware.general',role_id:'vega',schema_version:1,request_id:'fixture',facts:hardware(query.node_id)}};
    }
    if(query.node_id==='node-a' && broken)return retired?expired():failure(503);
    return {body:{hardware:hardware(query.node_id,query.node_id==='node-a'?2:3),recorded_usage:usage(query.node_id,query.node_id==='node-a'?1:4),retention:null}};
  }});
  ready(p);await p.hooks.refreshOverview();
  assert.deepEqual(p.$('general-data').querySelectorAll('.node-panel').map(node=>node.dataset.nodeId),['node-a','node-b']);
  assert.equal(p.$('general-data').querySelectorAll('.gpu-row').length,5);
  assert.match(contents(p.$('overview-stats')),/授权节点 2/);
  const totals=p.$('overview-stats').children.find(node=>contents(node).includes('已记录用量'));
  assert.match(contents(totals),retired?/明细已过期/:/暂不可用/);assert(!contents(totals).includes('GPU h'),'unknown usage must not look like zero or a complete known subtotal');
  assert.match(contents(p.$('overview-trend')),retired?/已过保留期.*快照与周报.*日汇总或周报/:/暂不可用/);
  assert.match(p.$('general-message').textContent,retired?/node-a.*用量明细已过保留期.*快照与周报/:/node-a.*用量统计暂不可用/);
  assert(!p.$('general-message').textContent.includes('节点未能读取'),'statistics failure must not remove a valid hardware node');
  assert.equal(events.filter(event=>event.query.intent==='hardware').length,1);
  broken=false;const before=events.length;await p.hooks.refreshOverview();
  assert.equal(events.length-before,2,'a healthy refresh does not request extra hardware');
  assert(!contents(p.$('overview-stats')).includes('暂不可用'));
  assert.match(contents(p.$('overview-stats')),/已记录用量 5 GPU h/);
  assert(!contents(p.$('overview-trend')).includes('暂不可用'));assert.equal(p.$('general-message').textContent,'');checks++;
  }

  for(const mode of ['forbidden','not-found','signed-out','other-gone','expired-forbidden','expired-stale','disabled-workspace','bad-input','hardware-denied','wrong-node','wrong-role','stale']){
    let target,fallback=0;
    const q=await page(layout,{overviewOnly:true,overview:async(query)=>{
      if(query.node_id==='node-b')return {body:{hardware:hardware('node-b'),recorded_usage:usage('node-b',0),retention:null}};
      if(query.intent==='hardware'){
        fallback++;
        if(mode==='hardware-denied')return failure(403);
        return {body:{tool:'vega.hardware.general',role_id:mode==='wrong-role'?'nova':'vega',facts:hardware(mode==='wrong-node'?'other-node':'node-a')}};
      }
      if(['stale','expired-stale'].includes(mode))target.hooks.state.epoch++;
      if(['expired-stale','disabled-workspace'].includes(mode))return expired();
      if(mode==='expired-forbidden')return {...expired(),status:403};
      return failure(mode==='forbidden'?403:mode==='bad-input'?422:mode==='not-found'?404:mode==='signed-out'?401:mode==='other-gone'?410:503);
    }});target=q;ready(q);if(mode==='disabled-workspace')q.hooks.state.session.workspace_overview_available=false;await q.hooks.refreshOverview();
    assert.equal(fallback,['forbidden','bad-input','not-found','signed-out','other-gone','expired-forbidden','expired-stale','disabled-workspace','stale'].includes(mode)?0:1);
    if(['stale','expired-stale','signed-out'].includes(mode))assert.equal(q.$('general-data').children.length,0,'late data cannot enter another session');
    else{
      assert.deepEqual(q.$('general-data').querySelectorAll('.node-panel').map(node=>node.dataset.nodeId),['node-b']);
      assert.match(q.$('general-message').textContent,/1 个节点未能读取/);
      assert(!contents(q.$('general-data')).includes('other-node'));
    }
    checks++;
  }
}
console.log(`GPU overview: ${checks} cases across two URL layouts; isolated usage failures and explicit detail410, saved-summary guidance, known-zero recovery, same-scope hardware fallback, denied access and stale sessions passed`);
