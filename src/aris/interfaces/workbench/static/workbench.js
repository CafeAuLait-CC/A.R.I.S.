"use strict";
(() => {
  // Some zh-CN formats concatenate the offset and hour, e.g. GMT-704:56.
  window.arisClockLabel = function(timeZone,{year=true,seconds=true}={}){
    const formatter=new Intl.DateTimeFormat('zh-CN',{timeZone,month:'numeric',day:'numeric',
      ...(year?{year:'numeric'}:{}),hour:'2-digit',minute:'2-digit',hourCycle:'h23',
      ...(seconds?{second:'2-digit'}:{}),timeZoneName:'shortOffset'});
    return {format(value){
      const parts=formatter.formatToParts(new Date(value));
      const get=name=>parts.find(p=>p.type===name)?.value;
      const date=(year?['year','month','day']:['month','day']).map(get).join('/');
      const time=(seconds?['hour','minute','second']:['hour','minute']).map(get).join(':');
      return date+' '+time+' ('+get('timeZoneName')+')';
    }};
  };
  // datetime-local carries wall time only. Round-trip each plausible offset.
  window.arisZonedClock = function(timeZone) {
    const formatter=new Intl.DateTimeFormat('en-CA',{timeZone,year:'numeric',month:'2-digit',day:'2-digit',
      hour:'2-digit',minute:'2-digit',second:'2-digit',hourCycle:'h23'});
    function format(instant){
      const parts=Object.fromEntries(formatter.formatToParts(instant).map(part=>[part.type,part.value]));
      return parts.year+'-'+parts.month+'-'+parts.day+'T'+parts.hour+':'+parts.minute+':'+parts.second;
    }
    function candidates(value){
      const local=value.length===16?value+':00':value,wall=Date.parse(local+'Z');
      const choices=new Set();
      if(Number.isFinite(wall)){
        for(const sample of [wall-86400000,wall,wall+86400000]){
          const instant=wall-(Date.parse(format(sample)+'Z')-sample);
          if(Number.isFinite(instant) && format(instant)===local)choices.add(instant);
        }
      }
      return [...choices].sort((a,b)=>a-b);
    }
    function resolve(value,initial){
      const choices=candidates(value);
      if(initial && choices.includes(Math.floor(initial/1000)*1000))return new Date(initial);
      if(choices.length>1)throw Error('时钟回拨，这个时间会出现两次。请换一个时间。');
      if(!choices.length)throw Error('请选择该时区内有效的日期和时间。');
      return new Date(choices[0]);
    }
    function morning(monday=false){
      const day=new Date(format(Date.now()).slice(0,10)+'T09:00:00Z');
      day.setUTCDate(day.getUTCDate()+(monday?8-(day.getUTCDay() || 7):1));
      return day.toISOString().slice(0,19);
    }
    return {format,candidates,resolve,morning};
  };
  // Work in the plan's calendar, not the browser's timezone. Missing
  // wall times are skipped, repeated hours produce one occurrence per date.
  window.arisRecurrencePreview = function(zone,first,frequency,until){
    const clock=window.arisZonedClock(zone);
    const stamp=clock.format(first),date=stamp.slice(0,10),time=stamp.slice(10);
    const next=new Date(date+'T12:00Z');
    const weekend=()=>[0,6].includes(next.getUTCDay());
    const move=days=>next.setUTCDate(next.getUTCDate()+days);
    const day=()=>next.toISOString().slice(0,10);
    if(frequency==='weekdays' && weekend()){
      while(weekend())move(1);
      return {monday:day()+time,label:'工作日计划须从周一至周五开始。'};
    }
    if(until && until<date)return {label:'结束日期不能早于首次日期。'};
    const days=[];
    for(let i=0;i<15 && days.length<3;i++){
      const value=day();
      if(until && value>until)break;
      if((frequency!=='weekdays' || !weekend()) && clock.candidates(value+time).length){
        days.push(value.slice(5).replace('-','/')+' 周'+'日一二三四五六'[next.getUTCDay()]);
      }
      move(frequency==='weekly'?7:1);
    }
    return {label:(days.length===1?'仅执行一次 · ':'近期计划 · ')+days.join('、')+' · '+time.slice(1,time.endsWith(':00')?6:9)};
  };
  window.arisCalendarRange = function (timezone, preset) {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: timezone, year: 'numeric', month: '2-digit', day: '2-digit',
    }).formatToParts(new Date());
    const date = Object.fromEntries(parts.map(part => [part.type, part.value]));
    const end = new Date(`${date.year}-${date.month}-${date.day}T12:00:00Z`);
    const start = new Date(end);
    if (preset === 'seven') {
      start.setUTCDate(start.getUTCDate() - 7);
      end.setUTCDate(end.getUTCDate() - 1);
    } else {
      start.setUTCDate(start.getUTCDate() - (start.getUTCDay() + 6) % 7);
      if(preset==='previous_week'){end.setTime(start.getTime());end.setUTCDate(end.getUTCDate()-1);start.setUTCDate(start.getUTCDate()-7);}
    }
    return [start.toISOString().slice(0, 10), end.toISOString().slice(0, 10)];
  };
  // Inclusive calendar dates, exclusive end instant. Never add 24 hours to a local midnight.
  window.arisCalendarWindow = function(zone,from,to){
    const noon=day=>new Date(day+'T12:00:00Z');
    const valid=day=>/^\d{4}-\d\d-\d\d$/.test(day) && noon(day).toJSON()?.slice(0,10)===day;
    if(!valid(from) || !valid(to) || from>to || to>='9999-12-31')throw Error('请选择有效的起止日期。');
    const clock=window.arisZonedClock(zone);
    function boundary(day){
      const matches=clock.candidates(day+'T00:00');
      if(matches.length)return matches[0];
      // Some time zones move forward at midnight. Find the first existing instant.
      const mid=noon(day).getTime();
      let low=mid-36*3600000,high=mid+24*3600000;
      while(high-low>1000){
        const t=Math.floor((low+high)/2000)*1000;
        if(clock.format(t).slice(0,10)<day)low=t;else high=t;
      }
      return high;
    }
    const next=noon(to);
    next.setUTCDate(next.getUTCDate()+1);
    const start=boundary(from),end=boundary(next.toISOString().slice(0,10));
    if(!(end>start))throw Error('所选日期在此时区不存在。');
    return {start_at:new Date(start).toISOString(),end_at:new Date(end).toISOString()};
  };
  // Offer only recent, complete calendar days, within the detail retention horizon.
  window.arisRecentDayLink = function(access,facts,zone){
    const {node_id:node,day,timezone}=facts || {};
    if(!zone || zone!==timezone || facts.report?.timezone && facts.report.timezone!==zone ||
       facts.source!=='calendar_day' || facts.state!=='saved' || !facts.report ||
       !access?.nodes?.some(row=>row.node_id===node && row.mine) ||
       !/^\d{4}-\d\d-\d\d$/.test(day) || new Date(day+'T00:00:00Z').toJSON()?.slice(0,10)!==day ||
       day<window.arisCalendarRange(zone,'previous_week')[0] || day>=window.arisCalendarRange(zone,'week')[1])return null;
    const link=document.createElement('a');
    link.textContent='查看当天使用明细';
    link.title='按当前可查的个人使用记录打开，可能与保存日报时不同';
    link.href='/internal/usage/ui#records?node='+encodeURIComponent(node)+'&period=day&day='+day+'&zone='+encodeURIComponent(zone);
    return link;
  };
  // Resolve dates in the report's calendar, independent of browser time zone.
  window.arisReportLink = function(access,facts,scope='mine') {
    if(!access?.weekly_reports_available || !access.daily_weekly_reports_available ||
       !['mine','node'].includes(scope) || !access.nodes?.some(row=>row.node_id===facts?.node_id && row[scope]) ||
       facts.state!=='saved' || !facts.report)return null;
    const {day,node_id:node}=facts;
    if(day && facts.source!=='saved_weekly_report')return null;
    const target=day || facts.week;
    if(!/^\d{4}-\d\d-\d\d$/.test(target))return null;
    const date=new Date(target+'T00:00:00Z');
    if(date.toJSON()?.slice(0,10)!==target || (!day && date.getUTCDay()!==1))return null;
    date.setUTCDate(date.getUTCDate()-(date.getUTCDay()+6)%7);
    const week=date.toISOString().slice(0,10);
    const link=document.createElement('a');
    link.textContent=day?'在周报中查看当天用量':scope==='node'?'查看该周节点报告':'查看该周个人报告';
    link.href='/internal/usage/ui#weekly?node='+encodeURIComponent(node)+'&scope='+scope+'&week='+week+(day?'&day='+day:'');
    return link;
  };
  const $ = id => document.getElementById(id);
  const top = $('workbench-top');
  if (!top) return;

  const rail = $('workbench-rail');
  const menu = $('workbench-menu');
  const account = $('account');
  const links = document.querySelectorAll('#workbench-nav [data-view]');

  const phone = window.matchMedia?.('(max-width: 625px)');
  let compact = false;
  function showMenu(open) {
    const drawer = Boolean(phone?.matches);
    const expanded = drawer ? open : !compact;
    menu.title = expanded ? '收起主导航' : '展开主导航';
    menu.setAttribute('aria-label', menu.title);
    menu.setAttribute('aria-expanded', String(expanded));
    rail.classList.toggle('is-open', drawer && open);
    rail.classList.toggle('compact-nav', !drawer && compact);
    for (const link of links) link.title = expanded || drawer ? '' : link.textContent.trim();
  }
  phone?.addEventListener('change', () => showMenu(false));
  menu.addEventListener('click', () => {
    if (phone?.matches) {
      showMenu(!rail.classList.contains('is-open'));
      return;
    }
    const chat = $('chat-scroll');
    const atEnd = chat?.clientHeight && chat.scrollHeight - chat.scrollTop - chat.clientHeight < 32;
    compact = !compact;
    showMenu(false);
    if (atEnd) chat.scrollTop = chat.scrollHeight;
  });
  document.addEventListener('pointerdown', event => {
    if (rail.classList.contains('is-open') && !rail.contains(event.target) && !menu.contains(event.target)) showMenu(false);
  });
  $('workbench-nav').addEventListener('click', event => {
    if (event.target.closest('a') && rail.classList.contains('is-open')) {
      showMenu(false);
      menu.focus();
    }
  });
  account.addEventListener('click', event => {
    if (event.target.closest('a')) account.open = false;
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape') return;
    if (rail.classList.contains('is-open')) {
      showMenu(false);
      menu.focus();
    } else if (account.open) {
      account.open = false;
      account.querySelector('summary').focus();
    }
  });

  window.arisWorkbench = {
    session(actor) {
      if (!actor) compact = false;
      showMenu(false);
      account.open = false;
      rail.hidden = top.hidden = !actor;
      $('workbench-admin').hidden = actor?.role !== 'admin';
      this.policy(false);
      $('actor-name').textContent = actor?.display_name || '';
      $('actor-role').textContent = actor ? (actor.role === 'admin' ? 'Admin' : 'Member') : '';
      const names = (actor?.display_name || 'A').trim().split(/\s+/).slice(0, 2);
      $('actor-avatar').textContent = names.map(name => Array.from(name)[0]).join('').toUpperCase();
      $('workbench-timezone').textContent = actor?.timezone === 'America/Vancouver' ? '温哥华时间' : actor?.timezone || '';
      if (!actor) {this.usage(null);this.extensions(false);}
    },
    policy(available) {
      $('policy-tab').hidden = !available;
      $('workbench-management').hidden = $('workbench-admin').hidden && !available;
    },
    models(available) {$('models-nav').hidden=!available;},
    extensions(available) {$('extensions-nav').hidden=!available;},
    pending(loading) {
      $('workbench-progress').hidden=!loading;
      if(loading)$('workbench-error').hidden=true;
    },
    error(message) {
      $('workbench-error').textContent=message;
      $('workbench-error').hidden=!message;
    },
    usage(access) {
      $('archive-nav').hidden = !access?.activity_preview_nodes.length;
    },
    view(view) {
      for (const link of links) {
        if (link.dataset.view === view) {
          link.setAttribute('aria-current', 'page');
          $('workbench-group').textContent = link.dataset.group;
          $('workbench-title').textContent = link.textContent.trim();
        } else {
          link.removeAttribute('aria-current');
        }
      }
    },
  };
})();
