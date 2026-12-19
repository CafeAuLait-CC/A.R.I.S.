import assert from 'node:assert/strict';
import fs from 'node:fs';
import {page} from './helpers/member_page.mjs';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
const priorZone=process.env.TZ;
process.env.TZ='America/New_York';
try {
  // The later occurrence of 01:30 must survive an unchanged datetime-local.
  const picked=Date.parse('2026-11-01T06:30:00Z');
  class Clock extends Date {static now(){return Date.parse('2026-11-01T00:00:00Z');}}
  for(const layout of layouts){
    let missing=false,reason='MAINTENANCE_NOT_COVERED';
    const p=await page(layout,{Date:Clock,overview:async(body)=>{
      if(body.intent==='reservation_availability')return {body:{facts:{code:'NOT_EVALUATED',reason}}};
      assert.equal(body.intent,'reservation_choices');
      return {body:{facts:{labels:[0,...(missing?[]:[2])].map(index=>({node_id:'node-a',index,gpu_uuid:'GPU-'+index,model:'Fixture'}))}}};
    }});
    p.hooks.state.session.reservation_booking={create_nodes:['node-a'],min_notice_seconds:60,max_advance_seconds:604800,max_duration_seconds:3600};
    const selection={node:'node-a',earliest:picked,latest:picked+1799000,start:picked,end:picked+1800000,gpuIndex:2};
    await p.hooks.openCreateBooking(selection);
    assert(p.$('booking-dialog').open);
    assert.equal(p.$('booking-start').value,'2026-11-01T01:30:00');
    assert.equal(p.$('booking-target').value,'GPU-2');
    assert.equal(p.$('booking-duration').textContent,'共 30 分钟');
    assert(p.$('booking-duration-120').hidden);
    await p.$('check-booking').listeners.click[0]();
    assert.match(p.$('booking-message').textContent,/维护日历/);
    assert.throws(()=>p.hooks.bookingValues(),/请填写预约用途/);
    p.$('booking-duration-60').listeners.click[0]();
    assert.equal(p.$('booking-message').textContent,'');
    assert.equal(p.$('booking-duration').textContent,'共 1 小时');
    assert.equal(p.$('booking-end').value,'2026-11-01T02:30:00');
    p.$('booking-duration-30').listeners.click[0]();
    p.$('booking-purpose').value='Calendar fixture';
    assert.equal(p.hooks.bookingValues().parameters.start_at,'2026-11-01T06:30:00Z');
    assert.equal(p.hooks.bookingValues().parameters.end_at,'2026-11-01T07:00:00Z');
    for(const code of ['MAINTENANCE_NOT_COVERED','MAINTENANCE_UNCONFIGURED','RULES_UNCONFIGURED']){
      reason=code;
      await p.$('check-booking').listeners.click[0]();
      assert.equal(p.$('booking-message').textContent.includes('维护日历'),code.startsWith('MAINTENANCE_'));
    }
    p.$('booking-start').value='2026-11-01T03:00:00';p.$('booking-end').value='2026-11-01T03:30:00';
    assert.equal(p.hooks.bookingValues().parameters.start_at,'2026-11-01T08:00:00Z','edited fields use the new time');
    assert.equal(p.control.submitted,0,'opening and editing a draft sends no command');
    p.hooks.state.session.reservation_booking.max_duration_seconds=7200;
    await p.hooks.openCreateBooking({...selection,end:picked+5400000});
    p.$('booking-purpose').value='Calendar fixture';
    assert.equal(p.hooks.bookingValues().parameters.end_at,'2026-11-01T08:00:00Z');
    assert.equal(p.control.submitted,0);
    reason='MAINTENANCE_NOT_COVERED';
    await p.hooks.openCreateBooking({...selection,checkAvailability:true});
    assert.match(p.$('booking-message').textContent,/维护日历/);
    assert.equal(p.control.submitted,0);
    missing=true;await p.hooks.openCreateBooking({...selection,checkAvailability:true});
    assert.equal(p.$('booking-target').value,'','missing target cannot silently select a different GPU');
    assert.match(p.$('booking-message').textContent,/重新选择设备/);
    assert.throws(()=>p.hooks.bookingValues(),/请选择可预约设备/);
    p.hooks.state.session.reservation_actions=['cancel','release'];
    p.hooks.state.session.reservation_booking.extend_nodes=['node-a'];
    const row={id:'owned',version:2,status:'confirmed',start_at:picked,end_at:picked+1800000};
    const device={node_id:'node-a',index:2};
    const actions=p.hooks.reservationActions(row,device,'Local times');
    assert.deepEqual(Array.from(actions.children,b=>b.dataset.reservationAction),['cancel','extend']);
    const active={...row,start_at:Clock.now()-1000};
    p.hooks.state.session.reminders_available=true;
    assert.equal(p.hooks.reservationActions(row,device,'').children.at(-1).textContent,'开始提醒');
    assert.equal(p.hooks.reservationActions(active,device,'').children.at(-1).textContent,'结束提醒');
    assert(!p.hooks.reservationActions({...row,status:'cancelled'},device,'').children.length);
    p.hooks.state.session.reminders_available=false;
    assert.equal(p.hooks.reservationActions(active,device,'').children[0].dataset.reservationAction,'release');
    assert.equal(p.hooks.reservationActions({...active,end_at:Clock.now()},device,'').children.length,0);
    p.hooks.reservationActions(row,device,'',()=>false).children[0].listeners.click[0]();
    assert.equal(p.hooks.state.intent,null);
    actions.children[1].listeners.click[0]();
    assert(!p.$('booking-durations').hidden);
    assert.equal(p.$('booking-duration').textContent,'延长 30 分钟');
    assert(p.$('booking-duration-120').hidden);
    p.$('booking-duration-60').listeners.click[0]();
    p.$('booking-duration-60').listeners.click[0]();
    assert.equal(p.hooks.bookingValues().parameters.new_end_at,'2026-11-01T08:00:00Z');
    const end=p.$('booking-end');
    let normalized=end.value;
    Object.defineProperty(end,'value',{configurable:true,get:()=>normalized,set:v=>{normalized=v.replace(/T(\d\d:\d\d):00$/,'T$1');}});
    const earlier={...row,start_at:picked-5400000,end_at:picked-1800000};
    p.hooks.reservationActions(earlier,device,'').children[1].listeners.click[0]();
    assert.equal(end.value,'2026-11-01T01:30');
    assert.equal(p.hooks.bookingValues().parameters.new_end_at,'2026-11-01T06:30:00Z');
    missing=false;
    await p.hooks.openCreateBooking({...selection,start:picked-1800000,earliest:picked-1800000});
    p.$('booking-purpose').value='Calendar fixture';
    p.$('booking-duration-30').listeners.click[0]();
    assert.equal(p.hooks.bookingValues().parameters.end_at,'2026-11-01T06:30:00Z');
    end.value='2027-03-14T02:30';
    assert.throws(()=>p.hooks.bookingValues(),/结束时间/);
    p.$('reservation-dialog').open=true;
    const old={...row,status:'completed',gpu_uuid:'GPU-2',purpose:'My earlier project',
      start_at:'2026-10-20T05:00:00Z',end_at:'2026-10-20T05:15:00Z'};
    const historical={...device,gpu_uuid:'GPU-2',model:'Fixture'};
    const repeat=p.hooks.reservationRecord(old,historical).children.at(-1).children.at(-1);
    assert.equal(repeat.textContent,'再次预约');
    await repeat.listeners.click[0]();
    const draft=p.hooks.bookingValues();
    assert.equal(draft.command,'reservation.create');assert.equal(draft.end-draft.start,900000);
    assert.equal(draft.parameters.purpose,old.purpose);assert(draft.start>Clock.now());
    assert.equal(draft.parameters.gpu_uuid,'GPU-2');assert(!('reservation_id' in draft.parameters));
    const startInput=p.$('booking-start'),edit=target=>p.$('booking-form').listeners.input[0]({target});
    startInput.value='2026-11-01T10:00';edit(startInput);
    assert.equal(p.hooks.bookingValues().end-p.hooks.bookingValues().start,900000);
    end.value='2026-11-01T11:45';edit(end);
    startInput.value='2026-11-01T11:00';edit(startInput);
    assert.equal(p.hooks.bookingValues().end-p.hooks.bookingValues().start,2700000);
    const replaced={...old,gpu_uuid:'GPU-RETIRED',status:'cancelled'};
    const retry=p.hooks.reservationRecord(replaced,{...historical,gpu_uuid:replaced.gpu_uuid}).children.at(-1).children.at(-1);
    await retry.listeners.click[0]();
    assert.equal(p.$('booking-target').value,'','same index cannot stand in for different hardware');
    assert.throws(()=>p.hooks.bookingValues(),/请选择可预约设备/);
    p.$('reservation-dialog').open=false;
    assert.equal(repeat.listeners.click[0](),undefined);
    actions.children[1].listeners.click[0]();
    assert.equal(p.hooks.bookingValues().parameters.expected_version,2);
    actions.children[0].listeners.click[0]();
    assert.equal(p.hooks.state.intent.parameters.reservation_id,'owned');
    assert.equal(p.control.submitted,0,'no writes until the existing review is confirmed');
  }
} finally {
  if(priorZone===undefined)delete process.env.TZ;else process.env.TZ=priorZone;
}
console.log('Calendar draft: selected GPU, exact DST instant, edited time and missing-device fallback passed');
