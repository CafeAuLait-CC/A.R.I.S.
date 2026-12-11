import assert from 'node:assert/strict';
import fs from 'node:fs';
import {page} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const contents=node=>[node.textContent || '',...node.children.map(child=>typeof child==='string'?child:contents(child))].join(' ');
function hardware(node,count=2){return {node_id:node,status:'ONLINE',telemetry_status:'CURRENT',observed_at:'2026-12-04T12:00:00Z',heartbeat_at:'2026-12-04T12:00:00Z',system_observed_at:'2026-12-04T12:00:00Z',system_freshness:'CURRENT',cpu_percent:10,memory_total_bytes:32*2**30,memory_available_bytes:16*2**30,gpus:Array.from({length:count},(_,index)=>({index,name:'Fixture GPU',state:'busy',memory_used_mib:1024,memory_total_mib:49152,utilization_percent:90,temperature_c:70}))};}
const failure=status=>({status,body:{error:{code:'DEPENDENCY_UNAVAILABLE',message:'Unavailable'}}});
let checks=0;
for(const layout of layouts){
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
}
console.log('GPU overview: '+checks+' hardware-only reads, scoped errors, recovery and stale-session cases passed.');
