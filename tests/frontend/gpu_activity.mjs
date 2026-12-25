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
      const {year}=JSON.parse(req.body);
      assert([undefined,2023,2000].includes(year));
      ++reads;
      await new Promise(resolve=>{release=resolve;});
      const rows=year?Array.from({length:year===2000?366:365},(_,i)=>({
        day:new Date(Date.UTC(year,0,i+1)).toISOString().slice(0,10),
        recorded_microseconds:null,partial:false,
      })):days;
      return {body:{days:rows,years:[2024,2023,2000],node_count:2,timezone:'America/Vancouver'}};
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
  const yearButtons=p.$('activity-years').querySelectorAll('button');
  assert.deepEqual(yearButtons.map(b=>b.textContent),['最近一年','2024','2023','2000']);
  const choose=i=>yearButtons[i].listeners.click[0]();
  await choose(1);
  assert.equal(reads,1);
  assert.match(chart.querySelector('button').title,/2024-01-01/);
  assert.equal(chart.querySelectorAll('button').length,358);
  assert.equal(chart.querySelectorAll(".activity-future").length,8);
  await choose(0);
  assert.match(chart.querySelector('button').title,/2023-12-25/);
  const stale=choose(2);
  assert.equal(reads,2);
  await choose(0);
  release();await stale;
  assert.match(p.$('activity-range').textContent,/最近一年/);
  const leap=choose(3);
  release();await leap;
  assert.equal(chart.dataset.weeks,'54');
  assert.equal(chart.querySelectorAll('button').length,366);
  assert.match(chart.querySelectorAll('button').at(-1).title,/2000-12-31 周日/);
  assert.match(p.$('activity-range').textContent,/2000 年/);
  p.$('refresh-general').listeners.click[0]();
  assert.equal(reads,4);
  p.hooks.clear();release();await settle();
  assert(p.$('gpu-activity').hidden);
  assert.equal(p.$('activity-years').children.length,0);
  assert.equal(chart.children.length,0);
}
console.log('GPU activity: both URL layouts, calendar, combined scale, missing days and session cleanup passed');
