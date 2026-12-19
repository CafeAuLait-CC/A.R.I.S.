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
    missing=true;await p.hooks.openCreateBooking(selection);
    assert.equal(p.$('booking-target').value,'','missing target cannot silently select a different GPU');
    assert.match(p.$('booking-message').textContent,/重新选择设备/);
    assert.throws(()=>p.hooks.bookingValues(),/请选择可预约设备/);
  }
} finally {
  if(priorZone===undefined)delete process.env.TZ;else process.env.TZ=priorZone;
}
console.log('Calendar draft: selected GPU, exact DST instant, edited time and missing-device fallback passed');
