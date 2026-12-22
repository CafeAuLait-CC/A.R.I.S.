"use strict";
window.ARISReservationWeek = ({$, request, session, openBooking, actions}) => {
  let monday = '', generation = 0, visibleWeek, preferredGpu, locate;
  // null shows the whole week. A day index always refers to server-provided local midnights.
  let dayIndex=null, lastDay=null;
  const jump=$('calendar-jump-date'),choose=$('calendar-choose');
  function closeJump(){
    jump.hidden=true;jump.className='';jump.tabIndex=0;
    choose.hidden=false;
  }
  choose.addEventListener('click',()=>{
    if(!monday)return;
    jump.hidden=false;
    if(typeof jump.showPicker==='function'){
      jump.className='picker-anchor';jump.tabIndex=-1;
      try{jump.showPicker();return;}catch{/* Inline date input on older embedded browsers. */}
    }
    choose.hidden=true;jump.className='';jump.tabIndex=0;jump.focus();
  });
  jump.addEventListener('keydown',event=>{
    if(event.key==='Escape'){event.preventDefault();closeJump();choose.focus();}
  });
  jump.addEventListener('change',()=>{
    const date=jump.value;
    if(!monday || !/^\d{4}-\d{2}-\d{2}$/.test(date) || date<'1970-01-05' || date>'9998-12-31' ||
       !Number.isFinite(Date.parse(date)) || atDay(date,0)!==date)return;
    const offset=(new Date(date+'T12:00:00Z').getUTCDay()+6)%7;
    monday=atDay(date,-offset);dayIndex=offset;
    closeJump();choose.focus();
    return load(true);
  });
  const weekdays=['周一','周二','周三','周四','周五','周六','周日'];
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

  let cancelRange, stopClock, suggest, clearSuggestion, search;
  const finder=$('calendar-finder'),lengthPicker=$('calendar-length'),results=$('calendar-suggestions');
  const devicePicker=$('calendar-slot-device');
  const dayPicker=$('calendar-slot-day'),afterPicker=$('calendar-slot-after');
  const customClock=$('calendar-slot-clock'),customMinutes=$('calendar-slot-minutes');
  const paging=$('calendar-slot-paging'),earlier=$('calendar-earlier'),later=$('calendar-later');
  earlier.addEventListener('click',()=>suggest?.(-1));
  later.addEventListener('click',()=>suggest?.(1));
  let cancelContinuation,findColumn;
  function resetFinder(){
    cancelContinuation?.();cancelContinuation=null;
    clearSuggestion?.();clearSuggestion=null;
    paging.hidden=true;
    suggest=findColumn=null;finder.hidden=true;results.replaceChildren();
    $('calendar-slot-note').textContent='';
  }
  finder.addEventListener('toggle',()=>{if(finder.open)suggest?.();else {clearSuggestion?.();cancelContinuation?.();}});
  for(const picker of [lengthPicker,dayPicker,afterPicker,devicePicker])picker.addEventListener('change',()=>suggest?.());
  for(const input of [customClock,customMinutes])input.addEventListener('input',()=>suggest?.());
  function resetFilters(){
    devicePicker.value='';dayPicker.value='';afterPicker.value='';lengthPicker.value='';
    customClock.value='';customMinutes.value='';
    customClock.hidden=customMinutes.hidden=true;
  }
  function configureFinder(week,bounds,slots,stamp,preview){
    const node=week.node_id,rules=session().session?.reservation_booking;
    if(!week.includes_other_bookings || week.truncated || !week.gpu_indices.length ||
       !bookingWindow(node,bounds[0],bounds.at(-1)))return;
    const hint=search?.node===node && search.monday===week.monday ? search : null;
    const lengths=[5,10,15,30,60,90,120,180,240,360,480,720,1440].filter(minutes=>minutes*60<=rules.max_duration_seconds);
    if(hint && hint.minutes*60<=rules.max_duration_seconds && !lengths.includes(hint.minutes)){
      lengths.push(hint.minutes);lengths.sort((a,b)=>a-b);
    }
    if(!lengths.length)return;
    const initial=hint?.initial;
    const indices=week.gpu_indices;
    const devices=new Map([['','任意 GPU']]);
    for(const gpu of indices)devices.set('gpu-'+gpu,'GPU '+gpu);
    for(let n=2;n<=indices.length;n++)devices.set('count-'+n,'至少 '+n+' 张同一时段');
    const device=initial?'':devicePicker.value;
    devicePicker.replaceChildren(...Array.from(devices,([key,label])=>new Option(label,key)));
    devicePicker.value=devices.has(device)?device:'';
    $('calendar-device-label').hidden=indices.length<2;
    if(hint)hint.initial=false;
    const custom=!initial && lengthPicker.value==='custom';
    const old=initial?hint.minutes:Number(lengthPicker.value);
    customMinutes.max=String(Math.floor(rules.max_duration_seconds/60));
    lengthPicker.replaceChildren(...lengths.map(minutes=>new Option(minutes%60?minutes+' 分钟':minutes/60+' 小时',String(minutes))));
    lengthPicker.append(new Option('自定义分钟','custom'));
    lengthPicker.value=custom?'custom':String(lengths.includes(old)?old:lengths.includes(60)?60:lengths[0]);
    const dayLabel=new Intl.DateTimeFormat('zh-CN',{timeZone:week.timezone,weekday:'short',month:'numeric',day:'numeric'});
    const dates=slots.map((_,i)=>atDay(week.monday,(dayIndex??0)+i));
    const hintDay=hint?.from!=null && dates.find((_,i)=>hint.from>=bounds[i] && hint.from<bounds[i+1]);
    const oldDay=initial?hintDay:dayPicker.value,oldTime=initial && hintDay?'requested':afterPicker.value;
    const days=dates.filter((_,i)=>bookingWindow(node,bounds[i],bounds[i+1]));
    dayPicker.disabled=dayIndex!==null;
    dayPicker.replaceChildren(...(dayIndex===null?[new Option('任意一天','')]:[]),...days.map(day=>new Option(dayLabel.format(bounds[dates.indexOf(day)]),day)));
    dayPicker.value=dayIndex!==null?dates[0]:days.includes(oldDay)?oldDay:'';
    const times=Array.from(new Set(slots.flat().map(slot=>slot.label))).sort();
    afterPicker.replaceChildren(new Option('不限',''),new Option('指定时间','custom'),...times.filter(t=>t!=='00:00').map(t=>new Option(t,t)));

    const choices=slots.flat(),weekEnd=Date.parse(week.day_boundaries[7]);
    const time=window.arisClockLabel(week.timezone,{year:false,seconds:false});
    const formatTime=new Intl.DateTimeFormat('zh-CN',{timeZone:week.timezone,hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
    const localDay=new Intl.DateTimeFormat('zh-CN',{timeZone:week.timezone,month:'numeric',day:'numeric'});
    const repeated=new Set();
    for(const day of slots){
      const seen=new Set();
      for(const entry of day){
        if(seen.has(entry.label))repeated.add(localDay.format(entry.instant)+' '+entry.label);
        seen.add(entry.label);
      }
    }
    const shortTime=instant=>localDay.format(instant)+' '+formatTime.format(instant);
    const seconds=window.arisClockLabel(week.timezone,{year:false});
    if(hintDay)afterPicker.append(new Option(seconds.format(hint.from)+' 起','requested'));
    afterPicker.value=oldTime==='custom' || (hintDay && oldTime==='requested') || times.includes(oldTime)?oldTime:'';
    const ambiguous=t=>repeated.has(shortTime(Math.floor(t/1800000)*1800000));
    const rangeText=(start,end)=>{
      if(start%60000 || end%60000)return seconds.format(start)+' – '+seconds.format(end);
      if(ambiguous(start) || ambiguous(end))return time.format(start)+' – '+time.format(end);
      return shortTime(start)+' – '+(localDay.format(start)===localDay.format(end)?formatTime.format(end):shortTime(end));
    };
    // Keep half-hour navigation, but include the next five-minute mark and
    // the first whole second after each occupied interval. These can be the
    // only starts that fit between two non-grid bookings.
    const clock=window.arisZonedClock(week.timezone);
    function candidateStarts(range,after){
      const starts=new Set(choices.map(slot=>slot.instant));
      starts.add(Math.ceil(range.earliest/300000)*300000);
      for(const booking of week.bookings)starts.add(Math.ceil(Date.parse(booking.end_at)/1000)*1000);
      const requested=hintDay && afterPicker.value==='requested';
      if(requested)starts.add(hint.from);
      if(afterPicker.value==='custom'){
        for(const date of dates){
          if(dayPicker.value && dayPicker.value!==date)continue;
          for(const instant of clock.candidates(date+'T'+after))starts.add(instant);
        }
      }
      const day=dates.indexOf(dayPicker.value);
      return [...starts].filter(t=>Number.isFinite(t) && t>=range.earliest && t<=range.latest && t<weekEnd &&
        (!dayPicker.value || (day>=0 && t>=bounds[day] && t<bounds[day+1])) &&
        (requested ? t>=hint.from : !after || formatTime.format(t)>=after)).sort((a,b)=>a-b);
    }
    const note=$('calendar-slot-note');
    const {session:identity,epoch}=session(), nextMonday=atDay(week.monday,7);
    // A successful same-account recheck replaces the session object. Access changes reset the epoch.
    function validViewer(){
      const current=session();
      return epoch===current.epoch && current.session?.reservation_history_available &&
        current.session.actor.user_id===identity.actor.user_id && current.session.actor.timezone===identity.actor.timezone &&
        current.session.reservation_booking?.create_nodes.includes(node);
    }
    let revision=0,anchor,following,reading;
    cancelContinuation=()=>{
      ++revision;
      reading?.controller.abort();reading=null;following=null;
    };
    // Ask for the next week only when a matching start actually needs it.
    // The response is useful only while this finder and its identity remain current.
    function continueWeek(token,direction,expired){
      note.textContent='正在核对跨周时段…';
      if(!reading){
        const controller=new AbortController();
        const pending=request('/internal/members/general',{node_id:node,monday:nextMonday},'POST',null,
          'application/vnd.aris.reservation-week+json',controller);
        reading={controller,pending};
      }
      const current=reading;
      const valid=()=>stamp===generation && revision===token && finder.open && suggest===showSuggestions &&
        reading===current && validViewer();
      return current.pending.then(value=>{
        if(!valid())return;
        if(value.node_id!==node || value.monday!==nextMonday || value.timezone!==week.timezone ||
           value.includes_other_bookings!==true || value.truncated!==false ||
           value.day_boundaries?.length!==8 || Date.parse(value.day_boundaries[0])!==weekEnd ||
           !(Date.parse(value.day_boundaries[7])>weekEnd) || !Array.isArray(value.gpu_indices) ||
           !Array.isArray(value.bookings) || value.bookings.some(b=>!Number.isInteger(b.gpu_index) ||
             !(Date.parse(b.start_at)<Date.parse(b.end_at))))throw Error();
        following=value;
        reading=null;
        showSuggestions(direction,expired);
      }).catch(()=>{
        if(!valid())return;
        reading=null;
        note.textContent='无法核对下周预约，暂不显示跨周时段。';
        const retry=element('button','重新核对');
        retry.type='button';retry.className='quiet';
        retry.addEventListener('click',()=>{
          if(token===revision && stamp===generation && finder.open && suggest===showSuggestions && validViewer())
            return showSuggestions(direction,expired);
        });
        results.append(retry);
      }).finally(()=>{
        if(reading===current)reading=null;
      });
    }
    const showSuggestions=(direction=0,expired=false)=>{
      if(stamp!==generation || !finder.open || !validViewer())return;
      clearSuggestion?.();clearSuggestion=null;
      const token=++revision;
      customClock.hidden=afterPicker.value!=='custom';
      customMinutes.hidden=lengthPicker.value!=='custom';
      const duration=Number(customMinutes.hidden?lengthPicker.value:customMinutes.value);
      const after=customClock.hidden?afterPicker.value:customClock.value;
      results.replaceChildren();
      paging.hidden=true;
      note.textContent='';
      const badTime=!customClock.hidden && !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(after);
      const badDuration=customMinutes.hidden?!lengths.includes(duration):
        !Number.isInteger(duration) || duration<1 || duration>Number(customMinutes.max);
      customClock.setAttribute('aria-invalid',String(badTime));
      customMinutes.setAttribute('aria-invalid',String(badDuration));
      if(badTime || badDuration){
        note.textContent=badTime?'请选择最早开始时间。':'请输入 1 至 '+customMinutes.max+' 之间的整数分钟。';
        return;
      }
      if(!customClock.hidden && dayPicker.value && !clock.candidates(dayPicker.value+'T'+after).length){
        note.textContent='这一天因时钟调整没有该时间，请更换开始时间。';
        return;
      }
      const range=bookingWindow(node,bounds[0],bounds.at(-1));
      const length=duration*60000;
      const target=devicePicker.value;
      if(!devices.has(target)){note.textContent='请重新选择设备。';return;}
      const simultaneous=target.startsWith('count-')?Number(target.slice(6)):1;
      const choicesByGpu=new Map(),counts=new Map();
      if(range && week.includes_other_bookings && !week.truncated && length<=session().session.reservation_booking.max_duration_seconds*1000){
        const filtered=candidateStarts(range,after);
        const bookings=following?week.bookings.concat(following.bookings):week.bookings;
        const until=following && Date.parse(following.day_boundaries[7]);
        for(const gpu of indices){
          if(target.startsWith('gpu-') && target!=='gpu-'+gpu)continue;
          const booked=bookings.filter(b=>b.gpu_index===gpu)
            .map(b=>[Date.parse(b.start_at),Date.parse(b.end_at)]);
          const cross=following?.gpu_indices.includes(gpu);
          const free=filtered.filter(t=>(t+length<=weekEnd || !following || (cross && t+length<=until)) &&
            !booked.some(([a,b])=>a<t+length && b>t));
          choicesByGpu.set(gpu,free);
          for(const t of free)counts.set(t,(counts.get(t) || 0)+1);
        }
      }
      const possible=Array.from(counts.keys()).filter(t=>counts.get(t)>=simultaneous).sort((a,b)=>a-b);
      const ordered=following?possible:possible.filter(t=>t+length<=weekEnd);
      const needsNext=possible.length>ordered.length;
      if(needsNext && (!ordered.length || (direction>0 && anchor>=ordered.at(-1)))){
        return continueWeek(token,direction,expired);
      }
      if(!ordered.length){
        if(following && range && range.earliest+length>Date.parse(following.day_boundaries[7])){
          note.textContent='找空档最多核对到下周末。请缩短时长或通过新建预约核对。';
          return;
        }
        note.textContent=simultaneous>1?'没有 '+simultaneous+' 张 GPU 同时满足所选时长。请调整日期或时长。':'所选时间内没有合适的空档。请调整设备、日期或时长。';
        return;
      }
      // Page by actual starts, including both instances of a repeated local hour.
      if(direction>0)anchor=ordered.find(t=>t>anchor) ?? ordered.at(-1);
      else if(direction<0)anchor=ordered.findLast(t=>t<anchor) ?? ordered[0];
      else anchor=ordered[0];
      earlier.disabled=anchor===ordered[0];
      later.disabled=!needsNext && anchor===ordered.at(-1);
      paging.hidden=possible.length<2;
      const candidates=[];
      for(const [gpu,free] of choicesByGpu){
        // A concurrent match must cover the entire same interval on each listed card.
        const start=free.find(t=>(following || t+length<=weekEnd) && (simultaneous>1?t===anchor:t>=anchor));
        if(start!==undefined)candidates.push({gpu,start,end:start+length});
      }
      candidates.sort((a,b)=>Number(b.gpu===preferredGpu)-Number(a.gpu===preferredGpu) || a.start-b.start || a.gpu-b.gpu);
      for(const {gpu,start,end} of candidates){
        const button=element('button','GPU '+gpu+' · '+rangeText(start,end));
        button.type='button';button.className=gpu===preferredGpu?'':'quiet';button.title=seconds.format(start)+' – '+seconds.format(end);
        let hide;
        const highlight=()=>{
          if(stamp!==generation || token!==revision || !finder.open || suggest!==showSuggestions || !validViewer())return;
          clearSuggestion?.();
          hide=clearSuggestion=preview(gpu,start,end);
        };
        const unhighlight=()=>{if(hide && hide===clearSuggestion){hide();clearSuggestion=null;}};
        button.addEventListener('mouseenter',highlight);
        button.addEventListener('focus',highlight);
        button.addEventListener('mouseleave',unhighlight);
        button.addEventListener('blur',unhighlight);
        button.addEventListener('click',()=>{
          if(stamp!==generation || token!==revision || !finder.open || suggest!==showSuggestions || !validViewer())return;
          const valid=bookingWindow(node,start,end);
          if(valid?.earliest!==start || week.truncated || !week.includes_other_bookings ||
             length>session().session.reservation_booking.max_duration_seconds*1000){suggest(0,true);return;}
          unhighlight();
          openBooking({...valid,start,end,gpuIndex:gpu,checkAvailability:true});
        });
        results.append(button);
      }
      const help=simultaneous>1?'这些 GPU 在同一时段没有预约。每次只能选择一张，仍需核对维护、并发和额度。':
        target?'点击时段核对维护和预约冲突。':'每张卡显示一个可选时段，选中后核对维护和预约冲突。';
      note.textContent=(expired?'原时段已过，请重新选择。':'')+help;
    };
    findColumn=(date,gpu)=>{
      const i=dates.indexOf(date);
      if(stamp!==generation || !validViewer() || !indices.includes(gpu) || i<0 ||
         !bookingWindow(node,bounds[i],bounds[i+1]))return;
      dayPicker.value=date;
      devicePicker.value='gpu-'+gpu;
      // Opening a column starts from the first available time that day.
      afterPicker.value='';
      if(finder.open)showSuggestions();
      else finder.open=true;
      lengthPicker.focus({preventScroll:true});
      finder.scrollIntoView?.({block:'nearest'});
    };
    suggest=showSuggestions;
    finder.hidden=false;
    if(finder.open)suggest();
  }
  let pendingWeek,entering;
  function cancelWeek(){
    pendingWeek?.controller.abort();
    pendingWeek=null;
  }
  function cancelNavigation(){
    entering?.controller.abort();
    entering=null;
  }
  function requestWeek(identity,node){
    const controller=new AbortController();
    const promise=request('/internal/members/general',{node_id:node,monday,include_my_actions:true},'POST',null,
      'application/vnd.aris.reservation-week+json',controller);
    return {identity,node,monday,controller,promise};
  }
  // This read must remain invisible until navigation has validated the same permissions.
  function beginNavigation(){
    cancelNavigation();
    const {session:identity,epoch}=session(),node=$('calendar-node').value;
    if(!identity?.reservation_history_available || !monday || !identity.nodes.includes(node))return null;
    entering={...requestWeek(identity,node),epoch,generation,started:Date.now()};
    entering.promise.catch(()=>{});
    return entering;
  }
  function fetchWeek(identity,node,reuse,entry){
    if(reuse && pendingWeek?.identity===identity && pendingWeek.node===node && pendingWeek.monday===monday){
      return pendingWeek.promise;
    }
    cancelWeek();
    const age=entry?Date.now()-entry.started:null;
    if(entry && entry===entering && entry.epoch===session().epoch && entry.generation+1===generation &&
        entry.node===node && entry.monday===monday && identity.nodes.includes(node) &&
        entry.identity.actor.user_id===identity.actor.user_id && entry.identity.actor.timezone===identity.actor.timezone &&
        age>=0 && age<12000 && !entry.controller.signal.aborted){
      pendingWeek={...entry,identity};
      entering=null;
    }else{
      cancelNavigation();
      pendingWeek=requestWeek(identity,node);
    }
    return pendingWeek.promise;
  }
  function leave() {
    cancelNavigation();
    locate=undefined;
    cancelWeek();
    search=undefined;
    cancelRange?.();
    stopClock?.();resetFinder();finder.open=false;
    generation++;
  }
  function clear() {
    leave();
    preferredGpu = undefined;
    resetFilters();
    visibleWeek = null;dayIndex=null;lastDay=null;closeJump();jump.value='';
    $('calendar-create').hidden = true;
    $('calendar-create').disabled = true;
    $('calendar-create').textContent='新建预约';
    $('calendar-create-hint').hidden = true;
    monday = '';
    $('calendar-days').replaceChildren();
    $('calendar-selection').textContent = '';
    $('calendar-legend').hidden = true;
    $('calendar-status').textContent = '';
    $('calendar-caption').textContent = $('calendar-short-caption').textContent = '';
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
  // The booking rule constrains the start instant, not the entire grid row.
  function slotWindow(node,slot) {
    const limits=bookingWindow(node,slot.instant,slot.end);
    if(!limits)return null;
    let start=limits.earliest;
    if(start>slot.instant){
      const preferred=Math.max(start,Date.now()+1000);
      const five=Math.ceil(preferred/300000)*300000;
      const minute=Math.ceil(preferred/60000)*60000;
      start=five<=limits.latest?five:minute<=limits.latest?minute:Math.min(limits.latest,start+30000);
    }
    return {...limits,start};
  }
  function configure(identity) {
    clear();
    $('calendar-create').hidden = !identity.reservation_history_available || (!identity.reservation_booking?.create_nodes.length && !identity.reservation_booking_unavailable);
    monday = window.arisCalendarRange(identity.actor.timezone, 'week')[0];
    $('calendar-node').replaceChildren(...identity.nodes.map(node => new Option(node, node)));
  }
  function focusNode(node,{find=false,windowHint}={}) {
    const identity = session().session;
    if (!identity?.reservation_history_available || !identity.nodes.includes(node)) return false;
    if(find && !identity.reservation_booking?.create_nodes.includes(node))return false;
    locate=undefined;
    $('calendar-node').value = node;
    if ($('calendar-node').value !== node) return false;
    monday = window.arisCalendarRange(identity.actor.timezone, 'week')[0];
    preferredGpu = undefined;dayIndex=null;lastDay=null;devicePicker.value='';
    search=undefined;
    if(find){
      resetFinder();
      const {minutes,from}=windowHint || {};
      if(Number.isInteger(minutes) && minutes>0 && minutes*60<=identity.reservation_booking.max_duration_seconds){
        const future=Number.isSafeInteger(from) && !(from%1000) && bookingWindow(node,from,from+1000);
        if(future){
          const date=dateAt(from,identity.actor.timezone);
          monday=atDay(date,-((new Date(date+'T12:00Z').getUTCDay()+6)%7));
        }
        search={node,monday,minutes,from:future?from:null,initial:true};
      }
      resetFilters();
      finder.open=true;
    }
    return true;
  }
  function dateAt(instant,timeZone) {
    const parts=new Intl.DateTimeFormat('en-CA',{timeZone,year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(instant);
    const {year,month,day}=Object.fromEntries(parts.map(p=>[p.type,p.value]));
    return year+'-'+month+'-'+day;
  }
  function focusReservation(node,row) {
    const start=Date.parse(row.start_at),end=Date.parse(row.end_at),now=Date.now();
    if(!row.id || !(start<end && now<end) || !['confirmed','active'].includes(row.status) || !focusNode(node))return false;
    const date=dateAt(Math.max(start,now),session().session.actor.timezone);
    dayIndex=(new Date(date+'T12:00Z').getUTCDay()+6)%7;
    monday=atDay(date,-dayIndex);
    resetFilters();finder.open=false;
    locate={node,id:row.id,date};
    return true;
  }
  function focusDevice(node, index) {
    if(!Number.isInteger(index) || index<0 || !focusNode(node))return false;
    preferredGpu = index;
    return true;
  }
  function bookingTarget(target) {
    return preferredGpu === undefined ? target : {...target, gpuIndex:preferredGpu};
  }
  // Match local half-hours across the week. On clock-change days a wall-clock
  // label can be skipped or repeated, even though instants remain ordered.
  function weekScale(bounds, clock) {
    const halfHour = 1800000;
    const daySlots = bounds.slice(0, -1).map((start, day) => {
      const seen = new Map(), slots = [];
      for (let instant = start; instant < bounds[day + 1]; instant += halfHour) {
        const label = clock.format(instant);
        const count = (seen.get(label) || 0) + 1;
        seen.set(label, count);
        slots.push({key: label + '/' + count, label, count, instant, end: Math.min(instant + halfHour, bounds[day + 1])});
      }
      return slots;
    });
    const reference = daySlots.reduce((longest, slots) => slots.length > longest.length ? slots : longest);
    const positions = new Map(reference.map((slot, i) => [slot.key, i]));
    return {reference, days: daySlots.map(slots => slots.map(slot => ({...slot, row: positions.get(slot.key)})))};
  }

  function intervals(start, end, slots) {
    const parts = [];
    for (const slot of slots) {
      if (start >= slot.end || end <= slot.instant) continue;
      const span = slot.end - slot.instant;
      const top = slot.row + (Math.max(slot.instant, start) - slot.instant) / span;
      const bottom = slot.row + (Math.min(slot.end, end) - slot.instant) / span;
      const last = parts[parts.length - 1];
      if (last && last.bottom === top) last.bottom = bottom;
      else parts.push({top, bottom});
    }
    return parts;
  }

  function renderWeek(week, bounds, stamp, viewport, target) {
    const zone = week.timezone, node = week.node_id, tracks = week.gpu_indices;
    const days = $('calendar-days'), status = $('calendar-status'), legend = $('calendar-legend');
    const selectionText = $('calendar-selection');
    const clock = new Intl.DateTimeFormat('zh-CN', {timeZone:zone, hour:'2-digit', minute:'2-digit', hourCycle:'h23'});
    const fullTime = window.arisClockLabel(zone,{year:false,seconds:false});
    const currentDay = bounds.findIndex((start, i) => start <= Date.now() && Date.now() < bounds[i + 1]);
    const text = [zone==='America/Vancouver'?'温哥华时间':zone];
    if(!week.includes_other_bookings)text.push('仅本人预约');
    if (preferredGpu !== undefined && !tracks.includes(preferredGpu)) {
      text.push('此设备不在当前日历中，请重新选择');
      preferredGpu = undefined;
    }
    if (preferredGpu !== undefined) text.push('已选 GPU ' + preferredGpu);
    if (week.truncated) text.push('仅展示前 256 条');
    else if (!week.bookings.some(b=>Date.parse(b.start_at)<bounds.at(-1) && Date.parse(b.end_at)>bounds[0])) text.push(week.includes_other_bookings ? '暂无预约' : '暂无本人预约');
    if (session().session?.reservation_booking_unavailable) text.push('新建预约暂不可用：预约规则需要核对，请稍后刷新或联系管理员');
    status.textContent = text.join(' · ');
    if(target)status.textContent+=' · 未在当天找到这笔预约，请在我的预约中核对最新状态。';
    if (!tracks.length) return;
    legend.hidden = false;
    legend.lastElementChild.hidden = !week.includes_other_bookings;
    const block = (tag, className, value = '') => {
      const el = element(tag, value); el.className = className; return el;
    };
    const sheet = block('div',dayIndex===null?'calendar-sheet':'calendar-sheet single-day');
    const {reference, days: slots} = weekScale(bounds, clock);
    let finderWindow;
    const createHint=window.matchMedia?.('(pointer: coarse)').matches
      ? '轻点空档新建预约' : '双击空档新建预约，拖动选时段';
    sheet.style.setProperty('--gpu-count', tracks.length);
    sheet.style.setProperty('--slot-count', reference.length);
    const axis = block('div','calendar-axis');
    const clockHead=block('div','calendar-axis-head','时间');
    const labelNow=block('button','calendar-clock-label');
    labelNow.type='button';labelNow.hidden=true;labelNow.title='定位到当前时间';
    clockHead.append(labelNow);axis.append(clockHead);
    const ticks = block('div','calendar-axis-body');
    const position = (el, row, size) => {
      el.style.top = (row * 100 / reference.length) + '%';
      if (size !== undefined) el.style.height = (size * 100 / reference.length) + '%';
    };
    for (const [i, slot] of reference.entries()) {
      if (!slot.label.endsWith(':00')) continue;
      const tick = block('span','calendar-tick', slot.label + (slot.count > 1 ? ' ②' : ''));
      position(tick, i); ticks.append(tick);
    }
    ticks.append(block('span','calendar-tick last','24:00'));
    axis.append(ticks); sheet.append(axis);
    const markers=[];
    function preview(gpu,start,end){
      const pieces=[];
      for(const [i,{byGpu}] of markers.entries()){
        if(bounds[i]>=end || bounds[i+1]<=start)continue;
        for(const part of intervals(start,end,slots[i])){
          const piece=block('div','calendar-candidate');
          piece.setAttribute('aria-hidden','true');
          position(piece,part.top,part.bottom-part.top);
          byGpu.get(gpu).append(piece);
          pieces.push(piece);
        }
      }
      return ()=>{for(const piece of pieces)piece.remove();};
    }
    let selected, reveal;
    slots.forEach((_, index) => {
      const offset=(dayIndex??0)+index,name=weekdays[offset];
      const col = block('section',offset>=5?'calendar-day weekend':'calendar-day'), date = atDay(monday,offset);
      const head = block('div','calendar-day-head'), title = element('h3','');
      const from = bounds[index], until = bounds[index + 1];
      let canBook,canFind;
      const updateDate=available=>{
        const searchable=available && Boolean(findColumn);
        if(searchable!==canFind){
          canFind=searchable;
          headers.replaceChildren(...tracks.map(gpu=>{
            const label=block(searchable?'button':'span','calendar-gpu-label','GPU '+gpu);
            if(gpu===preferredGpu)label.dataset.selected='true';
            if(searchable){
              label.type='button';
              label.title='查找 '+node+' · '+date+' · GPU '+gpu+' 的预约空档';
              label.setAttribute('aria-label',label.title);
              label.setAttribute('aria-controls','calendar-finder');
              label.addEventListener('click',()=>{
                if(stamp===generation)findColumn?.(date,gpu);
              });
            }
            return label;
          }));
        }
        if(canBook===available)return;
        canBook=available;
        const label=block(available?'button':'span','calendar-day-label',name);
        label.append(element('b',date.slice(5).replace('-','/')));
        if(available){
          label.type='button';
          label.setAttribute('aria-label','预约 '+node+' · '+date);
          label.addEventListener('click',()=>{
            const selection=bookingWindow(node,from,until);
            if(selection && stamp===generation)openBooking(bookingTarget(selection));
          });
        }
        title.dataset.outside=String(!available);
        title.replaceChildren(label);
      };
      head.append(title);
      const headers = block('div','calendar-gpu-headings'), lanes = block('div','calendar-lanes');
      const occupiedRows = new Set(slots[index].map(slot => slot.row));
      const byGpu = new Map();
      for (const gpu of tracks) {
        const lane = block('div','calendar-track');
        lane.dataset.gpuIndex = gpu;
        if (gpu === preferredGpu) {
          lane.dataset.selected = 'true';
        }
        const hover = block('div','calendar-slot-hover');
        hover.hidden = true;
        hover.setAttribute('aria-hidden','true');
        lane.append(hover);
        const bookings = week.bookings.filter(booking => booking.gpu_index === gpu)
          .map(booking => ({start:Date.parse(booking.start_at),end:Date.parse(booking.end_at)}));
        const slotAt = e => {
          const rect = lane.getBoundingClientRect();
          if (!rect.height || e.clientX < rect.left || e.clientX >= rect.right) return null;
          const row = Math.floor((e.clientY - rect.top) * reference.length / rect.height);
          return slots[index].find(value => value.row === row);
        };
        const emptySlot = e => {
          if (stamp !== generation || week.truncated || e.target !== lane) return null;
          const slot = slotAt(e);
          if(!slot)return null;
          // A booking inside this row only blocks its own interval.
          const rect=lane.getBoundingClientRect();
          const at=slot.instant+((e.clientY-rect.top)*reference.length/rect.height-slot.row)*(slot.end-slot.instant);
          let from=slot.instant,end=slot.end;
          for(const b of bookings){
            if(b.end<=at)from=Math.max(from,b.end);
            else if(b.start>at)end=Math.min(end,b.start);
            else return null;
          }
          const window=slotWindow(node,{instant:from,end});
          return window?{slot,selection:{...window,end,gpuIndex:gpu}}:null;
        };
        const highlight = e => {
          const empty = emptySlot(e);
          hover.hidden = !empty;
          lane.classList.toggle('calendar-can-create',Boolean(empty));
          lane.title = empty ? node + ' · GPU ' + gpu + ' · ' + fullTime.format(empty.selection.start) + ' · 双击新建预约' : '';
          if(empty){
            const {slot,selection}=empty,offset=(selection.earliest-slot.instant)/(slot.end-slot.instant);
            position(hover,slot.row+offset,(selection.end-selection.earliest)/(slot.end-slot.instant));
          }
          return empty;
        };
        // Capture only a primary mouse drag. A tap continues to scroll or
        // select a short reservation, and a double click still picks one cell.
        let drag, suppressClick = false;
        const rangeAt = e => {
          const last = slotAt(e);
          if (!last || stamp !== generation || week.truncated || drag.first.row === last.row) return null;
          const [first,final] = drag.first.row < last.row ? [drag.first,last] : [last,drag.first];
          const size = final.row - first.row + 1;
          const limits=slotWindow(node,first);
          if(!limits)return null;
          const {start}=limits,end=final.end;
          if (end-start > session().session.reservation_booking.max_duration_seconds*1000 ||
              slots[index].filter(slot=>slot.row>=first.row && slot.row<=final.row).length !== size ||
              bookings.some(booking=>booking.start < end && booking.end > start)) return null;
          const offset=(start-first.instant)/(first.end-first.instant);
          return {row:first.row+offset,size:size-offset,selection:{...limits,end,gpuIndex:gpu}};
        };
        const resetDrag = () => {
          if (!drag) return;
          const id = drag.id;
          drag = null;cancelRange = null;
          document.removeEventListener('keydown',escapeDrag);
          if (lane.hasPointerCapture(id)) lane.releasePointerCapture(id);
          hover.hidden = true;hover.textContent = '';
          lane.classList.toggle('calendar-dragging',false);lane.classList.toggle('calendar-can-create',false);
          lane.title = '';
        };
        const escapeDrag = e => {if (e.key==='Escape') resetDrag();};
        lane.addEventListener('pointerdown',e => {
          suppressClick = false;
          if (e.pointerType!=='mouse' || e.button!==0 || !e.isPrimary || !lane.setPointerCapture) return;
          const empty = emptySlot(e);
          if (!empty) return;
          cancelRange?.();
          lane.classList.add('calendar-can-create');
          lane.setPointerCapture(e.pointerId);
          drag = {first:empty.slot,id:e.pointerId};
          cancelRange = resetDrag;
          document.addEventListener('keydown',escapeDrag);
        });
        lane.addEventListener('pointermove',e => {
          if (!drag || drag.id!==e.pointerId) return;
          const range = rangeAt(e);
          hover.hidden = !range;
          if (!range) return;
          lane.classList.add('calendar-dragging');
          position(hover,range.row,range.size);
          hover.textContent = clock.format(range.selection.start)+' – '+clock.format(range.selection.end);
        });
        lane.addEventListener('pointerup',e => {
          if (!drag || drag.id!==e.pointerId) return;
          const range = rangeAt(e);
          suppressClick = drag.first.row!==slotAt(e)?.row;
          resetDrag();
          if (range) openBooking(range.selection);
        });
        for (const type of ['pointercancel','lostpointercapture']) lane.addEventListener(type,e=>{
          if (drag?.id===e.pointerId) resetDrag();
        });
        lane.addEventListener('mousemove',e=>{if (!drag) highlight(e);});
        lane.addEventListener('mouseleave',() => {
          hover.hidden = true; lane.classList.toggle('calendar-can-create',false); lane.title = '';
        });
        lane.addEventListener('dblclick',e => {
          if(e.sourceCapabilities?.firesTouchEvents)return;
          const empty = highlight(e);
          if (!empty) return;
          e.preventDefault();
          openBooking(empty.selection);
        });
        for (let row = 0; row < reference.length; row++) {
          if (occupiedRows.has(row)) continue;
          const missing = block('div','calendar-clock-gap');
          missing.title = '当日无此时刻'; position(missing, row, 1); lane.append(missing);
        }
        // A five-minute booking is only a few pixels tall. A tap just outside
        // its painted block selects the closest booking in this GPU lane.
        lane.addEventListener('click', e => {
          if (e.target !== lane || suppressClick) return;
          let closest, distance = 12;
          for (const button of lane.querySelectorAll('.calendar-event')) {
            const rect = button.getBoundingClientRect();
            const delta = Math.max(rect.top - e.clientY, e.clientY - rect.bottom, 0);
            if (delta < distance) { closest = button; distance = delta; }
          }
          if(closest){closest.click();return;}
          if(e.pointerType==='touch' || e.pointerType==='pen' || e.sourceCapabilities?.firesTouchEvents){
            const empty=emptySlot(e);
            if(empty)openBooking(empty.selection);
          }
        });
        lanes.append(lane); byGpu.set(gpu, lane);
      }
      for (const booking of week.bookings) {
        const start = Date.parse(booking.start_at), end = Date.parse(booking.end_at);
        if (end <= from || start >= until) continue;
        const lane = byGpu.get(booking.gpu_index);
        const who = booking.mine ? '我的预约' : '已预约';
        const detail = node + ' · GPU ' + booking.gpu_index + ' · ' + fullTime.format(start) + ' — ' + fullTime.format(end) + ' · ' + who;
        for (const part of intervals(start, end, slots[index])) {
          const event = block('button','calendar-event ' + (booking.mine ? 'own-booking' : 'other-booking'));
          event.type = 'button'; event.title = detail; event.setAttribute('aria-label',detail);
          event.setAttribute('aria-pressed','false');
          const length = part.bottom - part.top;
          if (length >= 0.85) event.append(element('span', clock.format(Math.max(from, start))));
          if (length >= 2) event.append(element('small', end >= until ? '24:00' : clock.format(end)));
          position(event, part.top, part.bottom - part.top);
          const select=(scroll=true) => {
            if (stamp !== generation) return;
            selected?.setAttribute('aria-pressed','false');
            selected = event; event.setAttribute('aria-pressed','true');
            selectionText.textContent = detail;
            if (booking.mine && booking.action && actions) {
              const row = {...booking.action, start_at:booking.start_at, end_at:booking.end_at};
              const label = {node_id:node, index:booking.gpu_index};
              const valid = () => stamp === generation && selected === event;
              const buttons = actions(row, label, fullTime.format(start) + ' — ' + fullTime.format(end), valid);
              if (buttons.children.length) selectionText.append(buttons);
            }
            if(scroll)selectionText.scrollIntoView?.({block:'nearest',inline:'nearest'});
          };
          event.addEventListener('click',()=>select());
          if(target && !reveal && booking.mine && booking.action?.id===target.id){
            reveal=()=>{
              select(false);
              event.focus({preventScroll:true});
              event.scrollIntoView?.({block:'center',inline:'nearest'});
            };
          }
          lane.append(event);
        }
      }
      const nowLine=block('div','calendar-now');
      nowLine.hidden=true;lanes.append(nowLine);markers.push({title,nowLine,lanes,byGpu,updateDate});
      head.append(headers); col.append(head, lanes); sheet.append(col);
    });
    days.replaceChildren(sheet);
    // Time is local to the displayed week. Moving the marker never reads the network.
    let timer;
    const paintTime=(center=false)=>{
      if(timer!==undefined)window.clearTimeout(timer);
      if(stamp!==generation || document.hidden)return;
      const now=Date.now();
      let active=false,shaded=false;
      const rules=session().session?.reservation_booking;
      const enabled=rules?.create_nodes.includes(node);
      const range=bookingWindow(node,bounds[0],bounds.at(-1));
      const mask=enabled && !week.truncated;
      const dayWindows=[],enabledDates=[];
      for(const [index,{title,nowLine,lanes}] of markers.entries()){
        const dateEnabled=Boolean(bookingWindow(node,bounds[index],bounds[index+1]));
        enabledDates.push(dateEnabled);
        // The cutoffs limit start times only. Actual events are drawn over this shade.
        const rows=mask?slots[index].filter(slot=>range && slot.end-1000>=range.earliest && slot.instant<=range.latest):slots[index];
        const first=rows[0]?.row ?? reference.length,after=rows.length ? rows.at(-1).row+1 : first;
        dayWindows.push([dateEnabled,first,after].join(':'));
        const clipped=mask && rows.length?Math.max(0,range.earliest-rows[0].instant)/(rows[0].end-rows[0].instant):0;
        lanes.style.setProperty('--first-start',(first+clipped)*100/reference.length+'%');
        lanes.style.setProperty('--after-start',after*100/reference.length+'%');
        if(mask && (clipped>0 || rows.length<slots[index].length))shaded=true;
        const slot=slots[index].find(s=>s.instant<=now && now<s.end);
        nowLine.hidden=!slot;
        if(!slot){title.removeAttribute?.('aria-current');continue;}
        title.setAttribute('aria-current','date');
        active=true;
        const row=slot.row+(now-slot.instant)/(slot.end-slot.instant);
        position(nowLine,row);
        nowLine.setAttribute('aria-hidden','true');
        labelNow.textContent=clock.format(now);labelNow.setAttribute('aria-label','定位到现在 '+labelNow.textContent);
        if(center && days.clientHeight && ticks.offsetHeight){
          days.scrollTop=Math.max(0,row*ticks.offsetHeight/reference.length-days.clientHeight*.32);
        }
        if(center && days.scrollWidth>days.clientWidth){
          const column=sheet.children[index+1];
          days.scrollLeft=Math.max(0,column.offsetLeft-axis.offsetWidth-
            Math.max(0,(days.clientWidth-axis.offsetWidth-column.offsetWidth)/2));
        }
      }
      const windowKey=dayWindows.join(',');
      if(windowKey!==finderWindow){
        finderWindow=windowKey;
        resetFinder();
        configureFinder(week,bounds,slots,stamp,preview);
        $('calendar-create-hint').textContent=(findColumn?'点 GPU 列头找空档 · ':'')+createHint;
      }
      markers.forEach(({updateDate},i)=>updateDate(enabledDates[i]));
      labelNow.hidden=!active;
      $('calendar-outside').hidden=!shaded;
      $('calendar-create-hint').hidden=!range || week.truncated;
      $('calendar-create').textContent=enabled && !range?'预约其他日期':'新建预约';
      if(active && window.setTimeout)timer=window.setTimeout(()=>paintTime(),60000-now%60000+1);
      else if(enabled && now<bounds[0] && window.setTimeout){
        const next=slots.flat().find(slot=>slot.instant>now+rules.max_advance_seconds*1000);
        const wake=Math.min(bounds[0],next?next.instant-rules.max_advance_seconds*1000:Infinity);
        if(wake-now<2147483647)timer=window.setTimeout(()=>paintTime(),wake-now+1);
      }
    };
    labelNow.addEventListener('click',()=>paintTime(true));
    const repaint=()=>paintTime();
    document.addEventListener('visibilitychange',repaint);
    stopClock=()=>{
      if(timer!==undefined)window.clearTimeout(timer);
      document.removeEventListener('visibilitychange',repaint);
      stopClock=null;
    };
    paintTime(true);
    if(currentDay<0){days.scrollTop=0;days.scrollLeft=0;}
    if(reveal){
      status.textContent=text.join(' · ');
      reveal();
    }else if(viewport && viewport.bounds.length===bounds.length && viewport.bounds.every((t,i)=>t===bounds[i])){
      days.scrollTop=viewport.top;
      // Two- and three-card grids can have different column widths.
      const column=sheet.children[1]?.offsetWidth;
      if(viewport.width && column)days.scrollLeft=viewport.left*column/viewport.width;
    }
  }

  async function load(reuse=false,center=false,entry=null) {
    const target=locate && locate.node===$('calendar-node').value && dayIndex!==null && locate.date===atDay(monday,dayIndex) ? locate : null;
    locate=undefined;
    const displayed=visibleWeek?.stamp===generation ? visibleWeek : null;
    const grid=$('calendar-days');
    const viewport=!center && displayed?.bounds && grid.clientHeight ? {
      bounds:displayed.bounds,top:grid.scrollTop,left:grid.scrollLeft,
      width:grid.scrollWidth>grid.clientWidth ? grid.querySelector('.calendar-day')?.offsetWidth : 0,
    } : null;
    const previous=reuse===true ? displayed : null;
    cancelRange?.();stopClock?.();resetFinder();
    const identity = session().session;
    if (!identity?.reservation_history_available || !monday){cancelWeek();return;}
    const stamp = ++generation;
    const node = $('calendar-node').value;
    // Only a new booking for this week can start without the server's date boundaries.
    const currentWeek=dayIndex===null && monday===window.arisCalendarRange(identity.actor.timezone,'week')[0];
    visibleWeek = currentWeek && node ? {node,stamp} : null;
    $('calendar-create').disabled = !visibleWeek || !identity.reservation_booking?.create_nodes.includes(node);
    $('calendar-create').textContent='新建预约';
    const days = $('calendar-days'), status = $('calendar-status');
    $('calendar-create-hint').hidden = true;
    days.replaceChildren();
    $('calendar-selection').textContent = '';
    $('calendar-legend').hidden = true;
    const endDay=atDay(monday,6);
    const dateText=iso=>iso.slice(0,4)+' 年 '+Number(iso.slice(5,7))+' 月 '+Number(iso.slice(8))+' 日';
    const ending=monday.slice(0,4)!==endDay.slice(0,4)?dateText(endDay):
      (monday.slice(0,7)===endDay.slice(0,7)?'':Number(endDay.slice(5,7))+' 月 ')+Number(endDay.slice(8))+' 日';
    const single=dayIndex!==null;
    closeJump();
    if(single)lastDay=atDay(monday,dayIndex);
    const chosen=lastDay && monday<=lastDay && lastDay<=endDay?lastDay:atDay(monday,todayIndex());
    jump.value=single || monday!==window.arisCalendarRange(identity.actor.timezone,'week')[0]?chosen:'';
    $('calendar-caption').textContent=single?dateText(atDay(monday,dayIndex))+' '+weekdays[dayIndex]:dateText(monday)+' – '+ending;
    const compact=iso=>iso.replaceAll('-','/');
    const sameYear=monday.slice(0,4)===endDay.slice(0,4);
    $('calendar-short-caption').textContent=single?compact(lastDay)+' '+weekdays[dayIndex]:
      compact(monday)+' – '+compact(sameYear?endDay.slice(5):endDay);
    choose.setAttribute('aria-label',$('calendar-caption').textContent+'，选择日期查看当天预约');
    $('calendar-mode-week').setAttribute('aria-pressed',String(!single));
    $('calendar-mode-day').setAttribute('aria-pressed',String(single));
    $('calendar-today').textContent=single?'今天':'本周';
    for(const [id,dir] of [['calendar-prev','上一'],['calendar-next','下一']]){
      $(id).title=dir+(single?'天':'周');
      $(id).setAttribute('aria-label',$(id).title);
    }
    days.setAttribute('aria-label',single?'单日预约时间表':'一周预约时间表');
    if (!node) { cancelWeek();status.textContent = '暂无可查看的节点。'; return; }
    status.textContent = '正在读取预约…';
    try {
      const local=previous?.node===node && previous.week?.monday===monday && previous.identity===identity;
      const week=local?previous.week:await fetchWeek(identity,node,reuse===true,entry);
      if (stamp !== generation) return;
      if (week.monday !== monday || week.node_id !== node || week.day_boundaries.length !== 8) throw Error();
      const all = week.day_boundaries.map(Date.parse);
      const bounds = single ? all.slice(dayIndex,dayIndex+2) : all;
      visibleWeek = {node, bounds, stamp, week, identity};
      $('calendar-create').disabled = !identity.reservation_booking?.create_nodes.includes(node);
      renderWeek(week, bounds, stamp, viewport, target);
    } catch {
      if (stamp === generation) status.textContent = '暂时无法读取预约，请刷新重试。';
    } finally {
      if(stamp===generation)pendingWeek=null;
    }
  }
  function todayIndex(){
    const today=window.arisCalendarRange(session().session.actor.timezone,'week')[1];
    const index=weekdays.findIndex((_,i)=>atDay(monday,i)===today);
    return index<0?0:index;
  }
  $('calendar-mode-day').addEventListener('click',()=>{
    if(dayIndex!==null || !monday)return;
    const remembered=weekdays.findIndex((_,i)=>atDay(monday,i)===lastDay);
    dayIndex=remembered<0?todayIndex():remembered;return load(true);
  });
  $('calendar-mode-week').addEventListener('click',()=>{
    if(dayIndex===null || !monday)return;
    dayIndex=null;dayPicker.value='';return load(true);
  });
  for (const [id, offset] of [['calendar-prev',-1],['calendar-next',1]]) {
    $(id).addEventListener('click', () => {
      if(!monday)return;
      if(dayIndex===null)monday=atDay(monday,offset*7);
      else{
        const next=dayIndex+offset;
        if(next<0 || next>6)monday=atDay(monday,offset*7);
        dayIndex=(next+7)%7;
      }
      return load(true);
    });
  }
  $('calendar-today').addEventListener('click', () => {
    monday = window.arisCalendarRange(session().session.actor.timezone,'week')[0];
    lastDay=null;if(dayIndex!==null)dayIndex=todayIndex();
    return load(false,true);
  });
  $('calendar-node').addEventListener('change',() => {preferredGpu = undefined; devicePicker.value=''; return load();});
  $('calendar-refresh').addEventListener('click',load);
  $('calendar-create').addEventListener('click', () => {
    const identity=session().session;
    if (!visibleWeek || visibleWeek.stamp!==generation || !identity?.reservation_history_available) return;
    const {node, bounds} = visibleWeek;
    if(node!==$('calendar-node').value || !identity.nodes.includes(node) ||
       !identity.reservation_booking?.create_nodes.includes(node))return;
    if(!bounds && monday!==window.arisCalendarRange(identity.actor.timezone,'week')[0])return;
    const selection = bounds && bookingWindow(node, bounds[0], bounds.at(-1));
    openBooking(bookingTarget(selection || {node}));
  });
  return {clear, configure, load, beginNavigation, cancelNavigation, focusNode, focusDevice, focusReservation, leave};
};
