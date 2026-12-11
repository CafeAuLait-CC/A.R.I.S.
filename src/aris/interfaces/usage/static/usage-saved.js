"use strict";
window.createSavedUsage = function ({el, request, lock, message, isBusy, selection, timezone, plansAvailable=()=>false, summariesAvailable=()=>false}) {
  let active = false, cursor = null, chosen = null, selectedQuery = null, chosenRead = null, version = 0;
  const names = {complete:'完整', partial:'部分覆盖', unknown:'未知'};
  const states = {recorded:'已记录', observed_idle:'空闲', unknown:'未知', uncovered:'未覆盖'};
  const hours = value => (value / 3600000000).toLocaleString('zh-CN',{maximumFractionDigits:3});
  const duration = value => value >= 3600000000 ? `${hours(value)} 小时` : value >= 60000000 ? `${(value / 60000000).toLocaleString('zh-CN',{maximumFractionDigits:2})} 分钟` : `${(value / 1000000).toLocaleString('zh-CN',{maximumFractionDigits:3})} 秒`;
  const node = (tag, value, className) => {const item=document.createElement(tag);item.textContent=value;if(className)item.className=className;return item;};
  function format(value) {return new Intl.DateTimeFormat('zh-CN',{timeZone:timezone(),month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).format(new Date(value));}
  function badge(status) {return node('span',names[status],`coverage-badge ${status}`);}
  function reset() {clearSummary();version++;cursor=null;chosen=null;chosenRead=null;selectedQuery=null;el('saved-list').replaceChildren();el('saved-cells').replaceChildren();el('saved-timeline').replaceChildren();el('saved-plan-list').replaceChildren();el('saved-plans').hidden=true;el('saved-detail').hidden=true;el('saved-more').hidden=true;el('saved-empty').hidden=true;}
  function clearSummary(){el('saved-summary-detail').hidden=true;el('saved-summary-rows').replaceChildren();for(const id of ['saved-summary-title','saved-summary-period','saved-summary-usage','saved-summary-session','saved-summary-total','saved-summary-gaps','saved-summary-status'])el(id).textContent='';}
  function dayChoices(day,input) {
    const group=node('span','','daily-day-actions');group.append(node('span',day.day.slice(5).replace('-','/'),'muted'));
    for(const [source,available,label] of [['intervals',day.storage?.intervals_available,'明细'],['daily_summary',day.storage?.daily_summary_available,'汇总']])if(available){const button=node('button',label,'secondary');button.type='button';button.title=day.day+' · '+(source==='intervals'?'逐时段明细':'日汇总');button.addEventListener('click',()=>open({id:day.snapshot_id,source},input));group.append(button);}
    if(group.children.length===1)group.append(node('span','不可用','muted'));
    return group;
  }
  function reportDays(card, days, input) {
    if(!days?.length)return;
    const holder=node('div','','daily-plan-days');
    for(const day of days) {
      if(summariesAvailable() && day.storage){holder.append(dayChoices(day,input));continue;}
      const available=day.storage?.intervals_available!==false;
      const item=node(available?'button':'span',`${day.day.slice(5).replace('-','/')} ${available?'日报':'明细不可用'}`,available?'secondary':'muted');
      item.title=`${day.day} · ${names[day.coverage]} · ${available?'逐时段明细可查看':'逐时段明细不可用'}`;
      if(available){item.type='button';item.addEventListener('click',()=>open({id:day.snapshot_id},input));}
      holder.append(item);
    }
    card.append(holder);
    if(days.every(day=>day.storage)) {
      const summaries=days.filter(day=>day.storage.daily_summary_available).length, intervals=days.filter(day=>day.storage.intervals_available).length;
      card.append(node('p',`周汇总已保存 · ${summaries} / ${days.length} 天日汇总 · ${intervals} / ${days.length} 天逐时段明细`,'muted'));
      if(intervals<days.length)card.append(node('p','部分日期的逐时段明细不可用；周报汇总和下载仍可使用。','muted'));
    }
  }
  function plans(page, input) {
    const stateNames={scheduled:'尚未到期',pending:'等待生成',delayed:'生成延迟'};
    const stamp=(value,zone)=>new Intl.DateTimeFormat('zh-CN',{timeZone:zone,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value));
    const cards=page.items.map(item=>{
      const card=node('article','','weekly-plan-card'),head=node('div','','weekly-plan-head');
      const daily=item.daily;
      const state=daily && daily.state!=='days_saved' ? daily.state : item.state;
      const label=daily?.state==='days_saved' ? '日报已齐备' : stateNames[state];
      head.append(node('h3',`${item.node_id} · ${daily ? '日报与周报':'每周统计'}`),node('span',label,`coverage-badge ${state==='delayed'?'issue':state==='pending'?'waiting':''}`));
      card.append(head);
      if(daily) {
        card.append(node('p',`${item.next_week} 起的日报 · 已保存 ${daily.days.filter(day=>day.saved).length} / ${daily.days.length} 天`));
        const days=node('div','','daily-plan-days');
        for(const day of daily.days) {
          if(day.saved && summariesAvailable() && day.storage){days.append(dayChoices(day,input));continue;}
          const date=day.day.slice(5).replace('-','/');
          const due=new Date(day.scheduled_for)<=new Date(page.read_at);
          const dayLabel=day.saved ? `${date} 已保存` : `${date} ${due ? '待生成':'未到期'}`;
          const available=day.saved && day.storage?.intervals_available!==false;
          const entry=node(available?'button':'span',day.saved && !available ? `${date} 汇总已保存 · 明细不可用`:dayLabel,available?'secondary':'muted');
          if(available) {
            entry.type='button';
            entry.addEventListener('click',()=>open({id:day.snapshot_id},input));
          }
          days.append(entry);
        }
        card.append(days);
        if(daily.next_day)card.append(node('p',`下一份日报 · ${daily.next_day} · ${stamp(daily.next_due_at,item.timezone)}`));
        if(daily.progress) {
          card.append(node('p',`整理进度 · ${daily.progress.completed_steps} / ${daily.progress.total_steps}`,'weekly-plan-counts'));
          if(daily.progress.last_step_at)card.append(node('p',`最近进展 · ${stamp(daily.progress.last_step_at,item.timezone)}`,'muted'));
        }
      }
      card.append(node('p',`下一统计周 · ${item.next_week}`),node('p',`周报生成 · ${stamp(item.next_due_at,item.timezone)}`));
      if(item.last_result)card.append(node('p',`最近保存 · ${item.last_result.week} · ${names[item.last_result.coverage]}`));
      else card.append(node('p','尚未保存周期结果','muted'));
      card.append(node('small',item.timezone));
      if(item.last_result?.report_id) {
        reportDays(card,item.last_result.days,input);
        const actions=node('div','','export-actions');
        const query={node_id:item.node_id,mode:input.mode,id:item.last_result.report_id,source:'daily_rollups'};
        for(const [label,route,extension] of [['导出周报','report','html'],['周报 CSV','csv','csv']]){
          const button=node('button',label,'secondary');button.type='button';
          button.addEventListener('click',()=>downloadFile(`weekly/${route}`,query,`aris-weekly-usage-${item.last_result.week}.${extension}`,extension));
          actions.append(button);
        }
        card.append(actions);
      }
      return card;
    });
    for(const item of page.historical_results || []) {
      const card=node('article','','weekly-plan-card'),head=node('div','','weekly-plan-head');
      head.append(node('h3',`${item.node_id} · 历史周报`),badge(item.coverage));
      card.append(head,node('p',`${item.week} 当周 · ${item.timezone}`),node('p',`保存于 ${stamp(item.saved_at,item.timezone)}`,'muted'));
      reportDays(card,item.days,input);
      const actions=node('div','','export-actions');
      const query={node_id:item.node_id,mode:input.mode,id:item.report_id,source:'daily_rollups'};
      for(const [label,route,extension] of [['导出周报','report','html'],['周报 CSV','csv','csv']]) {
        const button=node('button',label,'secondary');button.type='button';
        button.addEventListener('click',()=>downloadFile(`weekly/${route}`,query,`aris-weekly-usage-${item.week}.${extension}`,extension));
        actions.append(button);
      }
      card.append(actions);cards.push(card);
    }
    el('saved-plan-list').replaceChildren(...cards);el('saved-plans').hidden=false;
    el('saved-plan-note').textContent=cards.length ? `${page.items.some(item=>item.daily) ? '点击可用的日期查看逐时段明细。':''}日期筛选仅影响下方快照列表。` : '当前节点和视图没有已登记的自动统计计划。';
  }
  function detail(result) {
    clearSummary();
    const view=result.view;const gpuLabel=id=>Object.hasOwn(result.gpu_indices||{},id)?`GPU ${result.gpu_indices[id]}`:id;
    el('saved-detail').hidden=false;
    el('saved-detail').dataset.scope=view.detail_scope;
    el('saved-title').textContent=`${view.query.node_id} · ${view.detail_scope==='mine' ? '我的统计':'节点统计'}`;
    el('saved-period').textContent=`${format(view.query.start_at)} 至 ${format(view.query.end_at)} · ${timezone()}`;
    el('saved-status').textContent=names[view.coverage];el('saved-status').className=`coverage-badge ${view.coverage}`;
    el('saved-recorded').textContent=hours(view.recorded_microseconds)+' GPU 小时';
    el('saved-verified').textContent=hours(view.verified_usage_microseconds);
    el('saved-total').textContent=view.total_usage_microseconds===null?'未知':hours(view.total_usage_microseconds)+' GPU 小时';
    el('saved-total-unknown').hidden=view.total_usage_microseconds!==null;
    el('saved-coverage').open=view.detail_scope==='node';
    el('saved-quality').textContent=`节点采样已覆盖 ${duration(view.covered_gpu_microseconds)} · 未知 ${duration(view.unknown_gpu_microseconds)} · 未覆盖 ${duration(view.uncovered_gpu_microseconds)}`;
    el('saved-generated').textContent=`生成于 ${format(view.created_at)}`;
    el('saved-interval-title').textContent=view.detail_scope==='mine' ? '本人的已验证区间':'GPU 时间区间';
    const rows=view.cells.map(cell=>{
      const tr=document.createElement('tr');const owner=cell.owner_id ? ` · ${result.labels[cell.owner_id] || 'Unknown'}`:'';
      tr.append(node('td',gpuLabel(cell.gpu_uuid)),node('td',`${states[cell.state]}${owner}`,'saved-state'),node('td',format(cell.start_at)),node('td',format(cell.end_at)),node('td',duration((new Date(cell.end_at)-new Date(cell.start_at))*1000),'number'));
      return tr;
    });
    if(!rows.length){const tr=document.createElement('tr'),td=node('td',view.detail_scope==='mine' ? '这份快照中没有本人的已验证区间。':'这份快照中没有可展示的区间。','saved-empty-row');td.colSpan=5;tr.append(td);rows.push(tr);}
    el('saved-cells').replaceChildren(...rows);
    const grouped=new Map();for(const cell of view.cells){if(!grouped.has(cell.gpu_uuid))grouped.set(cell.gpu_uuid,[]);grouped.get(cell.gpu_uuid).push(cell);}
    const ns='http://www.w3.org/2000/svg',first=new Date(view.query.start_at).getTime(),span=new Date(view.query.end_at)-first;
    el('saved-timeline').replaceChildren(...[...grouped].map(([gpu,cells])=>{
      const row=node('div','','saved-gpu'),track=node('div','','saved-track'),svg=document.createElementNS(ns,'svg');
      svg.setAttribute('viewBox','0 0 1000 13');svg.setAttribute('preserveAspectRatio','none');svg.setAttribute('role','img');svg.setAttribute('aria-label',`${gpuLabel(gpu)} ${view.detail_scope==='mine' ? '本人使用':'采样状态'}时间线`);
      for(const cell of cells){const rect=document.createElementNS(ns,'rect');rect.setAttribute('x',String((new Date(cell.start_at)-first)/span*1000));rect.setAttribute('width',String((new Date(cell.end_at)-new Date(cell.start_at))/span*1000));rect.setAttribute('height','13');rect.setAttribute('class',`saved-fill-${cell.state}`);const title=document.createElementNS(ns,'title');title.textContent=`${states[cell.state]} · ${format(cell.start_at)}–${format(cell.end_at)}`;rect.append(title);svg.append(rect);}
      track.append(svg);const display=gpuLabel(gpu),gpuName=node('span',display.length>18 ? `${display.slice(0,6)}…${display.slice(-6)}`:display);gpuName.title=display;row.append(gpuName,track);return row;
    }));
    el('saved-scope-note').textContent=`${view.projection==='personal_from_node' ? '从节点统计中整理本人的用量和区间；完整性按节点采样证据评估。':view.detail_scope==='mine' ? '本人视图展示自己的已验证区间；完整性按节点采样证据评估。':'状态区间按归档采样和驻留计时方法整理。'} 这是保存时的统计结果，生成后不会自动更新。`;
  }
  function summaryDetail(result) {
    const view=result.summary, amount=value=>value===null?'尚未评估':hours(value);
    el('saved-detail').hidden=true;el('saved-empty').hidden=true;el('saved-summary-detail').hidden=false;
    el('saved-summary-detail').dataset.scope=view.scope;
    el('saved-summary-heading').textContent=view.scope==='mine'?'按 GPU 合计':'按 GPU 与用户合计';
    el('saved-summary-title').textContent=view.query.node_id+' · '+(view.scope==='mine'?'我的日汇总':'节点日汇总');
    const stamp=new Intl.DateTimeFormat('zh-CN',{timeZone:view.query.timezone,dateStyle:'short',timeStyle:'medium'});el('saved-summary-period').textContent=stamp.format(new Date(view.query.start_at))+' – '+stamp.format(new Date(view.query.end_at))+' · '+view.query.timezone;
    el('saved-summary-status').textContent=names[view.coverage];el('saved-summary-status').className='coverage-badge '+view.coverage;
    el('saved-summary-usage').textContent=hours(view.verified_usage_microseconds);el('saved-summary-session').textContent=view.verified_session_microseconds===null?'尚未评估':hours(view.verified_session_microseconds)+' GPU 小时';
    el('saved-summary-total').textContent=view.total_usage_microseconds===null?'未知':hours(view.total_usage_microseconds)+' GPU 小时';
    el('saved-summary-unknown').hidden=view.total_usage_microseconds!==null;
    el('saved-summary-coverage').open=view.scope==='node';
    el('saved-summary-gaps').textContent='核实短空档 '+amount(view.verified_retained_gap_microseconds)+(view.session_evidence_state==='not_assessed'?'':' GPU 小时')+(view.session_evidence_state==='partial'?' · 部分短空档仍待核实。':'');
    const rows=view.durations.map(value=>{const row=node('tr',''),gpu=Object.hasOwn(result.gpu_indices,value.gpu_uuid)?'GPU '+result.gpu_indices[value.gpu_uuid]:'GPU ?';row.append(node('td',gpu),node('td',result.labels[value.owner_id] || 'Unknown'),node('td',hours(value.microseconds),'number'));return row;});
    if(!rows.length){const row=node('tr',''),cell=node('td','这份日汇总没有已核实的使用。','muted');cell.colSpan=3;row.append(cell);rows.push(row);}el('saved-summary-rows').replaceChildren(...rows);
  }
  async function openItem(item, input, ticket) {
    const query={node_id:input.node_id,mode:input.mode,id:item.id,source:item.source || 'intervals'};
    const result=await (await request('snapshots/read',query)).json();if(ticket!==version)return;
    chosen=item.id;chosenRead=query;query.source==='daily_summary'?summaryDetail(result):detail(result);
    for(const button of el('saved-list').querySelectorAll('button'))button.setAttribute('aria-current',String(button.dataset.snapshot===chosen));
  }
  async function open(item, input) {if(isBusy())return;const ticket=version;lock(true);message('正在读取统计快照…');try{await openItem(item,input,ticket);if(ticket===version)message('');}catch(error){if(ticket===version){el('saved-detail').hidden=true;clearSummary();chosenRead=null;message(error.message,true);}}finally{if(ticket===version)lock(false);}}
  async function load(more=false) {
    if(isBusy())return;lock(true);message('正在读取统计快照…');
    const input=more && selectedQuery ? {...selectedQuery,before:cursor}:{...selection(),limit:16,...(plansAvailable()?{include_plans:true}:{})};
    if(!more)reset();const ticket=version;
    try{
      const response=await (await request('snapshots/query',input)).json();if(ticket!==version)return;const result=input.include_plans?response.snapshots:response;if(input.include_plans)plans(response.plans,input);selectedQuery=input;cursor=result.next_cursor;
      const cards=result.items.map(item=>{const li=document.createElement('li'),button=node('button','');button.type='button';button.dataset.snapshot=item.id;button.setAttribute('aria-current',String(chosen===item.id));const days=(new Date(item.end_at)-new Date(item.start_at))/86400000;const grain=days>6.9 && days<7.1?'整周快照':days>.95 && days<1.05?'日明细':'区间快照';button.append(node('strong',`${format(item.start_at)} – ${format(item.end_at)}`),node('small',grain,'snapshot-grain'),badge(item.coverage),node('small',`保存于 ${format(item.created_at)}`));button.addEventListener('click',()=>open(item,input));li.append(button);return li;});
      el('saved-list').append(...cards);el('saved-more').hidden=!cursor;el('saved-empty').hidden=el('saved-list').children.length!==0;
      if(!more && result.items.length)await openItem(result.items[0],input,ticket);
      if(ticket===version)message('');
    }catch(error){if(ticket===version)message(error.message,true);}finally{if(ticket===version)lock(false);}
  }
  async function downloadFile(path,input,filename,extension){
    if(isBusy())return;const ticket=version;lock(true);message('正在准备下载…');
    try{const blob=await (await request(path,input,extension==='html'?'text/html':'text/csv')).blob();if(ticket!==version)return;const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=filename;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message('已导出。');}catch(error){if(ticket===version)message(error.message,true);}finally{if(ticket===version)lock(false);}
  }
  function download(extension){
    if(chosenRead)return downloadFile('snapshots/read',{...chosenRead},`${chosenRead.source==='daily_summary'?'aris-daily-usage':'aris-saved-usage'}.${extension}`,extension);
  }
  el('saved-summary-report').addEventListener('click',()=>download('html'));el('saved-summary-csv').addEventListener('click',()=>download('csv'));
  el('saved-more').addEventListener('click',()=>load(true));
  el('saved-report').addEventListener('click',()=>download('html'));el('saved-csv').addEventListener('click',()=>download('csv'));
  return {get active(){return active;},set active(value){active=value;},load,reset,openDay:open};
};
