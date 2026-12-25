import assert from 'node:assert/strict';
import fs from 'node:fs';
import {page,settle} from './helpers/member_page.mjs';

for (const layout of JSON.parse(fs.readFileSync(0,'utf8'))) {
  const days=Array.from({length:365},(_,i)=>({
    day:new Date(Date.UTC(2023,11,25+i)).toISOString().slice(0,10),
    recorded_microseconds:i<9?[0,1,1.1,1.2,4,1,1.1,1.2,4][i]*3600000000:null,partial:i===1,
  }));
  let release,reads=0;
  const p=await page(layout,{overviewOnly:true,overview:async()=>({status:503,body:{}}),
    activity:async req=>{
      assert.equal(req.body,'{}');
      ++reads;
      await new Promise(resolve=>{release=resolve;});
      return {body:{days,node_count:2,timezone:'America/Vancouver'}};
    }});
  p.hooks.displayMember('general');
  await settle();
  assert.equal(reads,1);
  assert.equal(p.$('general-data').children.length,0);
  release();await settle();
  const chart=p.$('activity-chart');
  const cells=chart.querySelectorAll('button');
  assert.equal(cells.length,365);
  const [axis,...weeks]=chart.querySelectorAll('.activity-week');
  assert.equal(weeks.length,53);
  assert.deepEqual(Array.from(axis.children,c=>c.textContent),['','','周一','','周三','','周五','']);
  assert.equal(weeks[0].children[2],cells[0]);
  assert.match(weeks[1].children[1].title,/2023-12-31 周日/);
  assert.match(weeks[1].children[2].title,/2024-01-01 周一/);
  assert.match(weeks[1].children[7].title,/2024-01-06 周六/);
  assert.deepEqual(cells.slice(0,10).map(b=>b.dataset.level),['0','1','2','3','4','1','2','3','4','missing']);
  assert.equal(cells.filter(cell=>cell.tabIndex===0).length,1);
  assert.match(cells[66].title,/2024-02-29 周四.*暂无/);
  assert.match(p.$('activity-range').textContent,/2 个节点合计.*2024-12-23/);
  const detail=chart.querySelector('.activity-detail');
  cells[1].listeners.mouseenter[0]();
  assert.match(detail.textContent,/周二.*1 GPU 小时.*已记录部分/);
  let focused=false;
  cells[8].focus=()=>{focused=true;};
  cells[1].listeners.keydown[0]({key:'ArrowRight',preventDefault(){}});
  assert(focused);
  chart.querySelector('.activity-grid').listeners.mouseleave[0]();
  assert.match(detail.textContent,/单日最高 4 GPU 小时/);
  await p.hooks.refreshOverview();
  assert.equal(reads,1);
  p.$('refresh-general').listeners.click[0]();
  assert.equal(reads,2);
  p.hooks.clear();release();await settle();
  assert(p.$('gpu-activity').hidden);
  assert.equal(chart.children.length,0);
}
console.log('GPU activity: both URL layouts, calendar, combined scale, missing days and session cleanup passed');
