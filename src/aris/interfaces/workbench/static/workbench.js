"use strict";
(() => {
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
      $('actor-name').textContent = actor?.display_name || '';
      $('actor-role').textContent = actor ? (actor.role === 'admin' ? 'Admin' : 'Member') : '';
      const names = (actor?.display_name || 'A').trim().split(/\s+/).slice(0, 2);
      $('actor-avatar').textContent = names.map(name => Array.from(name)[0]).join('').toUpperCase();
      $('workbench-timezone').textContent = actor?.timezone === 'America/Vancouver' ? '温哥华时间' : actor?.timezone || '';
      if (!actor) {this.usage(null);this.policy(false);this.extensions(false);}
    },
    policy(available) {$('workbench-policy').hidden=!available;},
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
