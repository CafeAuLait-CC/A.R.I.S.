import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {Element} from './helpers/member_page.mjs';

class GridElement extends Element {
  style = {setProperty(name, value) { this[name] = value; }};
  get lastElementChild() { return this.children.at(-1); }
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
  const window = {arisCalendarRange: () => [monday]};
  vm.runInNewContext(source, {window, document:{createElement: tag => new GridElement(tag)}, Intl, Date, Option:GridElement});
  const dayMs = 86400000, day = Date.parse(monday + 'T00:00Z');
  const bounds = midnights.map((hour, i) => new Date(day + dayMs * i + hour * 3600000).toISOString());
  const identity = {actor:{timezone:'America/Toronto'},nodes:['one'],reservation_history_available:true};
  const week = {monday,timezone:identity.actor.timezone,node_id:'one',gpu_indices:[0,2],day_boundaries:bounds,
    bookings:events.map(([start_at,end_at]) => ({start_at,end_at,gpu_index:2,mine:true})),includes_other_bookings:true};
  const view = window.ARISReservationWeek({$, session:() => ({session:identity}), request:async () => week});
  view.configure(identity); $('calendar-node').value = 'one'; await view.load();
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
}
