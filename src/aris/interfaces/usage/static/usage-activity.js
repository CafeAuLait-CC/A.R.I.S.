"use strict";
window.createActivityUsage = ({el:$, request, lock, message, isBusy, selection, timezone}) => {
  let reading=null;
  let active=false, report=null, offset=0, generation=0, windowEnd=null, historyCeiling=null;
  const size=32;
  let historyCursor=null,historyLoaded=false,historyCount=0;
  let samplingCursor=null,samplingLoaded=false,samplingCount=0;
  let presenceCursor=null,presenceLoaded=false,presenceCount=0;
  const text=(tag,value,cls)=>{const item=document.createElement(tag);item.textContent=value;if(cls)item.className=cls;return item;};
  const states={reported_busy:'有计算进程',reported_idle:'无计算进程',unknown:'未知'};
  const reasons={PROCESSES_REPORTED:'有计算进程',NO_COMPUTE_PROCESSES_REPORTED:'无计算进程',COMPONENT_TIME_STALE:'组件采样陈旧',GPU_OBSERVATION_UNAVAILABLE:'GPU 采集不可用',NOT_IN_REPORTED_INVENTORY:'未出现在该次 GPU 清单',COMPUTE_OBSERVATION_UNAVAILABLE:'计算进程采集不可用',SOURCE_CLOCK_REGRESSION:'原采样时钟回拨',SAME_TIME_FACT_CONFLICT:'同一时点事实冲突'};
  const boundaries={RANGE_START:'本批首次采样',SAMPLE_GAP:'采样间隔超限',CLOCK_OR_FACT_CONFLICT:'时钟或事实冲突',OBSERVATION_CHANGED:'状态、归属或质量变化'};
  const hardware=window.createHardwarePreview({el:$,text,stamp});
  function stamp(value){return new Intl.DateTimeFormat('zh-CN',{timeZone:timezone(),month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false}).format(new Date(value));}
  function reset(keepWindow=false){if(!keepWindow){windowEnd=null;historyCeiling=null;}hardware.reset();generation++;resetHistory();report=null;offset=0;$('activity-data').hidden=true;$('activity-rows').replaceChildren();$('activity-gaps').replaceChildren();$('activity-gpu').replaceChildren(new Option('全部 GPU',''));['title','range','quality','sequences','retention','rule','fingerprint','page-note','packets','packet-note','frames','cache-note','groups','coverage'].forEach(id=>$(`activity-${id}`).textContent='');$('activity-evidence')?.removeAttribute('open');navigation(false);}
  function resetHistory(){historyCursor=null;historyLoaded=false;historyCount=0;$('reporting-history').open=false;$('reporting-history-list').replaceChildren();$('reporting-history-current').textContent='';$('reporting-history-note').textContent='展开后查看已保存的异常记录。';$('reporting-history-older').hidden=true;resetSampling();}
  function resetSampling(){samplingCursor=null;samplingLoaded=false;samplingCount=0;$('sampling-history').open=false;$('sampling-history-list').replaceChildren();$('sampling-history-note').textContent='展开后查看已保存的采集故障与恢复。';$('sampling-history-older').hidden=true;resetPresence();}
  function resetPresence(){presenceCursor=null;presenceLoaded=false;presenceCount=0;$('presence-history').open=false;$('presence-history-list').replaceChildren();$('presence-history-note').textContent='展开后查看已保存的设备缺席与重新出现记录。';$('presence-history-older').hidden=true;}
  async function loadPresence(more=false){
    if(isBusy() || !active)return;
    const ticket=generation,input={view:'gpu_presence_history',node_id:selection(),limit:16,...(more && presenceCursor ? presenceCursor:{})};
    lock(true);message('正在读取设备历史…');
    try{
      const result=await(await request('activity/query',input)).json();if(ticket!==generation || !active)return;
      if(!more){$('presence-history-list').replaceChildren();presenceCount=0;}
      const outcomes={ongoing:'尚未确认重新出现',recovered:'已重新出现',observation_gap:'观测中断，之后状态未知'};
      const cards=result.items.map(item=>{const card=text('li','');card.append(text('strong',`GPU ${item.index} 未出现在采样列表 · ${outcomes[item.outcome] || '状态未知'}`),text('p',`最后出现 ${stamp(item.previous_present_at)} · 首次缺席 ${stamp(item.first_missing_at)} · 最后缺席 ${stamp(item.last_missing_at)}`),text('p',`${item.independent_missing} 次独立有效采样未出现${item.recovered_at ? ` · 重新出现 ${stamp(item.recovered_at)}`:''}${item.observation_lost_at ? ` · 观测中断 ${stamp(item.observation_lost_at)}`:''}`,'muted'));return card;});
      $('presence-history-list').append(...cards);presenceCount+=cards.length;presenceLoaded=true;
      presenceCursor=result.next_before_seq && result.next_before_gpu_uuid ? {before_seq:result.next_before_seq,before_gpu_uuid:result.next_before_gpu_uuid}:null;
      $('presence-history-older').hidden=!presenceCursor;
      $('presence-history-note').textContent=!result.tracking_started ? `${result.node_id} · 尚未开始记录设备缺席历史。` : `${result.node_id} · ${presenceCount ? `已显示 ${presenceCount} 条记录`:'暂无已保存的设备缺席记录'}${result.last_confirmed_at ? ` · 已核对至 ${stamp(result.last_confirmed_at)}`:' · 等待可核对的 GPU 采样'}`;
      message('');
    }catch(error){if(ticket===generation){$('presence-history-list').replaceChildren();presenceCursor=null;presenceLoaded=false;presenceCount=0;$('presence-history-older').hidden=true;$('presence-history-note').textContent='设备缺席历史未加载。';message(error.message,true);}}finally{if(ticket===generation)lock(false);}
  }
  $('presence-history').addEventListener('toggle',()=>{if($('presence-history').open && !presenceLoaded)loadPresence();});
  $('presence-history-refresh').addEventListener('click',()=>loadPresence());
  $('presence-history-older').addEventListener('click',()=>loadPresence(true));
  async function loadSampling(more=false){
    if(isBusy() || !active)return;
    const ticket=generation,input={view:'gpu_sampling_history',node_id:selection(),limit:16,...(more && samplingCursor ? {before_seq:samplingCursor}:{})};
    lock(true);message('正在读取采集异常…');
    try{
      const result=await(await request('activity/query',input)).json();if(ticket!==generation || !active)return;
      if(!more){$('sampling-history-list').replaceChildren();samplingCount=0;}
      const outcomes={ongoing:'尚未确认恢复',recovered:'已确认恢复',observation_gap:'观测中断，恢复时间未知'};
      const cards=result.items.map(item=>{const card=text('li','');card.append(text('strong',`GPU 采集失败 · ${outcomes[item.outcome] || '状态未知'}`),text('p',`首次异常 ${stamp(item.first_error_at)} · 最后异常 ${stamp(item.last_error_at)}`),text('p',`${item.independent_errors} 次独立异常采样${item.recovered_at ? ` · 恢复 ${stamp(item.recovered_at)}`:''}`,'muted'));return card;});
      $('sampling-history-list').append(...cards);samplingCount+=cards.length;samplingCursor=result.next_before_seq;samplingLoaded=true;
      $('sampling-history-older').hidden=!samplingCursor;
      $('sampling-history-note').textContent=samplingCount ? `${result.node_id} · 已显示 ${samplingCount} 条故障 · 查询于 ${stamp(result.read_at)}`:`${result.node_id} · 暂无已保存的 GPU 采集故障。`;
      message('');
    }catch(error){if(ticket===generation){$('sampling-history-list').replaceChildren();samplingCursor=null;samplingLoaded=false;samplingCount=0;$('sampling-history-older').hidden=true;$('sampling-history-note').textContent='采集故障历史未加载。';message(error.message,true);}}finally{if(ticket===generation)lock(false);}
  }
  $('sampling-history').addEventListener('toggle',()=>{if($('sampling-history').open && !samplingLoaded)loadSampling();});
  $('sampling-history-refresh').addEventListener('click',()=>loadSampling());
  $('sampling-history-older').addEventListener('click',()=>loadSampling(true));
  function interval(start,end){const seconds=(new Date(end)-new Date(start))/1000;if(seconds<0)return '时间顺序异常';if(seconds<60)return `${seconds.toLocaleString('zh-CN',{maximumFractionDigits:1})} 秒`;if(seconds<3600)return `${(seconds/60).toLocaleString('zh-CN',{maximumFractionDigits:1})} 分钟`;return `${(seconds/3600).toLocaleString('zh-CN',{maximumFractionDigits:2})} 小时`;}
  async function loadHistory(more=false){
    if(isBusy() || !active)return;
    const ticket=generation,input={view:'reporting_history',node_id:selection(),limit:16,...(more && historyCursor ? {before_seq:historyCursor}:{})};
    lock(true);message('正在读取上报异常…');
    try{
      const result=await(await request('activity/query',input)).json();if(ticket!==generation || !active)return;
      if(!more){$('reporting-history-list').replaceChildren();historyCount=0;}
      const current=result.current_reception;
      const receptionNames={not_assessed:'当前接收状态尚未评估。',no_open_gap:'暂无进行中的报告接收中断记录。',catching_up:'新报告正在核对，当前中断状态暂不可判定。',clock_uncertain:'接收时间顺序异常，当前中断状态暂不可判定。'};
      $('reporting-history-current').textContent=current?.state==='receiving_silence' && current.last_received_at
        ? `尚未恢复的报告接收中断 · 最后接收 ${stamp(current.last_received_at)} · 已 ${interval(current.last_received_at,current.read_at)}。原因尚不能确定。`
        : (receptionNames[current?.state] || receptionNames.not_assessed);
      const cards=result.items.map(item=>{const card=text('li','');card.append(text('strong',[item.large_report_interval?'报告间隔较长':'',item.large_received_interval?'收包间隔较长':''].filter(Boolean).join(' · ')),text('p',`报告 ${stamp(item.report_start_at)} → ${stamp(item.report_end_at)} · ${interval(item.report_start_at,item.report_end_at)}`),text('p',`接收 ${stamp(item.received_start_at)} → ${stamp(item.received_end_at)} · ${interval(item.received_start_at,item.received_end_at)}`,'muted'));return card;});
      $('reporting-history-list').append(...cards);historyCount+=cards.length;historyCursor=result.next_before_seq;historyLoaded=true;
      $('reporting-history-older').hidden=!historyCursor;
      $('reporting-history-note').textContent=historyCount ? `${result.node_id} · 已显示 ${historyCount} 条异常 · 查询于 ${stamp(result.read_at)}`:`${result.node_id} · 暂无已保存的上报异常记录。`;
      message('');
    }catch(error){if(ticket===generation){$('reporting-history-list').replaceChildren();$('reporting-history-current').textContent='当前接收状态未加载。';$('reporting-history-note').textContent='上报异常历史未加载。';$('reporting-history-older').hidden=true;historyCursor=null;historyLoaded=false;historyCount=0;message(error.message,true);}}finally{if(ticket===generation)lock(false);}
  }
  $('reporting-history').addEventListener('toggle',()=>{if($('reporting-history').open && !historyLoaded)loadHistory();});
  $('reporting-history-refresh').addEventListener('click',()=>loadHistory());
  $('reporting-history-older').addEventListener('click',()=>loadHistory(true));
  function retainedFloor(){return BigInt(report?.source_retention?.retired_through_seq || '0');}
  function navigation(value){$('activity-older').disabled=value || !report || BigInt(report.requested_after_seq)<=retainedFloor();$('activity-newer').disabled=value || !report || !historyCeiling || BigInt(report.selected_through_seq)>=BigInt(historyCeiling);$('activity-latest').disabled=value || windowEnd===null;}
  function rows(){if(!report)return;hardware.filter($('activity-gpu').value);const values=report.groups.filter(value=>!$('activity-gpu').value || value.gpu_uuid===$('activity-gpu').value), page=values.slice(offset,offset+size);
    $('activity-rows').replaceChildren(...page.map(group=>{
      const row=document.createElement('tr'),gpu=text('td',group.index===null?'未列入清单':`GPU ${group.index}`);
      gpu.append(text('small',group.model || group.gpu_uuid));
      const status=text('td',states[group.state] || '未知',`activity-state ${group.state}`);
      if(group.state==='unknown')status.append(text('small',reasons[group.reason] || '无法确认状态'));
      const times=text('td',stamp(group.first_compute_observed_at));
      times.append(text('small',stamp(group.last_compute_observed_at)));
      const samples=text('td',`${group.distinct_compute_samples} 次`);
      if(group.repeated_compute_envelopes)samples.append(text('small',`另有 ${group.repeated_compute_envelopes} 次重复上报`));
      const source=text('td',''),detail=text('details','');
      detail.append(text('summary','采样详情'),text('small',boundaries[group.boundary] || group.boundary),
        text('small',reasons[group.reason] || group.reason),
        text('small',`${group.envelopes} 条上报 · seq ${group.first_source.seq}–${group.last_source.seq}`),
        text('small',`上报时间 ${stamp(group.first_source.observed_at)} → ${stamp(group.last_source.observed_at)}`),
        text('small',`GPU ${group.gpu_quality} · Compute ${group.compute_quality}`));
      source.append(detail);
      row.append(gpu,status,times,samples,source);
      return row;
    }));
    $('activity-empty').hidden=values.length!==0;$('activity-page-note').textContent=values.length?`第 ${offset+1}–${offset+page.length} 组，共 ${values.length} 组`:'0 个分组';$('activity-previous').disabled=offset===0;$('activity-next').disabled=offset+size>=values.length;
  }
  function render(){const value=report;hardware.render(value.hardware);$('activity-data').hidden=false;$('activity-packets').textContent=value.source_packets;$('activity-packet-note').textContent=`${value.telemetry_packets} 次设备上报 · ${value.heartbeat_packets} 次心跳`;$('activity-frames').textContent=value.distinct_compute_frames;$('activity-cache-note').textContent=`另有 ${value.repeated_compute_frames} 次重复上报`;$('activity-groups').textContent=value.groups.length;
    const retired=retainedFloor();
    $('activity-retention').hidden=retired===0n || BigInt(value.requested_after_seq)>retired;
    $('activity-retention').textContent=retired>0n?'已到最早保留的采样。更早的用量请查看周报。':'';
    $('activity-title').textContent=`${value.node_id} · 进程状态`;
    const times=value.groups.flatMap(group=>[Date.parse(group.first_compute_observed_at),Date.parse(group.last_compute_observed_at)]).filter(Number.isFinite);
    const period=times.length?`${stamp(Math.min(...times))} – ${stamp(Math.max(...times))}`:'暂无进程采样';
    $('activity-range').textContent=`${period} · 读取于 ${stamp(value.read_at)}`;
    const span=value.selected_through_seq==='0'?'暂无记录':`所选 seq ${BigInt(value.requested_after_seq)+1n}–${value.selected_through_seq}，已读至 ${value.last_read_seq}，最新 ${value.highest_committed_seq}`;
    $('activity-sequences').textContent=span+(retired>0n?`。保留起点 seq ${retired+1n}`:'')+(value.missing_seq?`。缺少 seq ${value.missing_seq}`:'');
    $('activity-coverage').textContent=!value.range_complete?'上报记录有缺口':value.source_packets?'本批上报齐全':'暂无上报';
    $('activity-coverage').className=`coverage-badge ${value.range_complete && value.source_packets?'complete':'partial'}`;
    const notes=[];
    if(value.missing_seq)notes.push('已在缺失记录处停止，后续数据未计入本批。');
    if(value.gaps.length)notes.push(`有 ${value.gaps.length} 处采样间隔超过 ${value.rule.max_gap_seconds} 秒，已分段显示。`);
    if(value.missing_inventory_markers)notes.push(`有 ${value.missing_inventory_markers} 次未检测到先前的 GPU。`);
    if(value.no_target_telemetry)notes.push(`有 ${value.no_target_telemetry} 条上报不含 GPU 数据。`);
    $('activity-quality').textContent=notes.join(' ');
    $('activity-quality').hidden=!notes.length;
    const targets=new Map();value.groups.forEach(group=>{if(!targets.has(group.gpu_uuid))targets.set(group.gpu_uuid,group);});$('activity-gpu').replaceChildren(new Option('全部 GPU',''),...[...targets.values()].map(group=>new Option(`${group.index===null?'GPU':`GPU ${group.index}`} · ${group.model || group.gpu_uuid}`,group.gpu_uuid)));
    $('activity-rule').textContent=`采样间隔超过 ${value.rule.max_gap_seconds} 秒分段。诊断规则 ${value.rule.source_ref} · ${value.rule_fingerprint}`;$('activity-fingerprint').textContent=`原结果 ${value.source_result_fingerprint} · 归档上界 ${value.source_ceiling_fingerprint}`;$('activity-gaps').replaceChildren(...value.gaps.map(gap=>text('li',`采样间隔：seq ${gap.before.seq} (${stamp(gap.before.observed_at)}) → ${gap.after.seq} (${stamp(gap.after.observed_at)})`)));rows();
  }
  function cancel(){
    if(!reading)return false;
    reading.abort();reading=null;
    reset(true);lock(false);message('');
    return true;
  }
  async function load(){
    if(isBusy() || !active)return;
    reset(true);
    const current=generation,input={node_id:selection(),max_messages:Number($('activity-limit').value),through_seq:windowEnd};
    reading=new AbortController();
    lock(true);message('正在读取 GPU 采样…');
    try{
      const result=await(await request('activity/query',input,'application/json',reading)).json();
      if(current!==generation || !active)return;
      report=result;
      if(windowEnd===null || historyCeiling===null)historyCeiling=result.highest_committed_seq;
      render();message('');
    }catch(error){
      if(current===generation){message(error.message,true);$('activity-data').hidden=true;}
    }finally{
      if(current===generation){reading=null;lock(false);}
    }
  }
  $('activity-older').addEventListener('click',()=>{if(isBusy() || !report || BigInt(report.requested_after_seq)<=retainedFloor())return;windowEnd=report.requested_after_seq;load();});
  $('activity-newer').addEventListener('click',()=>{if(isBusy() || !report || !historyCeiling)return;const next=BigInt(report.selected_through_seq)+BigInt($('activity-limit').value);windowEnd=String(next>BigInt(historyCeiling)?BigInt(historyCeiling):next);load();});
  $('activity-latest').addEventListener('click',()=>{if(isBusy())return;windowEnd=null;historyCeiling=null;load();});
  $('activity-gpu').addEventListener('change',()=>{offset=0;rows();});$('activity-limit').addEventListener('change',()=>{if(!active || isBusy())return;reset();void load();});$('activity-previous').addEventListener('click',()=>{offset=Math.max(0,offset-size);rows();});$('activity-next').addEventListener('click',()=>{offset+=size;rows();});
  return {get active(){return active;},set active(value){active=value;},reset,load,cancel,get reading(){return Boolean(reading);},setBusy(value){navigation(value);hardware.setBusy(value);['activity-limit','activity-gpu','activity-previous','activity-next','reporting-history-refresh','reporting-history-older','sampling-history-refresh','sampling-history-older','presence-history-refresh','presence-history-older'].forEach(id=>$(id).disabled=value);if(!value)rows();}};
};
