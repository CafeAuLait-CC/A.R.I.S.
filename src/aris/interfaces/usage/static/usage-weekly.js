"use strict";
window.arisWeekPlot = function(days,bindDay) {
  const node=(tag,value,className)=>{const item=document.createElement(tag);item.textContent=value;if(className)item.className=className;return item;};
  const plot=node('div','','week-plot'),axis=node('div','','week-scale');
  const peak=Math.max(0,...days.map(day=>day.value ?? 0));
  const [unit,label]=peak>0 && peak<60000000?[1000000,'秒']:peak>0 && peak<3600000000?[60000000,'分钟']:[3600000000,'小时'];
  const maximum=peak/unit;
  const ceiling=[1,2,4,6,8,12,18,24,30,40,60,80,120,160,200,240].find(value=>value>=maximum) || Math.ceil(maximum/100)*100;
  const number=value=>value.toLocaleString('zh-CN',{maximumFractionDigits:2});
  axis.append(...[ceiling,ceiling/2,0].map(mark=>node('span',number(mark))));
  plot.append(axis);
  for(const day of days){
    const {date,value}=day;
    const weekday='周'+'日一二三四五六'[new Date(date+'T12:00:00Z').getUTCDay()];
    const column=node(bindDay && value!=null?'button':'div','','week-column');
    const track=node('span','','week-track');
    column.title=date+' '+weekday+' · '+day.description;
    column.setAttribute('aria-label',column.title);
    if(value!=null){
      const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg'),bar=document.createElementNS(ns,'rect');
      const height=value/unit/ceiling*100;
      svg.setAttribute('viewBox','0 0 100 100');
      svg.setAttribute('preserveAspectRatio','none');
      svg.setAttribute('aria-hidden','true');
      bar.setAttribute('width','100');bar.setAttribute('height',String(height));bar.setAttribute('y',String(100-height));
      svg.append(bar);track.append(svg);
      if(bindDay){
        column.type='button';
        bindDay(column,day,weekday);
      }
    }else if(!day.future)track.classList.add('week-no-data');
    const amount=value==null?'—':value>0 && value/unit<.01?'<0.01':
      label==='秒' && value>=1000000?(value/unit).toLocaleString('zh-CN',{maximumFractionDigits:1}):number(value/unit);
    column.append(node('strong',amount),track,node('span',weekday),node('small',date.slice(5).replace('-','/')));
    plot.append(column);
  }
  return {plot,label};
};
window.createWeeklyUsage = function ({el, request, lock, message, isBusy, selection, plansAvailable, dailyReportsAvailable=()=>false, recordedReportsAvailable=()=>true, openSavedDay=null, selectDate=null}) {
  let active=false, cursor={recorded:null,daily_rollups:null}, selectedQuery=null, chosen=null, version=0;
  const directory=new Map();
  const node=(tag,value,className)=>{const item=document.createElement(tag);item.textContent=value;if(className)item.className=className;return item;};
  const hours=value=>(value/3600000000).toLocaleString('zh-CN',{maximumFractionDigits:3});
  const format=(value,zone)=>new Intl.DateTimeFormat('zh-CN',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}).format(new Date(value));
  function shortAmount(value){
    if(value==null)return '未评估';
    if(value===0)return '0 秒';
    if(value<1000000)return '不足 1 秒';
    if(value<60000000)return (value/1000000).toLocaleString('zh-CN',{maximumFractionDigits:1})+' 秒';
    if(value<3600000000)return (value/60000000).toLocaleString('zh-CN',{maximumFractionDigits:1})+' 分钟';
    return hours(value)+' GPU 小时';
  }
  function deviceBreakdown(summary,day,rows){
    if(!Array.isArray(rows) || !rows.length || rows.some(row=>!Number.isSafeInteger(row.microseconds) || row.microseconds<=0) ||
       rows.reduce((total,row)=>total+row.microseconds,0)!==day.verified_usage_microseconds)return;
    const list=node('div','','week-devices');
    list.append(node('span','各 GPU 占当天进程驻留时间的比例'));
    for(const row of rows){
      const item=node('div','','week-device');
      const label=Number.isInteger(row.index) && row.index>=0?'GPU '+row.index:'编号未知';
      const percent=100*row.microseconds/day.verified_usage_microseconds;
      const share=percent<.1?'不足 0.1%':percent.toLocaleString('zh-CN',{maximumFractionDigits:1})+'%';
      const ns='http://www.w3.org/2000/svg';
      const bar=document.createElementNS(ns,'svg'),fill=document.createElementNS(ns,'rect');
      bar.setAttribute('aria-hidden','true');
      fill.setAttribute('width',percent+'%');
      fill.setAttribute('height','100%');
      bar.append(fill);
      item.append(node('span',label),bar,node('span',share),node('span',shortAmount(row.microseconds)));
      list.append(item);
    }
    summary.append(list);
  }
  function plotWeek(days,interactive,devices,linkedDay=null){
    const chart=node('div','','weekly-daily-bars'),summary=node('div','','week-focus');
    summary.setAttribute('aria-live','polite');
    const controls=[];
    let showLinked;
    const columns=days.map(day=>({
      day,date:day.day,value:day.available?day.verified_usage_microseconds:null,
      description:day.available?shortAmount(day.verified_usage_microseconds):'日汇总不可用'
    }));
    const {plot,label}=window.arisWeekPlot(columns,interactive?(column,{day,value},weekday)=>{
      controls.push(column);
      column.setAttribute('aria-pressed','false');
      const selectDay=()=>{
        for(const other of controls)other.setAttribute('aria-pressed',String(other===column));
        summary.replaceChildren(node('strong',day.day.slice(5)+' '+weekday),
          node('span','进程驻留 '+shortAmount(value)),
          node('span','核实短空档 '+shortAmount(day.verified_retained_gap_microseconds)),
          node('span','会话占用 '+shortAmount(day.verified_session_microseconds)),
          node('span',coverage[day.coverage] || ''));
        deviceBreakdown(summary,day,devices?.[day.day]);
      };
      column.addEventListener('click',()=>{
        if(!active || isBusy() || chart!==el('weekly-trend').querySelector('.weekly-daily-bars'))return;
        selectDay();selectDate?.(day.day);
      });
      if(linkedDay===day.day)showLinked=selectDay;
    }:null);
    const missing=days.some(day=>!day.available);
    chart.append(node('p','每日用量 · GPU '+label+(missing?'　斜纹表示没有日汇总':''),'week-unit'),plot);
    if(interactive && (controls.length || linkedDay)){
      if(showLinked)showLinked();
      else if(linkedDay)summary.textContent=linkedDay+' 的日汇总暂不可用';
      else summary.textContent='选择日期，查看当天的驻留和会话占用';
      chart.append(summary);
    }
    return chart;
  }
  function reset(){clearRetention();el('weekly-directory').hidden=true;version++;cursor={recorded:null,daily_rollups:null};selectedQuery=null;chosen=null;directory.clear();for(const id of ['weekly-title','weekly-period','weekly-total','weekly-gpus','weekly-generated','weekly-session'])el(id).textContent='';el('weekly-session').hidden=true;el('weekly-list').replaceChildren();el('weekly-days').replaceChildren();el('weekly-owners').replaceChildren();el('weekly-plan-list').replaceChildren();el('weekly-plans').hidden=true;el('weekly-detail').hidden=true;el('weekly-more').hidden=true;el('weekly-empty').hidden=true;}
  function renderPlans(page){
    if(page && !page.items.length){el('weekly-plans').hidden=true;return;}
    el('weekly-plans').hidden=false;
    el('weekly-plan-heading').textContent=page ? `周报计划 · ${page.items.length} 项`:'周报计划 · 状态暂不可用';
    el('weekly-plan-note').textContent=!page ? '暂时无法读取计划状态，已保存的报告仍可单独查看。':`${page.has_more ? '仅显示最近 16 项。':''}计划按当前节点显示。`;
    if(!page)return;
    el('weekly-plan-list').replaceChildren(...page.items.map(plan=>{
      const counts=plan.jobs.counts,waiting=counts.pending+counts.running+counts.retry,failed=counts.blocked+counts.dead,total=Object.values(counts).reduce((a,b)=>a+b,0),card=node('article','','weekly-plan-card'),head=node('div','','weekly-plan-head');
      let status='计划已保存',tone='';
      if(plan.last_error_code || failed){status='需要检查';tone='issue';}
      else if(plan.jobs.overdue_count){status='生成延迟';tone='issue';}
      else if(new Date(plan.next_due_at)<=new Date(page.read_at)){status='待补跑';tone='waiting';}
      else if(waiting){status=counts.retry ? '等待重试':'等待生成';tone='waiting';}
      else if(counts.completed){status='已安排任务完成';}
      head.append(node('h3',plan.name),node('span',status,`coverage-badge ${tone}`));card.append(head,
        node('p',`下一次计划时间 ${format(plan.next_due_at,plan.timezone)} · ${plan.timezone}`),
        node('p',total ? `已安排时段截至 ${plan.next_week} 00:00`:'尚未安排任务','muted'),
        node('p',`已完成 ${counts.completed} · 待生成 ${waiting} · 失败 ${failed}`,'weekly-plan-counts'));
      if(plan.last_prepared_at)card.append(node('small',`最近安排 ${format(plan.last_prepared_at,plan.timezone)}`));
      if(plan.jobs.overdue_count)card.append(node('p',`${plan.jobs.overdue_count} 个报告任务尚未完成，已等待超过 30 分钟。`,'weekly-plan-warning'));
      if(plan.last_error_code)card.append(node('p',plan.last_error_code==='PERMISSION_DENIED' ? '计划所需的当前权限不足。':'最近安排任务时遇到错误。','weekly-plan-warning'));
      return card;
    }));
  }
  function render(report){
    el('weekly-status').textContent='已记录用量';el('weekly-status').className='coverage-badge';
    el('weekly-owner-panel').hidden=report.request.mode==='mine';
    el('weekly-recorded-days').hidden=false;
    el('weekly-coverage').hidden=true;
    el('weekly-session').hidden=true;
    el('weekly-total-label').textContent='已记录 GPU 小时';el('weekly-total-note').textContent='';
    el('weekly-note').textContent='完整用量未知。';
    const history=report.history;
    el('weekly-detail').hidden=false;
    el('weekly-title').textContent=`${history.node_id} · ${report.request.mode==='mine' ? '我的周报':'节点周报'}`;
    el('weekly-period').textContent=`${format(history.start_at,history.timezone)} 至 ${format(history.end_at,history.timezone)} · ${history.timezone}`;
    el('weekly-total').textContent=hours(history.recorded_microseconds);el('weekly-gpus').textContent=history.gpu_count;
    el('weekly-generated').textContent=`生成于 ${format(report.created_at,history.timezone)}`;
    el('weekly-days').replaceChildren(plotWeek(history.days.map(day=>({
      day:day.date,available:true,verified_usage_microseconds:day.recorded_microseconds
    })),false));
    el('weekly-owners').replaceChildren(...(history.owners.length ? history.owners.map(owner=>{
      const row=node('div','','owner-row');row.append(node('span',report.labels[owner.owner_id] || 'Unknown','owner-name'),node('span',`${hours(owner.recorded_microseconds)} GPU 小时`,'owner-value'));return row;
    }):[node('p','这个时段没有已记录用量；不代表 GPU 未被使用。','muted')]));
  }
  function renderDaily(detail) {
    const report=detail.view, rows=report.durations.filter(row=>row.owner_id || row.shared_owner_ids?.length);
    el('weekly-detail').hidden=false;el('weekly-title').textContent=report.node_id+' · '+(report.scope==='mine'?'我的周报':'节点周报');
    el('weekly-period').textContent=format(report.start_at,report.timezone)+' 至 '+format(report.end_at,report.timezone)+' · '+report.timezone;
    el('weekly-status').textContent=coverage[report.coverage];el('weekly-status').className='coverage-badge '+report.coverage;
    el('weekly-total').textContent=hours(report.verified_usage_microseconds);el('weekly-gpus').textContent=new Set(rows.map(row=>row.gpu_uuid)).size;
    el('weekly-total-label').textContent=report.scope==='node'?'已核实节点占用':'已核实个人用量';
    const used=report.verified_usage_microseconds;
    el('weekly-total-note').textContent='GPU 小时'+(used>0 && used<3600000000?' · '+shortAmount(used):'')+
      (report.scope==='node'?' · 同卡同时段只计一次':'');
    if(used>0 && hours(used)==='0')el('weekly-total').textContent='<0.001';
    el('weekly-owner-panel').hidden=report.scope==='mine';
    el('weekly-recorded-days').hidden=true;
    el('weekly-coverage').hidden=false;
    el('weekly-coverage').open=false;
    el('weekly-sources-error').hidden=true;
    el('weekly-coverage-days').replaceChildren(...report.days.map(day=>{const row=node('div','','weekly-day');row.append(node('span',day.day.slice(5)),node('span',coverage[day.coverage],'coverage-badge '+day.coverage));return row;}));
    const owners=new Map();
    for(const row of rows){
      const members=row.owner_id?[row.owner_id,...(row.shared_owner_ids || [])]:(row.shared_owner_ids || []);
      for(const id of members)owners.set(id,(owners.get(id) || 0)+row.microseconds);
    }
    el('weekly-owners').replaceChildren(...(owners.size?[...owners].map(([id,amount])=>{const row=node('div','','owner-row');row.append(node('span',detail.labels[id] || '名称未知','owner-name'),node('span',hours(amount)+' GPU 小时','owner-value'));return row;}):[node('p','当前视图没有已核实的成员用量。','muted')]));
    el('weekly-generated').textContent='保存于 '+format(report.saved_at,report.timezone);
    el('weekly-session').hidden=report.verified_session_microseconds===null;
    el('weekly-session').textContent=report.verified_session_microseconds===null?'':'已核实会话占用 '+hours(report.verified_session_microseconds)+' GPU 小时 · 其中核实短空档 '+hours(report.verified_retained_gap_microseconds)+' GPU 小时';
    el('weekly-note').textContent=report.total_usage_microseconds===null?'有些时段无法核实。上方只统计已确认的用量。':'';
    if(rows.some(row=>row.shared_owner_ids?.length))el('weekly-note').textContent+=' 共享时段分别计入每位已核实成员的用量。';
  }
  function directoryAmount(item){
    const usage=item.verified_microseconds ?? item.recorded_microseconds;
    return hours(usage)+' GPU 小时 · '+item.timezone;
  }
  async function openItem(item,input,ticket,review=null,linkedDay=null){
    clearRetention();
    const source=item.source || 'recorded',query={node_id:input.node_id,mode:input.mode,id:item.id,source,...(item.version?{version:item.version}:{})};
    const report=await (await request('weekly/read',{...query,...(source==='daily_rollups'?{include_labels:true}:{})})).json();if(ticket!==version)return;
    if(review && (report.view?.original?.id!==review.id || report.view.scope!=='node' ||
      report.view.node_id!==review.node || report.view.week!==review.week)){
      throw new Error('未找到与这项整理任务对应的节点周报。');
    }
    if(source==='daily_rollups' && report.view.version)query.version=report.view.version;
    if(source==='daily_rollups' && !item.version){
      const entry=directory.get(source+'/'+item.id);
      if(entry){
        entry.verified_microseconds=report.view.verified_usage_microseconds;
        entry.coverage=report.view.coverage;
        for(const option of el('weekly-list').querySelectorAll('button')){
          if(option.dataset.report!==item.id || option.dataset.source!==source)continue;
          const badge=option.querySelector('span');
          badge.textContent=coverage[entry.coverage];badge.className='coverage-badge '+entry.coverage;
          option.querySelector('small').textContent=directoryAmount(entry);
        }
      }
    }
    chosen=query;source==='daily_rollups'?renderDaily(report):render(report);
    if(source==='daily_rollups') {
      if(report.view.version?.source==='published' || item.version) {
      const versions=node('div','','report-versions-panel export-actions'),label=node('span',report.view.version?.source==='published'?'当前显示已发布修订':'当前显示原始报告','muted small');
      versions.append(label);
      for(const [name,target] of [['查看当前版本',null],['查看原始报告',{source:'original'}]]) {
        const button=node('button',name,'secondary');button.type='button';button.addEventListener('click',()=>{if(!isBusy())openItem({...item,version:target},input,++version).catch(error=>message(error.message,true));});versions.append(button);
      }
      el('weekly-detail').append(versions);
      }
      window.arisReportCorrections?.attach({container:el('weekly-detail'),view:report.view,
        reload:async()=>{
          if(!active || chosen!==query)return;
          const refresh=++version;
          await openItem({...item,version:null},input,refresh);
          if(active && refresh===version)window.arisReportCorrections?.reveal(query.node_id,query.id);
        },
        openVersion:target=>{if(!isBusy())openItem({...item,version:target},input,++version).catch(error=>message(error.message,true));}});
    }
    for(const button of el('weekly-list').querySelectorAll('button'))button.setAttribute('aria-current',String(button.dataset.report===item.id && button.dataset.source===source));
    if(source==='daily_rollups')dailyUsagePanel(query,ticket,!review,linkedDay);
    if(source==='daily_rollups' && query.mode==='node')retentionPanel(query,ticket);
    if(source==='daily_rollups' && openSavedDay) {
      const coveragePanel=el('weekly-coverage');
      let loading=false;
      coveragePanel.ontoggle=async()=>{
        if(!coveragePanel.open || loading || ticket!==version || chosen!==query)return;
        loading=true;
        el('weekly-sources-error').hidden=true;
        try {
          const links=await(await request('weekly/read',{...query,source:'daily_sources'})).json();
          if(ticket!==version || chosen!==query)return;
          if(links.id!==query.id || links.node_id!==query.node_id || links.scope!==query.mode)throw new Error('Day links differ from the selected report');
          const byDate=new Map(links.days.map(day=>[day.day,day]));
          el('weekly-coverage-days').replaceChildren(...report.view.days.map(day=>{
            const row=node('div','','weekly-day daily-linked'),actions=node('span','','weekly-day-actions'),saved=byDate.get(day.day);
            row.append(node('span',day.day.slice(5)),node('span',coverage[day.coverage],'coverage-badge '+day.coverage));
            for(const [kind,available,label] of [['intervals',saved?.storage?.intervals_available,'明细'],['daily_summary',saved?.storage?.daily_summary_available,'汇总']])if(available){const button=node('button',label,'secondary');button.type='button';button.title=day.day+' · '+label;button.addEventListener('click',()=>{if(!isBusy())openSavedDay({node_id:query.node_id,mode:query.mode,id:saved.snapshot_id,source:kind});});actions.append(button);}
            if(!actions.children.length)actions.append(node('small','无日明细','muted'));row.append(actions);return row;
          }));
          coveragePanel.ontoggle=null;
        }catch(error){
          if(ticket===version && chosen===query)el('weekly-sources-error').hidden=false;
        }finally{loading=false;}
      };
    }

  }

  function clearRetention(){el('weekly-coverage').ontoggle=null;window.arisReportCorrections?.clear();for(const selector of ['.day-retention-panel','.weekly-daily-usage','.report-corrections-panel','.report-versions-panel'])el('weekly-detail').querySelector(selector)?.remove();}
  function dailyUsagePanel(query,ticket,automatic,linkedDay){
    const panel=node('section','','weekly-daily-usage'),button=node('button','查看每日用量','secondary'),download=node('button','导出每日 CSV','secondary'),actions=node('div','','export-actions'),content=node('div','');button.type='button';download.type='button';download.dataset.export='daily-csv';actions.append(button,download);panel.append(actions,content);el('weekly-trend').append(panel);
    download.addEventListener('click',async()=>{
      if(isBusy() || ticket!==version || button.disabled)return;lock(true);button.disabled=true;download.disabled=true;
      try{const blob=await(await request('weekly/csv',{...query,source:'daily_usage'})).blob();if(ticket!==version || chosen!==query)return;const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download='aris-weekly-daily-usage.csv';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message('已导出已保存日汇总，缺失日保留为空值。');}
      catch(error){if(ticket===version)message(error.message,true);}
      finally{if(ticket===version){button.disabled=false;download.disabled=false;lock(false);}}
    });
    async function readDaily(){
      if(ticket!==version || button.disabled || chosen!==query)return;
      button.disabled=true;download.disabled=true;content.replaceChildren(node('p','正在读取日汇总…','muted'));
      try{
        const data=await(await request('weekly/read',{...query,source:'daily_usage',include_gpus:true})).json();
        if(ticket!==version || chosen!==query)return;
        if(data.id!==query.id || data.node_id!==query.node_id || data.scope!==query.mode)throw Error('Daily usage differs from selected week');
        const list=plotWeek(data.days,true,data.devices,linkedDay);
        const table=node('table',''),head=node('thead',''),headRow=node('tr',''),body=node('tbody','');for(const title of ['日期','进程驻留','核实短空档','会话占用'])headRow.append(node('th',title));head.append(headRow);table.append(head,body);
        const amount=value=>value===null?'未评估':hours(value);
        for(const day of data.days){
          const tr=node('tr','');tr.append(node('td',day.day+' · '+(day.available?coverage[day.coverage]:'汇总不可用')),...['verified_usage_microseconds','verified_retained_gap_microseconds','verified_session_microseconds'].map(key=>node('td',day.available?amount(day[key]):'不可用','number')));body.append(tr);
        }
        const scroll=node('div','','table-scroll');scroll.append(table);
        const details=node('details','','usage-disclosure');details.append(node('summary','每日驻留、短空档和会话占用'),scroll);
        content.replaceChildren(list,details);
        button.textContent='刷新每日用量';
      }catch(error){
        if(ticket===version && chosen===query){
          content.replaceChildren(node('p','日汇总暂不可用，周报合计仍可查看。','muted'));
          button.textContent='重试每日用量';
        }
      }finally{if(ticket===version){button.disabled=false;download.disabled=false;}}
    }
    button.addEventListener('click',readDaily);
    if(automatic)void readDaily();
  }
  function retentionPanel(query,ticket){
    const panel=node('details','','day-retention-panel'),heading=node('summary','日明细保留评估'),form=node('form','','retention-preview-form'),label=node('label','保留最近完整自然周'),weeks=node('select',''),button=node('button','评估','secondary'),output=node('div','');
    for(const count of [1,4,12,52]){const option=node('option',count+' 周');option.value=String(count);weeks.append(option);}label.append(weeks);button.type='submit';form.append(label,button);panel.append(heading,node('p','当前自然周始终保留。这里只评估期限和正文大小，不执行删除。','muted small'),form,output);el('weekly-detail').append(panel);
    const size=value=>value===null?'不可用':(value/1024).toLocaleString('zh-CN',{maximumFractionDigits:1})+' KB';
    const names={within_retention:'保留期内',review_required:'已到期，待依赖核对',summary_missing:'缺少日汇总，保留明细',intervals_missing:'明细不可用'};
    form.addEventListener('submit',async event=>{
      event.preventDefault();if(isBusy() || ticket!==version || chosen?.id!==query.id)return;
      lock(true);weeks.disabled=true;button.disabled=true;output.replaceChildren(node('p','正在评估…','muted'));
      try{
        const result=await(await request('weekly/read',{...query,source:'daily_retention_preview',keep_completed_weeks:Number(weeks.value)})).json();
        if(ticket!==version || chosen?.id!==query.id)return;
        if(result.node_id!==query.node_id || result.deletion_enabled!==false || result.dependencies_assessed!==false)throw Error('Retention assessment scope differs');
        const list=node('ul','','retention-preview-days');
        for(const day of result.days){const row=node('li','');row.append(node('strong',day.day),node('span',names[day.state]),node('small','明细 '+size(day.interval_body_bytes)+' · 汇总 '+size(day.summary_body_bytes),'muted'));const refs=result.references?.[day.snapshot_id];if(refs){const labels=[...(day.completed_build_seal?['构建凭证']:[]),...(refs.historical_policy_samples?['策略样本 '+refs.historical_policy_samples]:[]),...(refs.legacy_weekly_reports?['固定周报 '+refs.legacy_weekly_reports]:[])];row.append(node('span','已核对引用：'+(labels.join(' · ') || '未发现这三类引用'),'day-reference-note muted'));}list.append(row);}
        output.replaceChildren(node('p','保留边界 '+result.retain_from+' · '+result.timezone+'；更早明细需先核对依赖。','muted small'),list,node('p','历史引用需保留相应审计资料；未发现这三类引用也不代表已获删除许可。正文大小不包含索引等开销。','muted small'));
      }catch(error){if(ticket===version)output.replaceChildren(node('p',error.message,'error'));}
      finally{if(ticket===version){weeks.disabled=false;button.disabled=false;lock(false);}}
    });
  }

  async function open(item,input){if(isBusy())return;const ticket=version;lock(true);message('正在读取周报…');try{await openItem(item,input,ticket);if(ticket===version)message('');}catch(error){if(ticket===version){el('weekly-detail').hidden=true;chosen=null;message(error.message,true);}}finally{if(ticket===version)lock(false);}}
  async function load(more=false,review=null,automatic=false,linkedDay=null){
    if(!automatic && isBusy())return;
    if(!automatic)lock(true);
    message('正在读取已保存的周报…');
    if(!more)reset();
    const ticket=version;
    const {owner_id,...base}=selection();const input=more && selectedQuery ? selectedQuery:{...base,limit:16};
    if(!more && plansAvailable()){
      void request('weekly/plans',{node_id:input.node_id,mode:input.mode})
        .then(response=>response.json())
        .then(page=>{if(ticket===version)renderPlans(page);})
        .catch(()=>{if(ticket===version)renderPlans(null);});
    }
    const sources=[...(recordedReportsAvailable()?['recorded']:[]),...(dailyReportsAvailable()?['daily_rollups']:[])].filter(source=>!more || cursor[source]);
    try {
      const pages=await Promise.all(sources.map(async source=>({source,page:await(await request('weekly/query',{...input,source,...(more?{before:cursor[source]}:{})})).json()})));
      if(ticket!==version)return;selectedQuery=input;
      for(const {source,page} of pages){cursor[source]=page.next_cursor;for(const item of page.items)directory.set(source+'/'+item.id,{...item,source});}
      const ordered=[...directory.values()].sort((a,b)=>b.week.localeCompare(a.week) || a.source.localeCompare(b.source) || b.id.localeCompare(a.id));
      el('weekly-list').replaceChildren(...ordered.map(item=>{const li=node('li',''),button=node('button','');button.type='button';button.dataset.report=item.id;button.dataset.source=item.source;button.setAttribute('aria-current',String(chosen?.id===item.id && chosen?.source===item.source));button.append(node('strong',item.week+' 当周'),node('span',item.coverage?coverage[item.coverage]:'已记录用量','coverage-badge '+(item.coverage || '')),node('small',directoryAmount(item)));button.addEventListener('click',()=>open(item,input));li.append(button);return li;}));
      el('weekly-empty').hidden=ordered.length!==0;el('weekly-more').hidden=!Object.values(cursor).some(Boolean);
      el('weekly-directory').hidden=false;
      if(review){
        await openItem({id:review.id,source:'daily_rollups'},input,ticket,review);
      }else if(!more && ordered.length)await openItem(ordered[0],input,ticket,null,linkedDay);
      if(ticket===version){
        // A single selected week already has its own title, period, total and coverage.
        el('weekly-directory').hidden=el('weekly-more').hidden && (!ordered.length ||
          (ordered.length===1 && chosen?.id===ordered[0].id && chosen.source===ordered[0].source));
        message('');
      }
    }catch(error){if(ticket===version)message(error.message,true);}finally{if(ticket===version && !automatic)lock(false);}
  }
  async function download(kind){if(isBusy() || !chosen)return;const ticket=version,input={...chosen};lock(true);try{const blob=await (await request(`weekly/${kind}`,input)).blob();if(ticket!==version)return;const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=`aris-weekly-usage.${kind==='report' ? 'html':'csv'}`;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message('已导出这份保存的周报。');}catch(error){if(ticket===version)message(error.message,true);}finally{if(ticket===version)lock(false);}}
  let combined = null;
  let combinedVersion = 0;
  const combinedDate = el('combined-week-date');
  const coverage = {complete:'完整', partial:'部分覆盖', unknown:'未知', missing:'待生成'};

  function clearCombined() {
    combinedVersion++;
    combined = null;
    el('combined-week-result').hidden = true;
    el('combined-week-exports').hidden = true;
    el('combined-week-nodes').replaceChildren();
    el('combined-week-summary').textContent = '';
  }

  function configureCombined(available, timezone) {
    clearCombined();
    el('combined-week-panel').open = false;
    el('combined-week-panel').hidden = !available;
    el('open-combined-weekly').hidden = !available;
    if (!available) return;
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone:timezone, year:'numeric', month:'2-digit', day:'2-digit',
    }).formatToParts(new Date());
    const fields = Object.fromEntries(parts.map(part => [part.type, part.value]));
    const monday = new Date(`${fields.year}-${fields.month}-${fields.day}T00:00:00Z`);
    monday.setUTCDate(monday.getUTCDate() - ((monday.getUTCDay() + 6) % 7) - 7);
    combinedDate.value = monday.toISOString().slice(0, 10);
  }

  async function readCombined(event) {
    event.preventDefault();
    if (isBusy() || el('combined-week-panel').hidden) return;
    clearCombined();
    const ticket = combinedVersion;
    const input = {source:'combined_daily_rollups', week:combinedDate.value};
    lock(true);
    message('正在读取全部节点周报…');
    try {
      const report = await (await request('weekly/read', input)).json();
      if (ticket !== combinedVersion) return;
      const present = report.nodes.some(value => value.report_id);
      const amount = value => value === null ? '未知' : hours(value);
      el('combined-week-summary').textContent = present
        ? `${report.week} 起 · ${report.timezone} · ${coverage[report.coverage]} · 已核实合计 ${amount(report.verified_usage_microseconds)} GPU 小时 · 完整用量 ${amount(report.total_usage_microseconds)}`
        : `${report.week} 起 · ${report.timezone} · 这周还没有保存的节点周报。`;
      el('combined-week-nodes').replaceChildren(...report.nodes.map(value => {
        const row = node('tr', '');
        const title = node('th', value.node_id);
        title.scope = 'row';
        row.append(title, node('td', coverage[value.coverage]),
          node('td', amount(value.verified_usage_microseconds), 'number'),
          node('td', amount(value.verified_retained_gap_microseconds), 'number'));
        return row;
      }));
      if (present) combined = {...input, expected_fingerprint:report.fingerprint};
      el('combined-week-exports').hidden = !present;
      el('combined-week-result').hidden = false;
      message('');
    } catch (error) {
      if (ticket === combinedVersion) message(error.message, true);
    } finally {
      if (ticket === combinedVersion) lock(false);
    }
  }

  async function downloadCombined(kind, extension) {
    if (isBusy() || !combined) return;
    const ticket = combinedVersion;
    const input = combined;
    lock(true);
    try {
      const blob = await (await request(`weekly/${kind}`, input)).blob();
      if (ticket !== combinedVersion) return;
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `aris-combined-week-${input.week}.${extension}`;
      link.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
      message('已导出全部节点周报。');
    } catch (error) {
      if (ticket === combinedVersion) message(error.message, true);
    } finally {
      if (ticket === combinedVersion) lock(false);
    }
  }

  el('combined-week-form').addEventListener('submit', readCombined);
  combinedDate.addEventListener('change', clearCombined);
  el('combined-week-html').addEventListener('click', () => downloadCombined('report', 'html'));
  el('combined-week-csv').addEventListener('click', () => downloadCombined('csv', 'csv'));
  el('weekly-more').addEventListener('click',()=>load(true));el('weekly-report').addEventListener('click',()=>download('report'));el('weekly-csv').addEventListener('click',()=>download('csv'));
  return {get active(){return active;},set active(value){active=value;if(!value)window.arisReportCorrections?.pause();},load,reset,configureCombined};
};
