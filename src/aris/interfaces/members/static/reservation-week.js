"use strict";
window.ARISReservationWeek = ({$, request, session, openBooking}) => {
  let monday = '', generation = 0, visibleWeek;
  const atDay = (day, offset) => {
    const value = new Date(day + 'T12:00:00Z');
    value.setUTCDate(value.getUTCDate() + offset);
    return value.toISOString().slice(0, 10);
  };
  const element = (tag, value) => {
    const node = document.createElement(tag);
    node.textContent = value;
    return node;
  };

  function clear() {
    generation++;
    visibleWeek = null;
    $('calendar-create').disabled = true;
    monday = '';
    $('calendar-days').replaceChildren();
    $('calendar-status').textContent = '';
    $('calendar-caption').textContent = '';
    $('calendar-node').replaceChildren();
  }
  function bookingWindow(node, from, until) {
    const rules = session().session?.reservation_booking;
    if (!rules?.create_nodes.includes(node)) return null;
    const now = Date.now();
    const earliest = Math.max(from, Math.ceil((now + rules.min_notice_seconds * 1000) / 1000) * 1000);
    const latest = Math.min(until - 1000, Math.floor((now + rules.max_advance_seconds * 1000) / 1000) * 1000);
    return earliest <= latest ? {node, earliest, latest} : null;
  }
  function configure(identity) {
    clear();
    monday = window.arisCalendarRange(identity.actor.timezone, 'week')[0];
    $('calendar-node').replaceChildren(...identity.nodes.map(node => new Option(node, node)));
  }
  async function load() {
    const identity = session().session;
    if (!identity?.reservation_history_available || !monday) return;
    const stamp = ++generation;
    const node = $('calendar-node').value;
    visibleWeek = null;
    $('calendar-create').disabled = true;
    const days = $('calendar-days'), status = $('calendar-status');
    days.replaceChildren();
    $('calendar-caption').textContent = monday + ' — ' + atDay(monday, 6);
    if (!node) { status.textContent = '暂无可查看的节点。'; return; }
    status.textContent = '正在读取预约…';
    try {
      const week = await request('/internal/members/general', {node_id:node, monday}, 'POST', null,
        'application/vnd.aris.reservation-week+json');
      if (stamp !== generation) return;
      if (week.monday !== monday || week.node_id !== node || week.day_boundaries.length !== 8) throw Error();
      const bounds = week.day_boundaries.map(Date.parse);
      visibleWeek = {node, bounds};
      $('calendar-create').disabled = !bookingWindow(node, bounds[0], bounds[7]);
      const time = new Intl.DateTimeFormat('zh-CN', {timeZone:week.timezone, hour:'2-digit', minute:'2-digit', hourCycle:'h23'});
      const texts = ['周一','周二','周三','周四','周五','周六','周日'];
      const today = new Intl.DateTimeFormat('en-CA',{timeZone:week.timezone,year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date());
      const columns = texts.map((name, index) => {
        const col = document.createElement('section'), date = atDay(monday, index);
        const title = document.createElement('h3');
        const canBook = bookingWindow(node, bounds[index], bounds[index+1]);
        const label = element(canBook ? 'button' : 'span', name);
        label.className = 'calendar-day-label';
        label.append(element('b', date.slice(5).replace('-', '/')));
        if (canBook) {
          label.type = 'button';
          label.setAttribute('aria-label', '预约 ' + node + ' · ' + date);
          label.addEventListener('click', () => {
            const selection = bookingWindow(node, bounds[index], bounds[index+1]);
            if (selection && stamp === generation) openBooking(selection);
          });
        }
        title.append(label);
        if (date === today) title.setAttribute('aria-current','date');
        col.append(title);
        const list = document.createElement('ul');
        for (const booking of week.bookings) {
          const start = Date.parse(booking.start_at), end = Date.parse(booking.end_at);
          if (start >= bounds[index+1] || end <= bounds[index]) continue;
          const item = document.createElement('li');
          item.className = booking.mine ? 'own-booking' : 'other-booking';
          item.append(element('strong', 'GPU ' + booking.gpu_index), element('span',
            (start <= bounds[index] ? '00:00' : time.format(start)) + '–' +
            (end >= bounds[index+1] ? '24:00' : time.format(end))), element('small',booking.mine ? '我的预约' : '已预约'));
          list.append(item);
        }
        if (list.childElementCount) col.append(list);
        else col.append(element('p',week.truncated ? '—' : week.includes_other_bookings ? '无预约' : '无本人预约'));
        return col;
      });
      days.replaceChildren(...columns);
      status.textContent = (week.includes_other_bookings ? '节点预约' : '仅本人预约') + ' · ' + week.timezone +
        (week.truncated ? ' · 预约较多，本周仅展示前 256 条。' : '');
    } catch {
      if (stamp === generation) status.textContent = '暂时无法读取预约，请刷新重试。';
    }
  }
  for (const [id, offset] of [['calendar-prev',-7],['calendar-next',7]]) {
    $(id).addEventListener('click', () => {monday = atDay(monday, offset); load();});
  }
  $('calendar-today').addEventListener('click', () => {
    monday = window.arisCalendarRange(session().session.actor.timezone,'week')[0]; load();
  });
  $('calendar-node').addEventListener('change',load);
  $('calendar-refresh').addEventListener('click',load);
  $('calendar-create').addEventListener('click', () => {
    if (!visibleWeek) return;
    const {node, bounds} = visibleWeek;
    const selection = bookingWindow(node, bounds[0], bounds[7]);
    if (selection) openBooking(selection);
    else load();
  });
  return {clear, configure, load};
};
