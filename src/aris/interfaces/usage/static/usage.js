"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const embedded = Boolean($('usage-module'));
  let portalActor = null, correctionNodes = [], navigate = null, expired = null;
  let csrf = '', token = '', session = null, current = null, selection = null;
  let busy = false, epoch = 0, drillParent = null, activeTab = null, staging = false;
  let pendingMessage = null, preparedForm = null;
  let needsActivity=false;
  function cancelActivity(){
    if(embedded && activity.active && activity.cancel())needsActivity=true;
  }
  let detailRequest=null, needsDetails=false;
  let weeklyRequest=null, needsWeekly=false, beforeReview=null;
  function weeklyPending(value){
    $('weekly-results').inert=value;
    $('weekly-results').setAttribute('aria-busy',String(value));
    $('query').disabled=value;
  }
  function cancelWeekly(){
    if(!weeklyRequest)return;
    weeklyRequest.abort();
    weeklyRequest=null;
    weekly.reset();
    needsWeekly=true;
    weeklyPending(false);
    message('');
  }
  let replacePeriod=null;
  function syncRecords(){
    if(!replacePeriod || !embedded || staging || activeTab!=='records')return;
    const node=$('node').value,day=$('start').value,range=$('range').value;
    const allowed=$('mode').value==='mine' && session.nodes.some(row=>row.node_id===node && row.mine);
    const today=detailRange('today')[0];
    let params=null;
    if(allowed && range==='week' && day===detailRange('week')[0] && $('end').value===today){
      params={node,period:'week'};
    }else if(allowed && day===$('end').value && day>=detailRange('previous_week')[0] && day<=today){
      params=day===today?{node,period:'today'}:{node,period:'day',day,zone:session.actor.timezone};
    }
    replacePeriod(params?'records?'+new URLSearchParams(params):'records');
  }
  function syncWeek(day=null){
    if(!replacePeriod || beforeReview)return;
    const week=shiftReportPeriod(0),node=$('node').value,scope=$('mode').value;
    const allowed=['mine','node'].includes(scope) && session.nodes.some(n=>n.node_id===node && n[scope]);
    replacePeriod(week && allowed?'weekly?'+new URLSearchParams({node,scope,week:week.start,...(day && day>=week.start && day<=week.end?{day}:{})}):'weekly');
  }
  async function autoWeekly(updateAddress=true,day=null){
    if(!embedded || !weekly.active || busy || staging || !session)return;
    cancelWeekly();
    if(updateAddress)syncWeek();
    const controller=new AbortController();
    weeklyRequest=controller;
    needsWeekly=false;
    weeklyPending(true);
    try{
      await weekly.load(false,null,true,day);
    }finally{
      if(weeklyRequest===controller){
        weeklyRequest=null;
        weeklyPending(false);
      }
    }
  }
  function cancelDetails(){
    if(!detailRequest)return;
    detailRequest.abort();
    detailRequest=null;
    needsDetails=true;
    $('query').disabled=false;
    message('');
  }
  const views = new Map(), waiting = [];
  const text = (tag, value, className) => {const node = document.createElement(tag); node.textContent = value; if(className) node.className = className; return node;};
  const hours = value => (value / 3600000000).toLocaleString("zh-CN", {maximumFractionDigits:3});
  const duration = value => {const seconds = value / 1000000; return seconds >= 3600 ? `${hours(value)} 小时` : seconds >= 60 ? `${(seconds/60).toLocaleString("zh-CN",{maximumFractionDigits:2})} 分钟` : `${seconds.toLocaleString("zh-CN",{maximumFractionDigits:3})} 秒`;};
  function message(value, error = false, alternate = null) {
    if(staging){pendingMessage=error?[value,error,alternate]:null;return;}
    const view=views.get(activeTab);
    if(view && (error || !value))view.message=error?[value,error,alternate]:null;
    $('message').replaceChildren();
    $('message').textContent = value; $('message').hidden = !value; $('message').classList.toggle('error', error);
    if(alternate && embedded && activeTab==='monthly' && session?.weekly_reports_available && session.daily_weekly_reports_available){
      const links=monthly.weekLinks(alternate,session.nodes,detailRange('previous_week')[1]);
      if(links)$('message').append(links);
    }
  }
  function lock(value) {busy = value; ['usage-format','trend-back','query','export','previous','next','node','mode','range','start','end','owner','tab-records','tab-saved','saved-more','saved-report','saved-csv','saved-summary-report','saved-summary-csv','open-combined-weekly','tab-weekly','weekly-more','weekly-report','weekly-csv','combined-week-date','combined-week-query','combined-week-html','combined-week-csv','tab-monthly','usage-month','tab-group','group-report','group-csv','tab-activity'].forEach(id => $(id).disabled = value);group.setBusy(value);activity.setBusy(value);monthly.setBusy(value);if(!value)$('node').disabled=group.active;
    else if(embedded && activity.active && activity.reading)$('node').disabled=false;
     if(!value && current){$('previous').disabled = current.offset === 0; $('next').disabled = !current.has_more;}
    reportPeriodControls();releaseWaiters();
  }
  function releaseWaiters() {
    if(!busy && !staging)waiting.splice(0).forEach(resolve=>resolve());
  }
  async function request(path, body, accept="application/json", controller=null) {
    const pendingEpoch = epoch;
    const response = await fetch(`/internal/usage/${path}`, {method:'POST', cache:'no-store', credentials:embedded?'same-origin':'omit', headers:{Accept:accept,...(embedded?{'X-CSRF-Token':csrf}:{Authorization:`Bearer ${token}`}), ...(body ? {'Content-Type':'application/json'} : {})}, body:body ? JSON.stringify(body) : undefined, signal:controller ? AbortSignal.any([controller.signal,AbortSignal.timeout(12000)]) : AbortSignal.timeout(12000)});
    if(pendingEpoch !== epoch) throw new Error('连接已结束。');
    if(!response.ok) {
      if(response.status===403 && path.startsWith('monthly/') && response.headers?.get('content-type')?.includes('text/html')){
        const error=new Error('网站暂时无法访问每日汇总。');
        if(path==='monthly/query')error.monthBlocked=true;
        throw error;
      }
      if(embedded && response.status===401)expired();let code; try{code = (await response.json()).error.code;}catch{code = 'UNAVAILABLE';} const errors = {USAGE_DETAIL_EXPIRED:'这份逐时段明细已过保留期。日汇总和周报仍可查看或下载。',NOT_FOUND:path==='snapshots/read'?(body?.source==='daily_summary'?'这份日汇总已不可用。已保存的周报汇总仍可查看或下载。':'这份逐时段明细已不可用。日汇总或周报汇总仍可从上方入口查看。'):'没有找到这份已保存的记录。',PERMISSION_DENIED:'没有相应的使用记录读取权限，或凭据已失效。', VALIDATION_ERROR:'请检查日期范围与查询条件。', USAGE_REPORT_TOO_LARGE:'查询范围过大，请缩短日期范围再试。', CONFLICT:'数据已更新，请重新查询。'}; throw new Error(errors[code] || '使用记录暂时不可用，请稍后重试。');}
    return response;
  }
  function detailRange(preset) {
    if(preset==='yesterday'){
      const yesterday=window.arisCalendarRange(session.actor.timezone,'seven')[1];
      return [yesterday,yesterday];
    }
    if(preset!=='today')return window.arisCalendarRange(session.actor.timezone,preset);
    const today=window.arisCalendarRange(session.actor.timezone,'week')[1];
    return [today,today];
  }
  function dates() {
    const preset=$('range').value;
    if(preset!=='custom'){
      const [start,end]=detailRange(preset);
      $('start').value=start;
      $('end').value=end;
    }
    dateFields();
  }
  function shiftReportPeriod(step){
    const day=activeTab==='records' && $('start').value===$('end').value &&
      ['today','yesterday','custom'].includes($('range').value);
    if(!session || !embedded || (!monthly.active && !weekly.active && !day))return null;
    const month=monthly.active;
    const base=month?$('usage-month').value+'-01':$('start').value;
    const date=new Date(base+'T00:00:00Z');
    if(!Number.isFinite(+date) || date.toISOString().slice(0,10)!==base)return null;
    const iso=()=>date.toISOString().slice(0,10);
    if(month){
      date.setUTCMonth(date.getUTCMonth()+step);
      return date.getUTCFullYear()>=1970 && date.getUTCFullYear()<=9998?{month:iso().slice(0,7)}:null;
    }
    if(day){
      date.setUTCDate(date.getUTCDate()+step);
      return date.getUTCFullYear()>=1970 && date.getUTCFullYear()<=9998?{start:iso(),end:iso()}:null;
    }
    if(date.getUTCDay()!==1)return null;
    date.setUTCDate(date.getUTCDate()+6);
    if(iso()!==$('end').value)return null;
    date.setUTCDate(date.getUTCDate()-6+step*7);
    if(date.getUTCFullYear()<1970 || date.getUTCFullYear()>9998)return null;
    const start=iso();
    date.setUTCDate(date.getUTCDate()+6);
    return {start,end:iso()};
  }
  function reportPeriodControls(){
    const group=$('report-period-actions');
    group.hidden=!shiftReportPeriod(0);
    if(group.hidden)return;
    const back=$('report-period-back'),forward=$('report-period-forward');
    const day=activeTab==='records';
    back.textContent=day?'‹ 前一天':monthly.active?'‹ 上个月':'‹ 前一周';
    forward.textContent=day?'后一天 ›':monthly.active?'下个月 ›':'后一周 ›';
    const today=window.arisCalendarRange(session.actor.timezone,'week')[1];
    const after=shiftReportPeriod(1);
    back.disabled=busy || !shiftReportPeriod(-1);
    forward.disabled=busy || !after || (after.month?after.month>today.slice(0,7):day?after.end>today:after.end>=today);
  }
  function moveReport(step){
    const next=shiftReportPeriod(step);
    if(!next || busy || staging || $(step>0?'report-period-forward':'report-period-back').disabled)return;
    if(activeTab==='records'){
      $('start').value=next.start;$('end').value=next.end;
      $('range').value=next.start===detailRange('today')[0]?'today':
        next.start===detailRange('yesterday')[0]?'yesterday':'custom';
      dateFields();
      return load(0,false,true);
    }
    if(next.month)$('usage-month').value=next.month;
    else {
      $('start').value=next.start;$('end').value=next.end;
      $('range').value=next.start===detailRange('previous_week')[0]?'previous_week':'custom';
    }
    dateFields();return embedded && weekly.active?autoWeekly():load();
  }
  $('report-period-back').addEventListener('click',()=>moveReport(-1));
  $('report-period-forward').addEventListener('click',()=>moveReport(1));
  function dateFields() {
    reportPeriodControls();
    $('range').closest('label').hidden=activity.active || monthly.active;
    $('usage-month-label').hidden=!monthly.active;
    $('timezone').textContent=monthly.active?'日期按已保存报告的时区划分':'时区 '+session.actor.timezone;
    for(const id of ['start','end'])$(id).closest('label').hidden=activity.active || monthly.active || (embedded && $('range').value!=='custom');
  }
  function modes() {
    const node=group.active ? {mine:session.nodes.some(item=>item.mine),node:session.nodes.some(item=>item.node)} : session.nodes.find(item=>item.node_id===$('node').value);
    if(!node)return;
    for(const option of $('mode').options)option.disabled=!node[option.value];
    if($('mode').selectedOptions[0]?.disabled)$('mode').value=node.mine?'mine':'node';
    $('owner-filter').hidden=activity.active || group.active || weekly.active || monthly.active || $('mode').value!=='node';
    $('node-filter').hidden=group.active;
    $('node').disabled=group.active || busy;
    $('tab-activity').hidden=(embedded ? portalActor?.role!=='admin' : $('mode').value!=='node') || !session.activity_preview_nodes.includes($('node').value);
    if(embedded)$('mode').closest('label').hidden=activity.active;
    dateFields();
  }
  const label = id => current.labels[id] || id;
  function clearDrill(){drillParent=null;$('trend-back').hidden=true;}
  function restoreForm(context,start,end,ownerName){
    $('node').value=context.node_id;$('mode').value=context.mode;modes();
    if(context.owner_id && ![...$('owner').options].some(option=>option.value===context.owner_id))$('owner').append(new Option(ownerName || context.owner_id,context.owner_id));
    $('owner').value=context.owner_id || '';$('range').value='custom';$('start').value=start;$('end').value=end;dateFields();
  }
  async function drillDay(day){
    if(busy || !current || !selection || saved.active || weekly.active || group.active || activity.active)return;
    const origin=structuredClone(selection),ownerName=origin.owner_id ? label(origin.owner_id):'';
    if(!drillParent)drillParent={selection:origin,week:current.chartWeek,offset:current.offset,start:current.report.days[0].date,end:current.report.days.at(-1).date,ownerName};
    $('trend-back').hidden=false;$('trend-back').textContent=`返回 ${drillParent.start} — ${drillParent.end}`;
    restoreForm(origin,day,day,ownerName);if(await load())$('trend-back').focus();
  }
  $('trend-back').addEventListener('click',async()=>{
    if(busy || !drillParent)return;const parent=drillParent,previous=selection,operation=epoch;
    restoreForm(parent.selection,parent.start,parent.end,parent.ownerName);selection=structuredClone(parent.selection);
    if(parent.week){$('range').value=parent.week.range;dateFields();}
    const restored=await load(parent.offset,true,false,parent.week);if(operation!==epoch)return;if(restored){clearDrill();syncRecords();$('query').focus();}else selection=previous;
  });
  function drawPersonalDay(report,rows){
    // Only draw complete sets. Omitted pages must never look like idle hours.
    const start=Date.parse(report.start_at),end=Date.parse(report.end_at);
    if(!(end>start) || current.has_more || current.offset!==0 || current.interval_count!==rows.length || !rows.length)return false;
    const lanes=new Map(),indices=current.gpu_indices || {};
    for(const row of rows){
      const from=Date.parse(row.start_at),to=Date.parse(row.end_at);
      const index=indices[row.gpu_uuid];
      if(!Number.isSafeInteger(index) || index<0 || !(start<=from && from<to && to<=end))return false;
      if(!lanes.has(index))lanes.set(index,{id:row.gpu_uuid,ranges:[]});
      const lane=lanes.get(index);
      if(lane.id!==row.gpu_uuid)return false;
      lane.ranges.push({from,to});
    }
    const time=new Intl.DateTimeFormat('zh-CN',{timeZone:report.timezone,hourCycle:'h23',hour:'2-digit',minute:'2-digit'});
    const ns='http://www.w3.org/2000/svg',chart=$('trend');
    const axis=text('div','','day-axis');
    const ticks=Array.from({length:5},(_,i)=>time.format(start+(end-start)*i/4));
    if(ticks[4]==='00:00' && ticks[0]==='00:00' && end-start>3600000)ticks[4]='24:00';
    axis.append(...ticks.map(t=>text('span',t)));
    chart.replaceChildren(axis);
    for(const index of [...lanes.keys()].sort((a,b)=>a-b)){
      const line=text('div','','day-lane'),track=document.createElementNS(ns,'svg');
      track.setAttribute('aria-hidden','true');
      line.append(text('strong','GPU '+index),track);
      for(const {from,to} of lanes.get(index).ranges){
        const bar=document.createElementNS(ns,'rect'),title=document.createElementNS(ns,'title');
        bar.setAttribute('x',100*(from-start)/(end-start)+'%');
        bar.setAttribute('width',100*(to-from)/(end-start)+'%');
        bar.setAttribute('height','100%');
        title.textContent='GPU '+index+' · '+time.format(from)+' – '+time.format(to);
        bar.append(title);track.append(bar);
      }
      chart.append(line);
    }
    chart.setAttribute('aria-label','各张 GPU 的使用时段，具体起止时间见下表');
    $('trend-title').textContent='使用时段';
    $('trend-unit').textContent=report.days[0].date;
    $('trend-note').textContent=rows.some(row=>row.interruption_count || row.gap_microseconds)
      ?'色条表示每条记录的起止范围，含短间隔。计入的时长见下表。':'';
    return true;
  }
  function drawRecordedWeek(report,week) {
    // Shift calendar dates only. The query and exports retain their original time window.
    const date=new Date(week.start+'T12:00:00Z');
    const recorded=new Map(report.days.map(day=>[day.date,day.recorded_microseconds]));
    const days=Array.from({length:7},()=>{
      const key=date.toISOString().slice(0,10);
      date.setUTCDate(date.getUTCDate()+1);
      const future=key>week.end, value=future?null:recorded.get(key);
      return {date:key,value,future,description:future?'尚未到来':value==null?'暂无数据':duration(value)+' · 查询当天记录'};
    });
    const {plot,label}=window.arisWeekPlot(days,(column,day)=>{
      column.addEventListener('click',()=>{
        if(current?.report===report && $('trend').contains(column))return drillDay(day.date);
      });
    });
    $('trend').replaceChildren(plot);
    $('trend').setAttribute('aria-label','每日已记录 GPU 用量');
    $('trend-title').textContent='每日用量 · GPU '+label;
    $('trend-note').textContent='选择日期，查看当天的使用记录';
  }
  function drawTrend(report) {
    const ns = 'http://www.w3.org/2000/svg'; const svg = document.createElementNS(ns,'svg'); const width=720, height=173, left=34, right=8, top=10, bottom=29, plot=height-top-bottom, maximum=Math.max(1,...report.days.map(day => day.recorded_microseconds/3600000000)); svg.setAttribute('viewBox',`0 0 ${width} ${height}`); svg.setAttribute('role','group');
    // Draw the interactive background first. Bars, grid and dates must pass
    // pointer events through to the full-day target, even on zero-use days.
    const hits=document.createElementNS(ns,'g'),plotLayer=document.createElementNS(ns,'g');
    plotLayer.setAttribute('pointer-events','none');
    svg.append(hits,plotLayer);
    function el(parent,type,attrs,content) {
      const item=document.createElementNS(ns,type);
      Object.entries(attrs).forEach(([key,val])=>item.setAttribute(key,String(val)));
      if(content !== undefined)item.textContent=content;
      parent.append(item);
      return item;
    }
    for(let step=0;step<=2;step++){
      const y=top+plot*(1-step/2);
      el(plotLayer,'line',{x1:left,x2:width-right,y1:y,y2:y,class:'chart-axis'});
      el(plotLayer,'text',{x:left-7,y:y+3,'text-anchor':'end',class:'chart-label'},(maximum*step/2).toLocaleString('zh-CN',{maximumFractionDigits:1}));
    }
    const slot=(width-left-right)/report.days.length, stride=Math.max(1,Math.ceil(report.days.length/8));
    report.days.forEach((day,index)=>{
      const x=left+index*slot,h=day.recorded_microseconds/3600000000/maximum*plot;
      const label=`${day.date} · ${duration(day.recorded_microseconds)}`;
      const hit=el(hits,'rect',{x,y:top,width:slot,height:height-top,tabindex:0,role:'button','aria-label':label+' · 重新查询当日记录',class:'trend-day-hit'});
      el(hit,'title',{},label);
      hit.addEventListener('click',()=>drillDay(day.date));
      hit.addEventListener('keydown',event=>{
        if(event.key==='Enter' || event.key===' '){event.preventDefault();drillDay(day.date);}
      });
      el(plotLayer,'rect',{x:x+slot*.18,y:top+plot-h,width:Math.max(.6,slot*.64),height:h,rx:Math.min(3,slot*.1),class:'chart-bar'});
      if(index%stride===0 || index===report.days.length-1){
        el(plotLayer,'text',{x:x+.5*slot,y:height-5,'text-anchor':'middle',class:'chart-label'},day.date.slice(5));
      }
    });
    $('trend').replaceChildren(svg); $('trend').setAttribute('aria-label',report.days.map(day=>`${day.date} ${duration(day.recorded_microseconds)}`).join('；')); $('trend-note').textContent=report.days.length > 31 ? '按日汇总，日期标签已简化显示。点击或用键盘选择某日，重新查询当天记录。' : '按所选时区的自然日汇总。点击或用键盘选择某日，重新查询当天记录。';
  }
  function render() {
    const report=current.report, continuous=current.presentation==='continuous', rows=continuous?current.intervals:report.rows, count=continuous?current.interval_count:report.segment_count; if(!staging)$('results').hidden=false; $('total').textContent=hours(report.recorded_microseconds); $('gpu-count').textContent=report.gpu_count;$('records-title').textContent=continuous?'连续使用记录':'逐段记录';
    const empty=count===0 && report.recorded_microseconds===0;
    const week=current.chartWeek, single=!week && report.days.length===1;
    const personal=selection.mode==='mine';
    const timeline=single && personal && continuous && !empty && drawPersonalDay(report,rows);
    const panel=$('trend').closest('section');
    panel.hidden=!week && (empty || (single && !timeline));
    panel.classList.toggle('record-week',Boolean(week));
    $('trend-unit').hidden=Boolean(week);
    panel.classList.toggle('day-timeline',Boolean(timeline));
    $('daily-charts').hidden=!week && (empty || (panel.hidden && personal));
    $('record-table').hidden=count===0;
    $('record-pages').hidden=!current.has_more && current.offset===0;
    if(!timeline){
      $('trend-title').textContent='每日用量';
      $('trend-unit').textContent='GPU 小时';
      if(panel.hidden){
        $('trend').replaceChildren();$('trend').removeAttribute('aria-label');$('trend-note').textContent='';
      }else if(week)drawRecordedWeek(report,week);
      else drawTrend(report);
    }
    $('results').dataset.scope=selection.mode;
    $('owner-summary').closest('section').hidden=selection.mode==='mine';
    const occupancy=current.session_occupancy;
    $('session-summary').hidden=!occupancy;$('record-duration-label').textContent=occupancy?'会话占用时长':'已记录时长';
    if(occupancy)$('session-summary').textContent=`会话占用 ${occupancy.session_microseconds===null?'尚未完全核实':duration(occupancy.session_microseconds)} · 已核实短空档 ${duration(occupancy.retained_microseconds)}${occupancy.unverified_microseconds?` · 待核实 ${duration(occupancy.unverified_microseconds)}`:''}。`;
    const owners=report.owners.map(owner=>{const row=text('div','', 'owner-row');row.append(text('span',label(owner.owner_id),'owner-name'),text('span',hours(owner.recorded_microseconds),'owner-value'));const ns='http://www.w3.org/2000/svg', track=document.createElementNS(ns,'svg');track.setAttribute('viewBox','0 0 100 5');track.setAttribute('preserveAspectRatio','none');track.classList.add('owner-track');const bar=document.createElementNS(ns,'rect');bar.setAttribute('width',String(owner.recorded_microseconds / Math.max(1,report.recorded_microseconds)*100));bar.setAttribute('height','5');bar.classList.add('owner-fill');track.append(bar);row.append(track);return row;}); $('owner-summary').replaceChildren(...(owners.length ? owners : [text('p','暂无已记录用量','muted')]));
    const formatter=new Intl.DateTimeFormat('zh-CN',{timeZone:report.timezone,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
    $('records').replaceChildren(...rows.map(row=>{const tr=document.createElement('tr'), gpu=text('td',row.model);gpu.append(text('small',Object.hasOwn(current.gpu_indices || {},row.gpu_uuid) ? `GPU ${current.gpu_indices[row.gpu_uuid]}`:'GPU ?'));const recorded=text('td',duration(row.recorded_microseconds),'number');if(occupancy){const gaps=occupancy.gaps.filter(g=>g.interval_fingerprint===row.fingerprint),retained=gaps.filter(g=>g.state==='retained').reduce((sum,g)=>sum+g.duration_microseconds,0),unknown=gaps.filter(g=>g.state==='unknown').reduce((sum,g)=>sum+g.duration_microseconds,0);recorded.textContent=unknown?'待核实':duration(row.recorded_microseconds+retained);recorded.append(text('small',`进程驻留 ${duration(row.recorded_microseconds)}${retained?` · 含短空档 ${duration(retained)}`:''}${unknown?` · 待核实 ${duration(unknown)}`:''}`));}else if(row.interruption_count)recorded.append(text('small',`${row.interruption_count} 次短间隔 · ${duration(row.gap_microseconds)} 未计入原始时长`));tr.append(text('td',label(row.owner_id)),gpu,text('td',formatter.format(new Date(row.start_at))),text('td',formatter.format(new Date(row.end_at))),recorded);return tr;}));
    $('empty').hidden=count!==0; $('page-note').textContent=count ? `第 ${current.offset+1}–${current.offset+rows.length} ${continuous?'时段':'段'}，共 ${count} ${continuous?'时段':'段'}` : '0 条记录'; $('snapshot-note').textContent=`${report.node_id} · ${formatter.format(new Date(report.start_at))} 至 ${formatter.format(new Date(report.end_at))}`; $('previous').disabled=current.offset===0; $('next').disabled=!current.has_more;
  }
  const saved = window.createSavedUsage({el:$, request, lock, message, isBusy:()=>busy,
    plansAvailable:()=>Boolean(session?.coverage_plans_available),
    summariesAvailable:()=>Boolean(session?.daily_summaries_available),
    selection:()=>({node_id:filter('node'),mode:filter('mode'),owner_id:filter('mode')==='node'?filter('owner') || null:null,
      window:{kind:'calendar',start_date:filter('start'),end_date:filter('end'),timezone:session.actor.timezone}}),
    timezone:()=>session.actor.timezone});
  const weekly = window.createWeeklyUsage({el:$,lock,message,isBusy:()=>busy || Boolean(weeklyRequest),
    request:(path,body,accept)=>request(path,body,accept,weeklyRequest),
    selectDate:day=>{if(weekly.active && !busy && !staging)syncWeek(day);},
    dailyReportsAvailable:()=>Boolean(session?.daily_weekly_reports_available),
    recordedReportsAvailable:()=>Boolean(session?.recorded_weekly_reports_available ?? session?.weekly_reports_available),
    openSavedDay:async input=>{
      if(busy || !session?.saved_snapshots_available)return;
      await chooseTab('saved');
      if(!session)return;
      $('node').value=input.node_id;$('mode').value=input.mode;modes();
      await saved.openDay({id:input.id,source:input.source},{node_id:input.node_id,mode:input.mode});
    },
    plansAvailable:()=>Boolean(session?.weekly_plans_available && (!embedded || portalActor?.role==='admin')),
    selection:()=>({node_id:filter('node'),mode:filter('mode'),window:{kind:'calendar',start_date:filter('start'),end_date:filter('end'),timezone:session.actor.timezone}})});
  const group=window.createGroupUsage({el:$,request,lock,message,isBusy:()=>busy,
    selection:()=>({mode:filter('mode'),window:{kind:'calendar',start_date:filter('start'),end_date:filter('end'),timezone:session.actor.timezone}})});
  const activity=window.createActivityUsage({el:$,request,lock,message,isBusy:()=>busy,selection:()=>filter('node'),timezone:()=>session.actor.timezone});
  const monthly=window.createMonthlyUsage({el:$,request,lock,message,isBusy:()=>busy,selection:()=>({node_id:filter('node'),mode:filter('mode'),month:filter('usage-month')})});
  const tabs=['monthly','records','saved','weekly','group','activity'];
  const sections={monthly:'monthly-results',records:'results',saved:'saved-results',weekly:'weekly-results',group:'group-results',activity:'activity-results'};
  const fields=['usage-month','node','mode','range','start','end'];
  function form() {
    return {
      values:Object.fromEntries(fields.map(id=>[id,$(id).value])),
      owner:$('owner').value,
      owners:[...$('owner').options],
    };
  }
  function filter(id) {
    return preparedForm?(id==='owner'?preparedForm.owner:preparedForm.values[id]):$(id).value;
  }
  function restore(values) {
    fields.forEach(id=>$(id).value=values.values[id]);
    $('owner').replaceChildren(...values.owners);
    $('owner').value=values.owner;
  }
  function usageNavigation(tab) {
    const reports=tab==='weekly' || tab==='saved' || tab==='monthly';
    const reportLink=$('usage-reports-link');
    reportLink.hidden=!session?.weekly_reports_available && !session?.saved_snapshots_available;
    reportLink.hash=session?.weekly_reports_available?'weekly':'saved';
    $('usage-navigation').hidden=tab==='activity' || !session;
    for(const [link,selected] of [[reportLink,reports],[$('usage-detail-link'),!reports]]){
      if(selected)link.setAttribute('aria-current','page');
      else link.removeAttribute('aria-current');
    }
    const options=reports ? [['monthly','每日汇总',session?.daily_summaries_available],['weekly','周报',session?.weekly_reports_available],['saved','历史统计',session?.saved_snapshots_available]]
      : [['records','单节点明细',true],['group','多节点合计',session?.group_reports_available]];
    const select=$('usage-format');
    select.replaceChildren(...options.filter(([, ,allowed])=>allowed).map(([value,label])=>new Option(label,value)));
    select.value=tab;
    $('usage-format-label').hidden=tab==='activity' || select.options.length<2;
  }
  function present(tab) {
    const view=tab==='activity'?'activity':'records';
    if(embedded)usageNavigation(tab);
    $('usage-title').textContent={activity:'GPU 采样历史',records:'用量与报告'}[view];
    for(const name of tabs) {
      $('tab-'+name).setAttribute('aria-selected',String(tab===name));
      $(sections[name]).hidden=tab!==name || (name==='records' && !current);
    }
    if(tab==='weekly')window.arisReportCorrections?.resume();
    $('trend-back').hidden=tab!=='records' || !drillParent;
    const linkedDay=preparedForm?.linkedDay;
    if(preparedForm){restore(preparedForm);preparedForm=null;}
    if(session){
      modes();
      message(...(views.get(tab)?.message || ['']));
    }
    if(tab==='monthly')monthly.revealDay();
    if(embedded && session && tab==='activity' && needsActivity){
      needsActivity=false;
      void activity.load();
    }
    if(tab==='weekly' && needsWeekly && !weeklyRequest)void autoWeekly(false,linkedDay);
    if(embedded && session && tab==='records' && needsDetails && !detailRequest){
      void load(0,false,true);
    }
    return view;
  }
  function weekFromLink(params){
    if(!embedded || !params.has('scope'))return null;
    const node=params.get('node'),mode=params.get('scope'),start=params.get('week');
    const date=new Date(start+'T00:00:00Z');
    if(['node','scope','week'].some(key=>params.getAll(key).length!==1) ||
       params.has('report') || params.has('check') ||
       !['mine','node'].includes(mode) || !session.nodes.some(n=>n.node_id===node && n[mode]) ||
       !/^\d{4}-\d\d-\d\d$/.test(start) || date.getUTCDay()!==1 || date.toISOString().slice(0,10)!==start ||
       date.getUTCFullYear()<1970 || date.getUTCFullYear()>9998)return {error:true};
    date.setUTCDate(date.getUTCDate()+6);
    const end=date.toISOString().slice(0,10),day=params.get('day');
    if(day!==null && (params.getAll('day').length!==1 || !/^\d{4}-\d\d-\d\d$/.test(day) ||
       day<start || day>end || new Date(day+'T00:00:00Z').toJSON()?.slice(0,10)!==day))return {error:true};
    return {node,mode,start,end,day,range:start===detailRange('previous_week')[0]?'previous_week':'custom'};
  }
  function destination(hash) {
    if(!session)return {target:'records',view:'records',ready:true};
    const [name,query]=hash.split('?',2);
    const params=new URLSearchParams(query),requestedNode=params.get('node');
    const allowed=embedded && portalActor?.role!=='admin'?[]:session.activity_preview_nodes;
    const target=tabs.includes(name) && (name==='activity'?allowed.length:!$('tab-'+name).hidden)?name:'records';
    const personalLink=embedded && target==='records' && name==='records' && (params.has('node') || params.has('period'));
    const period=params.get('period');
    let detail=null;
    if(personalLink && params.getAll('node').length===1 && params.getAll('period').length===1 &&
       session.nodes.some(item=>item.node_id===requestedNode && item.mine)){
      if(['today','week'].includes(period) && !params.has('day') && !params.has('zone')){
        detail={node:requestedNode,range:period};
      }else if(period==='day' && params.getAll('day').length===1 && params.getAll('zone').length===1 &&
               params.get('zone')===session.actor.timezone){
        const date=params.get('day');
        if(/^\d{4}-\d\d-\d\d$/.test(date) && new Date(date+'T00:00:00Z').toJSON()?.slice(0,10)===date &&
           date>=detailRange('previous_week')[0] && date<detailRange('today')[0]){
          detail={node:requestedNode,range:'custom',start:date,end:date};
        }
      }
    }
    const archiveNode=target==='activity' && allowed.includes(requestedNode)?requestedNode:null;
    const monthLink=target==='monthly'?monthly.fromLink(params,session.nodes):null;
    const matchesMonth=values=>!monthLink || (!monthLink.error && values.node===monthLink.node && values['usage-month']===monthLink.month && values.mode==='mine');
    const matchesDay=()=>!monthLink?.day || monthly.hasDay(monthLink.day);
    const weekLink=target==='weekly'?weekFromLink(params):null;
    let review=null;
    if(target==='weekly' && !weekLink && correctionNodes.includes(requestedNode) && session.daily_weekly_reports_available
      && session.nodes.some(node=>node.node_id===requestedNode && node.node)){
      const week=params.get('week') || '',id=params.get('report') || '';
      const monday=new Date(week+'T00:00:00Z');
      if(/^\d{4}-\d\d-\d\d$/.test(week) && monday.getUTCDay()===1 && monday.toISOString().slice(0,10)===week
        && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/.test(id)){
        monday.setUTCDate(monday.getUTCDate()+6);
        review={node:requestedNode,week,end:monday.toISOString().slice(0,10),id};
        const checks=params.getAll('check');
        if(checks.length===1 && ['ledger','sources','shared'].includes(checks[0]))review.check=checks[0];
      }
    }
    const cached=views.get(target);
    return {
      target,archiveNode,allowed,review,personalLink,detail,weekLink,monthLink,matchesMonth,matchesDay,
      view:target==='activity'?'activity':'records',
      ready:!weekLink && !personalLink && !review && !(beforeReview && target==='weekly') && Boolean(cached) && !busy && !staging && (!archiveNode || archiveNode===cached.form.values.node) && matchesMonth(cached.form.values) && matchesDay() && (target!=='monthly' || monthly.hasResult),
    };
  }
  async function prepare(hash, stillCurrent=()=>true) {
    cancelDetails();cancelWeekly();cancelActivity();
    while(busy || staging)await new Promise(resolve=>waiting.push(resolve));
    if(!session || !stillCurrent())return 'records';
    const {target,archiveNode,allowed,review,personalLink,detail,weekLink,monthLink,matchesMonth,matchesDay}=destination(hash);
    // A report link opens a temporary administrative scope. Never carry its
    // node totals, owner list, or custom dates into ordinary personal browsing.
    if(beforeReview && !review){
      weekly.reset();
      views.delete('weekly');
      needsWeekly=false;
      activeTab=null;
      preparedForm=beforeReview;
      beforeReview=null;
    }
    const cached=views.get(target);
    if(!weekLink && !personalLink && !review && activeTab===target && (!archiveNode || archiveNode===filter('node')) && matchesMonth((preparedForm || form()).values) && matchesDay() && (target!=='monthly' || monthly.hasResult))return target;
    if(activeTab)views.get(activeTab).form=preparedForm || form();
    saved.active=target==='saved';weekly.active=target==='weekly';group.active=target==='group';activity.active=target==='activity';monthly.active=target==='monthly';
    activeTab=target;
    const base=cached?.form || preparedForm || form();
    if(review && !beforeReview)beforeReview=base;
    const values={...base.values};
    if(weekLink){
      weekly.reset();
      $('query').disabled=false;
      needsWeekly=!weekLink.error;
      const {day,...period}=weekLink;
      if(needsWeekly)Object.assign(values,period);
      preparedForm={...base,values,owner:'',linkedDay:day};
      views.set(target,{form:preparedForm,message:needsWeekly?null:['周报链接不可用，请重新选择节点和日期。',true]});
      return target;
    }
    if(personalLink){
      $('query').disabled=false;
      clearDrill();current=null;selection=null;
      if(detail){
        Object.assign(values,detail,{mode:'mine'});
        if(values.range!=='custom')[values.start,values.end]=detailRange(values.range);
      }
      preparedForm={values,owner:'',owners:[new Option('全部用户','')]};
      views.set(target,{form:preparedForm,message:detail?null:['这条个人用量链接不可用，请重新选择节点和日期。',true]});
      needsDetails=Boolean(detail);
      return target;
    }
    if(!cached && target==='weekly' && ['today','yesterday','week'].includes(values.range)){
      values.range='previous_week';
      [values.start,values.end]=window.arisCalendarRange(session.actor.timezone,values.range);
    }
    if(target==='activity' && !allowed.includes(values.node))values.node=allowed[0];
    const changeNode=archiveNode && archiveNode!==values.node;
    if(changeNode)values.node=archiveNode;
    if(review)Object.assign(values,{node:review.node,mode:'node',range:'custom',start:review.week,end:review.end});
    const changeMonth=!matchesMonth(values) || (target==='monthly' && !monthly.hasResult);
    if(monthLink && !monthLink.error)Object.assign(values,{node:monthLink.node,'usage-month':monthLink.month,mode:'mine'});
    const enabled=target==='group'?session.nodes:session.nodes.filter(node=>node.node_id===values.node);
    const possible=enabled.some(node=>node[values.mode]);
    if(!possible)values.mode=enabled.some(node=>node.mine)?'mine':'node';
    preparedForm=review || monthLink?{...base,values,owner:''}:{...base,values};
    if(cached && !changeNode && !review && !changeMonth && matchesDay())return target;
    if(embedded && target==='activity'){
      if(changeNode)activity.reset();
      needsActivity=true;
      views.set(target,{form:preparedForm,message:null});
      return target;
    }
    if(embedded && target==='weekly' && !review){
      needsWeekly=true;
      views.set(target,{form:preparedForm,message:null});
      return target;
    }
    if(target==='weekly')needsWeekly=false;
    if(embedded && target==='records'){
      // Publish filters before the first read. The incoming response belongs
      // only to this selection and must not cover a newer view.
      views.set(target,{form:preparedForm,message:null});
      current=null;selection=null;needsDetails=true;
      return target;
    }
    const operation=epoch;
    staging=true;
    pendingMessage=null;
    views.set(target,{form:preparedForm,message:null});
    try {
      if(activity.active){
        if(changeNode)activity.reset();
        await activity.load();
      }
      else if(group.active){group.refreshNodes();await group.load();}
      else if(weekly.active)await weekly.load(false,review);
      else if(saved.active)await saved.load();
      else if(monthly.active){
        if(monthLink?.error){monthly.reset();message(monthLink.error,true);}
        else {
          if(!cached || changeMonth)await monthly.load(monthLink?.day);
          if(monthLink?.day && operation===epoch && stillCurrent() && monthly.hasResult)await monthly.openLinkedDay(monthLink.day);
          if(operation===epoch && !stillCurrent())monthly.reset();
        }
      }
      else await load();
    } finally {
      if(operation===epoch){
        views.set(target,{form:preparedForm,message:pendingMessage});
        staging=false;
        releaseWaiters();
      }
    }
    return target;
  }
  async function chooseTab(value) {
    if(busy)return;
    if(embedded)return navigate(value);
    present(await prepare(value));
  }
  for(const name of tabs)$('tab-'+name).addEventListener('click',()=>chooseTab(name));
  $('open-combined-weekly').addEventListener('click',async()=>{
    await chooseTab('weekly');
    if(weekly.active && !$('combined-week-panel').hidden){
      $('combined-week-panel').open=true;
      $('combined-week-date').focus();
    }
  });
  async function load(offset=0, fixed=false, automatic=false, fixedWeek=current?.chartWeek) {
    cancelDetails();
    if(activity.active)return activity.load();
    if(group.active)return group.load();
    if(monthly.active)return monthly.load();
    if(weekly.active)return embedded?autoWeekly():weekly.load();
    if(saved.active)return saved.load();
    if(busy)return;
    if(!fixed && ((!staging && (!$('start').reportValidity() || !$('end').reportValidity())) || !filter('start') || !filter('end') || filter('start')>filter('end'))){
      message('请检查起止日期。',true);return false;
    }
    if(!fixed)syncRecords();
    const operation=epoch;
    const controller=automatic?new AbortController():null;
    needsDetails=false;
    if(controller){
      detailRequest=controller;
      $('query').disabled=true;
      $('results').hidden=true;
      current=null;selection=null;
    }else lock(true);
    const valid=()=>operation===epoch && (!controller || controller===detailRequest);
    message('正在读取使用记录…');
    const input=fixed && selection ? {...selection,offset} : {node_id:filter('node'),mode:filter('mode'),owner_id:filter('mode')==='node'?filter('owner') || null:null, window:{kind:'calendar',start_date:filter('start'),end_date:filter('end'),timezone:session.actor.timezone},limit:25,offset:0,presentation:'continuous',include_sessions:session.session_occupancy_available===true};
    const range=filter('range');
    const chartWeek=fixed?fixedWeek:['week','previous_week','seven'].includes(range)?
      {range,start:input.window.start_date,end:input.window.end_date}:null;
    try{
      const result=await (await request('query',input,'application/json',controller)).json();
      if(!valid())return false;
      current={...result,chartWeek};
      selection={...input,window:{kind:'utc',start_at:result.report.start_at,end_at:result.report.end_at,timezone:result.report.timezone},
        snapshot:result.report.snapshot,offset:0,...(result.session_occupancy?{
          session_read_at:result.session_occupancy.as_of,
          session_identity_revision:result.session_occupancy.identity_revision}:{} )};
      if(!input.owner_id){
        const owners=[new Option('全部用户',''),...result.report.owners.map(owner=>new Option(result.labels[owner.owner_id] || owner.owner_id,owner.owner_id))];
        if(preparedForm){preparedForm.owners=owners;preparedForm.owner='';}
        else $('owner').replaceChildren(...owners);
      }
      render();message('');return true;
    }catch(error){
      if(!valid())return false;
      message(error.name==='TimeoutError'?'读取时间较长，请缩短日期范围或重试。':error.message,true);
      if(!fixed){$('results').hidden=true;current=null;selection=null;}
      return false;
    }finally{
      if(valid()){detailRequest=null;lock(false);}
    }
  }
  function configure(access, actor) {
    session=access;
    portalActor=actor;
    $('usage-workspace').hidden=!access;
    if(!access)return;
    group.configure(session.nodes);
    weekly.configureCombined(session.combined_weekly_reports_available,session.actor.timezone);
    $('tab-saved').hidden=!session.saved_snapshots_available;
    $('tab-monthly').hidden=!session.daily_summaries_available;
    $('usage-month').value=window.arisCalendarRange(session.actor.timezone,'week')[1].slice(0,7);
    $('tab-weekly').hidden=!session.weekly_reports_available;
    $('tab-group').hidden=!session.group_reports_available;
    $('node').replaceChildren(...session.nodes.map(node=>new Option(node.node_id,node.node_id)));
    $('identity').textContent=session.actor.display_name;
    $('timezone').textContent='时区 '+session.actor.timezone;
    $('mode').value=session.nodes[0]?.mine?'mine':'node';
    $('range').value='week';
    modes();dates();
  }
  function clearConnection() {
    cancelDetails();cancelWeekly();cancelActivity();needsActivity=false;needsWeekly=false;needsDetails=false;
    epoch++;token='';csrf='';session=null;portalActor=null;correctionNodes=[];current=null;selection=null;activeTab=null;staging=false;pendingMessage=null;preparedForm=null;beforeReview=null;views.clear();
    clearDrill();$('export-dialog').close();monthly.active=false;monthly.reset();
    saved.active=false;saved.reset();weekly.active=false;weekly.reset();weekly.configureCombined(false);group.active=false;group.reset();activity.active=false;activity.reset();
    $('trend').replaceChildren();$('owner-summary').replaceChildren();$('records').replaceChildren();
    $('node').replaceChildren();$('owner').replaceChildren(new Option('全部用户',''));
    $('start').value=$('end').value='';
    $('usage-workspace').hidden=true;
    for(const id of Object.values(sections))$(id).hidden=true;
    lock(false);message('');$('identity').textContent='';
    if(!embedded){$('connect-panel').hidden=false;$('identity').textContent='本地只读查询';}
  }
  if(!embedded){
    $('connect-form').addEventListener('submit',async event=>{
      event.preventDefault();if(busy)return;
      if(session){
        const credential=$('credential').value;
        clearConnection();$('credential').value=credential;
      }
      const opening=++epoch;lock(true);
      token=$('credential').value.trim();$('credential').value='';
      try {
        const access=await (await request('session')).json();
        if(opening!==epoch)return;
        configure(access,null);
        $('connect-panel').hidden=true;
        lock(false);
        present(await prepare('records'));
      } catch(error){
        if(opening===epoch){token='';message(error.message,true);}
      } finally {if(opening===epoch)lock(false);}
    });
    $('disconnect').addEventListener('click',clearConnection);
  }
  function updateActivityFilters() {
    if(!activity.active)return;
    cancelActivity();needsActivity=false;activity.reset();
    if($('tab-activity').hidden)chooseTab('records');
    else if(embedded)void activity.load();
  }
  function changedDetailFilters(editingDates=false){
    if(!embedded || busy || staging || !session)return;
    if(monthly.active){
      if(!$('usage-month').value || !$('usage-month').reportValidity()){
        monthly.reset();reportPeriodControls();message('请选择月份。');return;
      }
      void monthly.load();return;
    }
    if(weekly.active || saved.active){
      const report=weekly.active?weekly:saved;
      reportPeriodControls();
      if($('range').value==='custom' && (editingDates || !$('start').value || !$('end').value || $('start').value>$('end').value)){
        if(weekly.active){cancelWeekly();needsWeekly=false;}
        report.reset();message('选好起止日期后点击查询。');return;
      }
      if(weekly.active)void autoWeekly();else void report.load();return;
    }
    if(activeTab!=='records')return;
    reportPeriodControls();
    cancelDetails();
    clearDrill();current=null;selection=null;$('results').hidden=true;
    if($('range').value==='custom'){
      needsDetails=false;message('选好起止日期后点击查询。');return;
    }
    void load(0,false,true);
  }
  $('node').addEventListener('change',()=>{
    clearDrill();modes();updateActivityFilters();
    $('owner').replaceChildren(new Option('全部用户',''));changedDetailFilters();
  });
  $('mode').addEventListener('change',()=>{
    clearDrill();modes();updateActivityFilters();$('owner').value='';
    if(group.active)group.refreshNodes();
    changedDetailFilters();
  });
  $('range').addEventListener('change',()=>{clearDrill();dates();changedDetailFilters(true);});
  ['start','end'].forEach(id=>$(id).addEventListener('change',()=>{clearDrill();$('range').value='custom';changedDetailFilters(true);}));
  $('usage-month').addEventListener('change',()=>{if(monthly.active)changedDetailFilters();});
  $('query').addEventListener('click',()=>{clearDrill();load();});
  $('owner').addEventListener('change',()=>{clearDrill();load();});
  $('previous').addEventListener('click',()=>load(Math.max(0,current.offset-current.limit),true));
  $('next').addEventListener('click',()=>load(current.offset+current.limit,true));
  async function download(path,filename,success,presentation){if(!selection || busy)return;lock(true);try{const blob=await (await request(path,presentation?{...selection,presentation,include_sessions:false,session_read_at:null,session_identity_revision:null}:selection)).blob();const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=filename;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message(success);}catch(error){message(error.message,true);}finally{lock(false);}}
  const exportsByFormat={
    csv:['export','aris-recorded-usage.csv','已导出当前快照的全部匹配记录。'],
    segments:['export','aris-original-usage-segments.csv','已导出同一快照的全部原始分段。','segments'],
    html:['report','aris-recorded-usage-report.html','报告已导出，可在浏览器阅读或打印。'],
  };
  $('export').addEventListener('click',()=>{
    if(!selection || busy)return;
    const windowRange=selection.window;
    const stamp=new Intl.DateTimeFormat('zh-CN',{timeZone:windowRange.timezone,dateStyle:'short',timeStyle:'short'});
    const owner=selection.mode==='mine'?'我的用量':selection.owner_id?label(selection.owner_id):'节点用量 · 全部成员';
    $('export-scope').textContent=`${selection.node_id} · ${owner} · ${stamp.format(new Date(windowRange.start_at))} 至 ${stamp.format(new Date(windowRange.end_at))}（不含结束时刻）· ${windowRange.timezone}`;
    $('export-dialog').showModal();
  });
  $('cancel-export').addEventListener('click',()=>$('export-dialog').close());
  $('export-form').addEventListener('submit',event=>{
    event.preventDefault();
    const format=new FormData(event.currentTarget).get('format');
    $('export-dialog').close();
    download(...exportsByFormat[format]);
  });
  if(embedded) {
    $('usage-format').addEventListener('change',()=>chooseTab($('usage-format').value));
    $('disconnect').hidden=true;$('identity').hidden=true;
    window.arisUsage={
      configure(identity,go,onExpired,replace){
        replacePeriod=replace;
        navigate=go;expired=onExpired;csrf=identity.csrf_token;
        correctionNodes=identity.report_correction_nodes || [];
        configure(identity.usage_access,identity.actor);
        if(!session)message(identity.usage_unavailable?'暂时无法读取用量权限。请稍后重试。':'当前账号没有用量读取权限。',true);
      },
      prepare,
      destination,
      present,
      close(){ cancelDetails();cancelWeekly();cancelActivity();$('export-dialog').close();window.arisReportCorrections?.pause(); },
      clear:clearConnection,
    };
  } else {
    window.addEventListener('pagehide',clearConnection);
  }
})();
