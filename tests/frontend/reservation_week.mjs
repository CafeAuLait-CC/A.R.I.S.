import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element} from './helpers/member_page.mjs';

class GridElement extends Element {
  style = {setProperty(name, value) { this[name] = value; }};
  append(...items){super.append(...items);for(const item of items)if(item instanceof GridElement)item.parent=this;}
  remove(){if(this.parent)this.parent.children=this.parent.children.filter(item=>item!==this);}
  get lastElementChild() { return this.children.at(-1); }
  getBoundingClientRect() { return {left:0,right:50,top:0,height:this.height}; }
  setPointerCapture(id) { this.captured=id; }
  hasPointerCapture(id) { return this.captured===id; }
  releasePointerCapture() { this.captured=null; }
}

const source = fs.readFileSync(new URL('../../src/aris/interfaces/members/static/reservation-week.js', import.meta.url), 'utf8');
// Toronto has both a skipped and a repeated hour. Exercise the shipped
// renderer so calendar labels, clipped event geometry and detail agree.
for (const [monday, midnights, events, expected] of [
  ['2026-03-02', [5,5,5,5,5,5,5,4], [['2026-03-08T06:30Z','2026-03-08T07:30Z']], [[3,1],[6,1]]],
  ['2026-10-26', [4,4,4,4,4,4,4,5], [['2026-11-01T05:30Z','2026-11-01T06:30Z']], [[3,2]]],
]) {
  const nodes = new Map();
  const $ = id => {
    if (!nodes.has(id)) nodes.set(id, new GridElement());
    return nodes.get(id);
  };
  $('calendar-legend').append(new GridElement(),new GridElement());
  const times=new Map();
  const window = {arisCalendarRange: () => [monday],setTimeout(fn,delay){times.set(fn,delay);return fn;},clearTimeout(fn){times.delete(fn);}};
  let now = Date.parse(monday + 'T00:00Z');
  class Clock extends Date {static now() {return now;}}
  const keyEvents=new Map();
  vm.runInNewContext(source, {window, document:{createElement: tag => new GridElement(tag),addEventListener:(k,f)=>keyEvents.set(k,f),removeEventListener:k=>keyEvents.delete(k)}, Intl, Date:Clock, Option:GridElement});
  const dayMs = 86400000, day = Date.parse(monday + 'T00:00Z');
  const bounds = midnights.map((hour, i) => new Date(day + dayMs * i + hour * 3600000).toISOString());
  const identity = {actor:{timezone:'America/Toronto'},nodes:['one'],reservation_history_available:true,
    reservation_booking:{create_nodes:['one'],min_notice_seconds:0,max_duration_seconds:7200,max_advance_seconds:14*86400}};
  const week = {monday,timezone:identity.actor.timezone,node_id:'one',gpu_indices:[0,2],day_boundaries:bounds,
    bookings:events.map(([start_at,end_at]) => ({start_at,end_at,gpu_index:2,mine:true,action:{id:'own',version:3,status:'confirmed'}})),includes_other_bookings:true};
  const opened = [], managed = [];
  const actions = (record, label, time, valid) => {
    managed.push({record,label,time,valid});
    const el = new GridElement(); el.append(new GridElement('button')); return el;
  };
  const view = window.ARISReservationWeek({$, session:() => ({session:identity}), request:async (_url, query) => {assert.equal(query.include_my_actions,true);return week;},actions,openBooking:value=>opened.push(value)});
  view.configure(identity); $('calendar-node').value = 'one'; await view.load();
  assert.equal($('calendar-caption').textContent,monday==='2026-10-26'?'2026 年 10 月 26 日 – 11 月 1 日':'2026 年 3 月 2 日 – 8 日');
  const grid = $('calendar-days'), days = grid.querySelectorAll('.calendar-day');
  assert.equal(days.length, 7);
  const tracks = days[6].querySelectorAll('.calendar-track');
  assert.deepEqual(tracks.map(track => track.dataset.gpuIndex), [0,2]);
  assert.equal(tracks[0].querySelectorAll('.calendar-event').length, 0);
  const buttons = tracks[1].querySelectorAll('.calendar-event');
  const count = grid.children[0].style['--slot-count'];
  const fraction = pct => Math.round(parseFloat(pct) * count / 100);
  assert.deepEqual(buttons.map(el => [fraction(el.style.top),fraction(el.style.height)]), expected);
  buttons[0].listeners.click[0]();
  assert.match($('calendar-selection').textContent, /GPU 2.*我的预约/);
  assert.equal(managed[0].record.id,'own');
  assert.equal(managed[0].record.version,3);
  assert.equal(managed[0].label.index,2);
  assert(managed[0].valid());
  assert.equal($('calendar-selection').querySelectorAll('button').length,1);
  const lane=tracks[0];lane.height=count*10;
  const event=(row,target=lane)=>({target,clientY:row*10+5,preventDefault(){}});
  const hover=lane.querySelector('.calendar-slot-hover');
  lane.listeners.mousemove[0](event(3));assert(!hover.hidden,'empty cell highlights');
  lane.listeners.dblclick[0](event(3));
  assert.equal(opened.length,1);assert.equal(opened[0].gpuIndex,0);
  assert.equal(opened[0].start,Date.parse(bounds[6])+3*1800000,'DST occurrence is an exact instant');
  assert.equal(opened[0].end-opened[0].start,1800000);
  const booked=tracks[1];booked.height=count*10;
  booked.listeners.dblclick[0](event(3,booked));
  booked.listeners.mousemove[0](event(3,booked));
  assert(booked.querySelector('.calendar-slot-hover').hidden,'even a partially occupied cell stays unhighlighted');
  assert.equal(opened.length,1,'occupied cell does not prepare another booking');
  lane.listeners.dblclick[0](event(3,buttons[0]));assert.equal(opened.length,1,'event double-click keeps its existing detail action');
  lane.listeners.mouseleave[0]();assert(hover.hidden);
  if(monday==='2026-03-02'){
    lane.listeners.dblclick[0](event(4));assert.equal(opened.length,1,'skipped wall-clock hour cannot be booked');
  }
  const pointer=(track,type,row,extra={})=>track.listeners[type][0]({...event(row,track),clientX:20,button:0,isPrimary:true,pointerType:'mouse',pointerId:1,...extra});
  const drag=(track,first,last,extra={})=>{
    pointer(track,'pointerdown',first);
    pointer(track,'pointermove',last,extra);
    pointer(track,'pointerup',last,extra);
    assert(!keyEvents.has('keydown'));assert(!track.hasPointerCapture(1));
  };
  pointer(lane,'click',8,{pointerType:'touch'});
  assert.equal(opened.length,2);assert.equal(opened.pop().gpuIndex,0);
  pointer(lane,'click',8);assert.equal(opened.length,1,'mouse single click must not create a draft');
  drag(lane,11,8);
  assert.equal(opened.length,2);assert.equal(opened.pop().end-opened[0].end, (monday==='2026-03-02'?6:8)*1800000);
  drag(lane,8,10);assert.equal(opened.length,2);
  const span=opened.pop();assert.equal(span.end-span.start,5400000);assert.equal(span.gpuIndex,0);
  drag(lane,8,12);drag(lane,8,10,{clientX:51});drag(lane,8,8);
  pointer(lane,'pointerdown',8,{pointerType:'touch'});assert(!lane.hasPointerCapture(1));
  pointer(lane,'pointerdown',8);pointer(lane,'pointermove',10);assert.match(hover.textContent,/–/);
  keyEvents.get('keydown')({key:'Escape'});pointer(lane,'pointerup',10);assert(hover.hidden);
  pointer(lane,'pointerdown',8);pointer(lane,'pointercancel',10);pointer(lane,'pointerup',10);
  pointer(lane,'pointerdown',8);week.truncated=true;pointer(lane,'pointerup',10);week.truncated=false;
  if(monday==='2026-03-02')drag(lane,3,6);
  else drag(booked,2,5);
  assert.equal(opened.length,1,'reject occupied interior, clock gaps, over-limit, canceled, truncated or cross-GPU selections');
  identity.reservation_booking.create_nodes=[];
  lane.listeners.dblclick[0](event(8));assert.equal(opened.length,1,'no create permission');
  identity.reservation_booking.create_nodes=['one'];week.truncated=true;
  lane.listeners.dblclick[0](event(8));assert.equal(opened.length,1,'incomplete week cannot identify an empty cell');
  week.truncated=false;now=Date.parse(bounds[7]);
  lane.listeners.dblclick[0](event(8));assert.equal(opened.length,1,'past cell is inactive');
  now=Date.parse(bounds[0]);view.clear();
  assert(!managed[0].valid());
  buttons[0].listeners.click[0]();
  assert.equal(managed.length,1,'detached buttons cannot reopen a previous selection');
  week.bookings[0].mine=false;
  view.configure(identity);$('calendar-node').value='one';await view.load();
  const line=grid.querySelector('.calendar-now');
  assert(!line.hidden);assert.equal(times.size,1);
  const jump=grid.querySelector('.calendar-clock-label');
  assert.equal(jump.textContent,'00:00');
  assert(grid.querySelector('.calendar-axis-head').contains(jump));
  grid.clientHeight=200;grid.querySelector('.calendar-axis-body').offsetHeight=1000;grid.scrollTop=500;
  jump.listeners.click[0]();assert.equal(grid.scrollTop,0);
  now=Date.parse(bounds[6])+3.25*1800000;
  keyEvents.get('visibilitychange')();
  assert(line.hidden);
  const lanes=grid.querySelectorAll('.calendar-lanes');
  assert.equal(lanes[0].style['--first-start'],'100%');
  assert.equal(grid.querySelectorAll('.calendar-day-label')[0].tagName,'span');
  assert.equal(fraction(lanes[6].style['--first-start']),midnights[7]===4?6:4);
  assert(!$('calendar-outside').hidden);
  identity.reservation_booking.max_advance_seconds=3600;
  keyEvents.get('visibilitychange')();
  assert.equal(fraction(lanes[6].style['--after-start']),midnights[7]===4?8:6);
  identity.reservation_booking.max_advance_seconds=14*86400;
  assert.equal(grid.querySelectorAll('.calendar-now').filter(n=>!n.hidden).length,1);
  assert.equal(fraction(grid.querySelectorAll('.calendar-now')[6].style.top),3);
  assert.equal(times.size,1);
  now=Date.parse(bounds[0]);
  grid.querySelector('.calendar-event').listeners.click[0]();
  assert.equal(managed.length,1,'other bookings never offer actions');
  view.clear();assert.equal(times.size,0);assert(!keyEvents.has('visibilitychange'));
  lane.listeners.dblclick[0](event(8));assert.equal(opened.length,1,'discarded week cannot open a stale draft');
  assert.equal(view.focusDevice('other',0),false);
  assert.equal(view.focusDevice('one',2),true);
  const loading=view.load();
  assert(!$('calendar-create').disabled);
  $('calendar-create').listeners.click[0]();
  const early=opened.pop();
  assert.equal(early.node,'one');assert.equal(early.gpuIndex,2);
  assert(!early.start && !early.checkAvailability);
  await loading;
  assert.equal(grid.querySelectorAll('.calendar-track').filter(lane=>lane.dataset.selected).length,7);
  assert.match($('calendar-status').textContent,/已选 GPU 2/);
  $('calendar-finder').open=true;$('calendar-finder').listeners.toggle[0]();
  assert.match($('calendar-suggestions').children[0].textContent,/^GPU 2/,'overview GPU comes first');
  $('calendar-finder').open=false;
  $('calendar-create').listeners.click[0]();
  assert.equal(opened.at(-1).gpuIndex,2);
  await $('calendar-node').listeners.change[0]();
  $('calendar-create').listeners.click[0]();
  assert.equal(opened.at(-1).gpuIndex,undefined);
  assert(view.focusDevice('one',2));
  assert.equal(view.focusNode('other'),false);
  assert.equal(view.focusNode('one'),true);
  await view.load();
  assert.equal(grid.querySelectorAll('.calendar-track').filter(lane=>lane.dataset.selected).length,0);
  assert.equal(view.focusDevice('one',777),true);
  await view.load();
  assert.match($('calendar-status').textContent,/不在当前日历/);
  const finder=$('calendar-finder'),picker=$('calendar-length'),results=$('calendar-suggestions');
  now=Date.parse(bounds[6])+3*1800000;
  await view.load();assert(!finder.hidden);
  finder.open=true;finder.listeners.toggle[0]();
  assert.equal(results.children.length,2);
  assert.match(results.children[0].textContent,/GPU 0.* – /);
  results.children[0].listeners.mouseenter[0]();
  const previews=()=>grid.querySelectorAll('.calendar-candidate');
  assert.equal(previews().length,monday==='2026-10-26'?1:2,'preview splits only over missing rows');
  assert(previews().every(piece=>piece.parent.dataset.gpuIndex===0));
  results.children[1].listeners.focus[0]();results.children[0].listeners.mouseleave[0]();
  assert.equal(previews().length,1);
  assert.equal(previews()[0].parent.dataset.gpuIndex,2);
  results.children[1].listeners.blur[0]();assert.equal(previews().length,0);
  if(monday==='2026-10-26')assert.match(results.children[0].textContent,/GMT.*GMT/);
  assert.match(results.children[1].textContent,/GPU 2/);
  {
    const day=$('calendar-slot-day'),after=$('calendar-slot-after');
    day.value=monday==='2026-10-26'?'2026-11-01':'2026-03-08';
    day.listeners.change[0]();
    after.value='09:30';after.listeners.change[0]();
    assert.match(results.children[0].textContent,/09:30 – 10:30/);
    const earlier=$('calendar-earlier'),later=$('calendar-later'),prior=results.children[0],count=opened.length;
    assert(earlier.disabled && !later.disabled && !$('calendar-slot-paging').hidden);
    later.listeners.click[0]();
    assert.match(results.children[0].textContent,/10:00 – 11:00/);
    assert(!earlier.disabled);prior.listeners.click[0]();assert.equal(opened.length,count);
    earlier.listeners.click[0]();
    assert.match(results.children[0].textContent,/09:30 – 10:30/);
    picker.value='90';picker.listeners.change[0]();
    assert.match(results.children[0].textContent,/09:30 – 11:00/);
    picker.value='60';picker.listeners.change[0]();
    results.children[0].listeners.click[0]();
    assert.equal(opened.pop().start,Date.parse(bounds[7])-14.5*3600000);
    after.value='02:00';after.listeners.change[0]();
    assert.match(results.children[0].textContent,monday==='2026-10-26'?/02:00 – 03:00/:/03:00 – 04:00/);
    after.value='23:30';after.listeners.change[0]();
    assert.equal(results.children.length,0,'do not invent time on the next week');
    after.value='';day.value='';after.listeners.change[0]();
  }
  {
    const previous=now;
    now=Date.parse(bounds[7])-12*3600000+2*60000;
    const firstStart=now+8*60000+21000;
    const firstEnd=firstStart+15*60000;
    const interval=(a,b)=>({start_at:new Date(a).toISOString(),end_at:new Date(b).toISOString(),gpu_index:2});
    week.bookings.push(interval(now-60000,firstStart),interval(firstEnd,now+3600000));
    picker.value='15';picker.listeners.change[0]();
    assert.match(results.children[0].textContent,/12:05 – 12:20/);
    results.children[1].listeners.mouseenter[0]();
    assert(Math.abs(parseFloat(previews()[0].style.height)*count/100-.5)<1e-6);
    assert.match(results.children[1].textContent,/12:10:21.*12:25:21/);
    results.children[1].listeners.click[0]();
    assert.equal(previews().length,0);
    const candidate=opened.pop();
    assert.equal(candidate.start,firstStart);assert.equal(candidate.end,firstEnd);
    assert.equal(candidate.gpuIndex,2);assert(candidate.checkAvailability);
    picker.value='30';picker.listeners.change[0]();
    results.children[1].listeners.click[0]();
    assert.equal(opened.pop().start,now+3600000,'longer duration skips the short gap');
    week.bookings.splice(-2);
    now=previous;picker.value='60';picker.listeners.change[0]();
  }
  const before=opened.length,stale=results.children[0];
  results.children[1].listeners.click[0]();
  const plan=opened.pop();
  assert.equal(plan.start,Date.parse(week.bookings[0].end_at),'half-open interval permits exact previous end');
  assert.equal(plan.end-plan.start,3600000);
  assert.equal(plan.gpuIndex,2);assert(plan.checkAvailability);
  picker.value='120';picker.listeners.change[0]();
  stale.listeners.click[0]();assert.equal(opened.length,before);
  results.children[0].listeners.click[0]();
  assert.equal(opened.pop().start,now,'slot retains the exact instant across daylight saving');
  now+=1000;
  results.children[0].listeners.click[0]();assert.equal(opened.length,before);
  assert.match($('calendar-slot-note').textContent,/已过/);
  now=Date.parse(bounds[7])-1800000;
  picker.listeners.change[0]();assert.equal(results.children.length,0);
  picker.value='30';picker.listeners.change[0]();assert.equal(results.children.length,2);
  assert($('calendar-slot-paging').hidden,'single start needs no paging');
  assert(!view.focusNode('other',{find:true}));
  finder.open=false;
  now=Date.parse(bounds[6])+3600000;
  const requested=now+90*60000+17000;
  assert(view.focusNode('one',{find:true,windowHint:{from:requested,minutes:17}}));
  await view.load();
  assert.equal(picker.value,'17');
  assert.equal($('calendar-slot-after').value,'requested');
  assert.equal($('calendar-slot-day').value,bounds[6].slice(0,10));
  results.children[0].listeners.click[0]();
  const check=opened.pop();
  assert.equal(check.start,requested);assert.equal(check.end,requested+17*60000);
  assert.equal(check.checkAvailability,true);
  assert(view.focusNode('one',{find:true,windowHint:{from:now-1000,minutes:10}}));
  await view.load();assert.equal(picker.value,'10');
  assert.equal($('calendar-slot-after').value,'');assert.equal($('calendar-slot-day').value,'');
  assert(view.focusNode('one',{find:true}));assert(finder.open);
  assert.equal(results.children.length,0);
  now=Date.parse(bounds[7])-3600000;
  await view.load();assert.equal(results.children.length,2);
  assert.equal(picker.value,'60');
  const previous=results.children[0];
  week.truncated=true;await view.load();assert(finder.hidden);previous.listeners.click[0]();assert.equal(opened.length,before);
  week.truncated=false;week.includes_other_bookings=false;await view.load();assert(finder.hidden);
  week.includes_other_bookings=true;now=Date.parse(bounds[0]);
  identity.reservation_booking.max_advance_seconds=3600;
  now=Date.parse(bounds[0])-3600000-30000;
  await view.load();
  assert(finder.hidden);assert.equal($('calendar-create').textContent,'预约其他日期');
  assert.equal(times.size,1);
  const [[wake,delay]]=[...times];assert.equal(delay,30001);
  now+=delay;wake();
  assert(!finder.hidden);assert.equal($('calendar-create').textContent,'新建预约');
  assert.equal(grid.querySelectorAll('.calendar-day-label')[0].tagName,'button');
  assert.equal(fraction(grid.querySelector('.calendar-lanes').style['--after-start']),1);
  now=Date.parse(bounds[0]);
  identity.reservation_booking=null;identity.reservation_booking_unavailable=true;
  view.configure(identity);$('calendar-node').value='one';await view.load();
  assert.match($('calendar-status').textContent,/新建预约暂不可用/,'Unavailable policy reads are explained in the calendar');
  assert($('calendar-create').disabled,'An unavailable policy does not authorize a new booking');
  assert(!$('calendar-create').hidden,'The unavailable entry remains visible with the calendar explanation');
  assert($('calendar-create-hint').hidden);assert($('calendar-outside').hidden);
  identity.reservation_booking_unavailable=false;
  view.configure(identity);$('calendar-node').value='one';await view.load();
  assert($('calendar-create').hidden,'A view-only member is not offered a new booking entry');
  assert(!/新建预约暂不可用/.test($('calendar-status').textContent));
  const beforeLate=opened.length;
  identity.reservation_booking={create_nodes:['one'],min_notice_seconds:0,max_duration_seconds:7200,max_advance_seconds:604800};
  view.configure(identity);$('calendar-node').value='one';
  $('calendar-next').listeners.click[0]();
  assert($('calendar-create').disabled);
  $('calendar-create').listeners.click[0]();assert.equal(opened.length,beforeLate);
  $('calendar-today').listeners.click[0]();assert(!$('calendar-create').disabled);
  view.leave();$('calendar-create').listeners.click[0]();
  assert.equal(opened.length,beforeLate,'leaving while a read is pending invalidates early creation');
}
