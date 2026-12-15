import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const script=fs.readFileSync(new URL('../../src/aris/interfaces/usage/static/usage-monthly.js',import.meta.url),'utf8');
for(const layout of layouts){
  const elements=new Map([...layout.usage_html.matchAll(/\bid="([^"]+)"/g)].map(([,id])=>[id,new Element()]));
  const $=id=>elements.get(id),window={},requests=[],messages=[],downloads=[];
  let input={node_id:'node-a',mode:'mine',month:'2026-11'},busy=false,pending;
  let result={...input,month:'2026-11-01',timezone:'America/Vancouver',read_at:'2026-12-15T00:00:00Z',saved_days:1,recorded_microseconds:0,session_microseconds:null,fingerprint:'a'.repeat(64),days:[{day:'2026-11-01',state:'not_saved',recorded_microseconds:null},{day:'2026-11-02',state:'saved',coverage:'partial',recorded_microseconds:0},{day:'2026-11-03',state:'not_closed',recorded_microseconds:null}]};
  const document={createElement:tag=>{const item=new Element(tag);if(tag==='a')item.click=()=>downloads.push(item.download);return item;},createElementNS:(_ns,tag)=>new Element(tag)};
  vm.runInNewContext(script,{window,document,Intl,Date,URL:{createObjectURL:()=> 'blob:fixture',revokeObjectURL(){}},setTimeout:fn=>fn()});
  const view=window.createMonthlyUsage({el:$,selection:()=>input,lock:value=>{busy=value;view.setBusy(value);},isBusy:()=>busy,message:(...args)=>messages.push(args),request:async(path,query)=>{requests.push([path,query]);if(pending)return pending;return {json:async()=>result,blob:async()=>({})};}});
  assert.equal(requests.length,0);
  assert.equal(await view.load(),true);
  assert.equal($('monthly-days').children.length,3);
  assert.match($('monthly-total').textContent,/0 GPU 小时/);
  assert.match($('monthly-note').textContent,/没有保存结果的日期不计为零/);
  assert.equal($('monthly-days').children[0].children[2].textContent,'暂无汇总');
  assert.equal($('monthly-days').children[1].children[2].textContent,'0 GPU 小时');
  assert.equal($('monthly-days').children[2].children[2].textContent,'尚未结束');
  await $('monthly-csv').listeners.click[0]();
  assert.equal(requests[1][0],'monthly/csv');assert.equal(requests[1][1].expected_fingerprint,result.fingerprint);
  assert.equal(downloads[0],'aris-daily-usage-2026-11.csv');
  let finish;pending=new Promise(resolve=>finish=resolve);
  const stale=view.load();view.reset();busy=false;
  finish({json:async()=>result});await stale;
  assert.equal($('monthly-days').children.length,0);assert.equal($('monthly-csv').disabled,true);
  pending=null;result={...result,mode:'node'};
  assert.equal(await view.load(),false);assert.equal($('monthly-days').children.length,0);
  assert.match(messages.at(-1)[0],/当前选择不同/);
  input={...input,month:''};const count=requests.length;
  assert.equal(await view.load(),false);assert.equal(requests.length,count);
}
console.log('Monthly usage: lazy saved-day reads, verified zero versus missing, exact CSV versions, failed scope binding and cleared-session replies passed');
