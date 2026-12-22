"use strict";
window.ARISOwnQuota = ({ $, request, session, held, openAlert }) => {
  let nodes=[], version=0, busy=false;
  const text=(tag,value,css)=>{const node=document.createElement(tag);node.textContent=value;if(css)node.className=css;return node;};
  const gpuHours=seconds=>(Number(seconds)/3600).toLocaleString('zh-CN',{maximumFractionDigits:3});
  const hours=value=>value==null?'尚未评估':gpuHours(value)+' GPU 小时';
  const compactHours=value=>value>0 && value<3.6?'< 0.001':gpuHours(value);
  const moment=value=>window.arisClockLabel(session().session.actor.timezone || 'UTC').format(value);
  function status(value,error=false){$('own-quota-status').textContent=value;$('own-quota-status').classList.toggle('error',error);}
  const freshnessMs=60000, requestTimeoutMs=12000;
  let visible=false, weekTimer=null, refreshAt=null;
  function clearWeekTimer(){
    if(weekTimer!==null)clearTimeout(weekTimer);
    weekTimer=null;
  }
  const picker=()=>$('calendar-body').hidden?$('own-quota-node'):$('calendar-node');
  const alertButton=$('own-quota-alert');
  let opening=false;
  function refreshLabel(value){
    const when=Number.isFinite(Date.parse(value?.assessed_at)) ? ' · 上次核对 '+moment(value.assessed_at) : '';
    const button=$('own-quota-refresh');
    button.title='刷新额度'+when;
    button.setAttribute('aria-label',button.title);
  }
  function resetAlert(){
    refreshLabel();
    opening=false;alertButton.hidden=true;alertButton.textContent='设置额度提醒';
  }
  function controls(){
    $('own-quota-refresh').disabled=busy || held();
    alertButton.disabled=busy || opening || held();
  }
  const permitsAlerts=()=>Boolean(openAlert && session().session?.workspace_overview_available && session().session.scheduled_queries_available);
  alertButton.addEventListener('click',async()=>{
    const node=picker().value,token=version,epoch=session().epoch;
    const same=()=>visible && valid(token,epoch) && node===picker().value && !alertButton.hidden;
    const current=()=>same() && nodes.includes(node) && permitsAlerts() && !held();
    if(!current() || opening || busy)return;
    opening=true;status('');alertButton.textContent='正在打开…';controls();
    try{
      if(!await openAlert(node,current) && current())status('暂时无法设置，请稍后重试。',true);
    }catch(error){
      if(current())status(error.status===403?'没有设置额度提醒的权限。':'暂时无法设置，请稍后重试。',true);
    }finally{
      if(same()){opening=false;alertButton.textContent='设置额度提醒';controls();}
    }
  });
  const detailsLink=$('own-quota-details');
  function detailsFor(node){
    const granted=node && session().session?.usage_access?.nodes?.some(item=>item.node_id===node && item.mine);
    detailsLink.hidden=!granted;
    if(granted){
      detailsLink.href='/internal/usage/ui#records?node='+encodeURIComponent(node)+'&period=week';
      detailsLink.setAttribute('aria-label','查看 '+node+' 本人本周用量明细');
    }else detailsLink.removeAttribute('href');
  }
  function leave(){
    detailsFor(null);
    resetAlert();clearWeekTimer();refreshAt=null;visible=false;version++;busy=false;
    $('own-quota-result').replaceChildren();$('own-quota-result').setAttribute('aria-busy','false');
    status('');controls();
  }
  const recent=new Map(), pending=new Map();
  let generation=0;
  function invalidate(){
    generation++;
    for(const entry of pending.values())entry.controller.abort();
    detailsFor(null);
    resetAlert();clearWeekTimer();refreshAt=null;version++;pending.clear();recent.clear();
    busy=false;controls();status('');
    $('own-quota-result').replaceChildren();
    $('own-quota-result').setAttribute('aria-busy','false');
  }
  function clear(){visible=false;invalidate();nodes=[];$('own-quota-panel').hidden=true;$('own-quota-node').replaceChildren();}
  function configure(values){
    clear();nodes=[...new Set(values)];
    $('own-quota-node').replaceChildren(...nodes.map(value=>new Option(value,value)));
  }
  function valid(token,epoch){return token===version && epoch===session().epoch && Boolean(session().session);}
  function boundHours(value,up){
    const {numerator,denominator}=value;
    if(Number.isSafeInteger(numerator) && Number.isSafeInteger(denominator) && denominator>0){
      const scale=BigInt(denominator)*18n;
      return Number((BigInt(numerator)*5n+(up?scale-1n:0n))/scale)/1000;
    }
    return (up?Math.ceil:Math.floor)(Number(numerator)/Number(denominator)/3.6)/1000;
  }
  function render(value,target=$('own-quota-result')){
    target.replaceChildren();
    if(value.state==='not_selected'){target.append(text('p','尚未选择可用策略。','muted'));return;}
    const enforced=value.mode==='enforced';
    const card=text('section','','policy-sample-node');card.append(text('h3',value.node_id+' · '+(enforced?'正式版本 ':'试运行版本 ')+value.source_version));
    if(value.quota_role)card.append(text('p','适用角色例外：'+value.quota_role+'。','muted small'));
    if(enforced)card.append(text('p','新建和延长预约会按预约开始所在周核对额度；本周用满仍可预约下一周。','muted small'));
    card.append(text('p',moment(value.period.start_at)+' – '+moment(value.period.end_at),'muted small'));
    const metrics=text('dl','','own-quota-metrics');
    const exact=value.recorded_weighted_gpu_seconds;
    const balance=value.recorded_balance,remaining=balance?.remaining_upper_bound_gpu_seconds;
    const lower=balance?.captured_remaining_lower_bound_gpu_seconds;
    const range=lower&&remaining?'约 '+boundHours(lower,false).toLocaleString('zh-CN')+' – '+boundHours(remaining,true).toLocaleString('zh-CN')+' GPU 小时':null;
    const unlimited=value.limit?.kind==='unlimited';
    const rows=[['已记录用量',hours(exact===null?null:Number(exact.numerator)/Number(exact.denominator))],['当前周额度',unlimited?'不限额':hours(value.limit?.gpu_seconds)],[unlimited?'剩余额度':range?'剩余额度范围':balance?'剩余额度上限':'完整剩余额度',unlimited?'不限额':range??(remaining?boundHours(remaining,true)+' GPU 小时':'尚未评估')]];
    const coverage=value.period_coverage;
    if(coverage?.verified_short_gaps_included)rows.push(['核实短空档',hours(coverage.own_verified_retained_gap_microseconds===null?null:Number(coverage.own_verified_retained_gap_microseconds)/1000000)],['已核实会话占用',hours(coverage.own_verified_session_microseconds===null?null:Number(coverage.own_verified_session_microseconds)/1000000)]);
    for(const [label,result] of rows){const item=text('div','');item.append(text('dt',label),text('dd',result));metrics.append(item);}card.append(metrics);
    if(balance)card.append(text('p',remaining.numerator===0?'已核实占用已达到当前周额度。':range?'估算范围包含尚未确认的用量，已计入核实短空档；'+(enforced?'提交预约时会再次核对。':'目前仍为试运行，不是预约许可。'):'上限按已核实用量计算；补齐待整理或未知时段后，实际剩余额度可能更少。'+(balance.verified_short_gaps_included?' 已计入核实短空档。':''),'muted small'));
    if(coverage){const expected=Number(coverage.known_gpu_microseconds)+Number(coverage.unknown_gpu_microseconds)+Number(coverage.uncovered_gpu_microseconds)+Number(coverage.pending_gpu_microseconds),pending=Number(coverage.pending_gpu_microseconds),unknown=Number(coverage.unknown_gpu_microseconds);card.append(text('p',(expected>0?'本周节点采样覆盖 '+(Math.floor(Number(coverage.known_gpu_microseconds)/expected*1000)/10)+'%':'暂无已核实覆盖')+' · 待整理 '+hours(pending/1000000)+' · 未知 '+hours(unknown/1000000),'muted small'));if(coverage.uncovered_gpu_microseconds>0)card.append(text('p','未覆盖 '+hours(coverage.uncovered_gpu_microseconds/1000000),'muted small'));if(coverage.session_evidence_state==='partial')card.append(text('p','部分短空档仍待核实。','muted small'));}
    const progress=value.day_progress;
    if(progress)card.append(text('p',progress.processed_until?'今日采样处理至 '+moment(progress.processed_until):'今日数据整理中。','muted small'));
    if(unlimited)card.append(text('p','本节点没有周用量上限。预约仍需通过权限、维护、冲突和并发等检查；使用统计独立记录。','muted small'));
    else if(!balance)card.append(text('p','已记录部分不代表完整实际用量或可预约结论。','muted small'));target.append(card);
  }
  function summary(value,target=$('own-quota-result')){
    target.replaceChildren();
    if(value.state==='not_selected'){target.append(text('span','暂无额度策略'));return;}
    const balance=value.recorded_balance;
    const seconds=x=>x==null?null:Number(x.numerator)/Number(x.denominator);
    const used=seconds(balance?.minimum_used_gpu_seconds??value.recorded_weighted_gpu_seconds);
    const upper=seconds(balance?.remaining_upper_bound_gpu_seconds);
    const lower=seconds(balance?.captured_remaining_lower_bound_gpu_seconds);
    const ceiling=value.limit?.gpu_seconds;
    const unlimited=value.limit?.kind==='unlimited';
    const label=balance?'已核实使用':'已记录用量';
    target.append(text('span',value.node_id+(value.mode==='enforced'?'':' · 试运行'),'muted'));
    const combined=!unlimited && used!==null && ceiling!=null;
    if(combined){
      const usage=text('strong',label+' '+compactHours(used)+' / '+hours(ceiling),'quota-fraction');
      usage.setAttribute('aria-label',label+' '+compactHours(used)+' GPU 小时，本周额度 '+hours(ceiling));
      target.append(usage);
    }else{
      target.append(text('strong',label+' '+hours(used)),text('span',unlimited?'不限额':'额度 '+hours(ceiling)));
    }
    if(!unlimited && used!==null && ceiling>0){
      const bar=document.createElement('progress');
      bar.max=ceiling;bar.value=Math.min(used,ceiling);
      bar.setAttribute('aria-label','本周额度已用比例');
      target.append(bar);
    }
    if(unlimited)return;
    let remaining='剩余额度待核实',precise;
    if(upper===0)remaining='本周额度已用完';
    else if(upper!==null){
      const high=boundHours(balance.remaining_upper_bound_gpu_seconds,true);
      const low=lower===null?null:boundHours(balance.captured_remaining_lower_bound_gpu_seconds,false);
      // Avoid false precision for wide uncertainty ranges. Keep the original
      // outward-rounded values for inspection, and retain precision near zero.
      const wide=low!==null && low>=1 && high-low>=.5;
      const range=(a,b)=>(a===null?'最多剩余 ':a===b?'预计剩余 ':'预计剩余 '+a+' – ')+b+' GPU 小时';
      precise=range(low,high);
      remaining=wide?range(Math.floor(low*10)/10,Math.ceil(high*10)/10):precise;
    }
    const estimate=text('span',remaining,'quota-balance');
    if(precise && precise!==remaining)estimate.title=precise;
    if(upper>0 && (lower===null || upper>lower)){
      const uncertain=balance.captured_uncertainty_gpu_microseconds>0;
      const reason=lower===null?'实际剩余可能更少':uncertain
        ? '节点部分时段待核实，差额未计入已用量'
        : balance.model_weight_basis==='minimum_session_weight'?'不同型号的 GPU 按不同权重计时':'按已核实用量估算';
      const note=text('small',reason,'muted');
      note.title=lower===null?'目前只能按已核实用量估算上限。':
        '较大值只扣除已核实用量，较小值按可能的最高用量估算。';
      estimate.append(note);
    }
    target.append(estimate);
  }
  // Only render a labelled preview while a fresh authorized read is running.
  function currentWeek(value,now){
    return Date.parse(value.period?.start_at)<=now && now<Date.parse(value.period?.end_at);
  }
  function previewable(value,owner,node){
    const now=Date.now(),age=now-Date.parse(value?.assessed_at);
    return value?.owner_id===owner && value?.node_id===node && age>=0 && age<freshnessMs && currentWeek(value,now);
  }
  // Rejoining a request must not restart its 12 second lifetime. Browser timers
  // (including the fetch timeout) may have been suspended in a background tab.
  const freshRead=(entry,now)=>!entry.controller.signal.aborted && now>=entry.started && now-entry.started<requestTimeoutMs;
  function read(node,epoch,owner){
    const current=pending.get(node),started=Date.now();
    if(current && current.epoch===epoch && current.owner===owner && freshRead(current,started))return current;
    current?.controller.abort();
    const entry={epoch,owner,started,controller:new AbortController()};
    entry.promise=request('/internal/members/general',{node_id:node},'POST',null,'application/vnd.aris.own-quota+json',entry.controller)
      .finally(()=>{if(pending.get(node)===entry)pending.delete(node);});
    pending.set(node,entry);
    return entry;
  }
  // Only live reads may supply a brief preview. Stored answers and scheduled
  // reports use renderInto alone, even if they happen to be from this minute.
  function livePreview(){
    const scope=generation,epoch=session().epoch,owner=session().session?.actor.user_id;
    return value=>{
      const node=value?.node_id;
      if(scope!==generation || epoch!==session().epoch || !owner ||
         session().session?.actor.user_id!==owner || value?.owner_id!==owner || !nodes.includes(node))return false;
      const prior=recent.get(node);
      if(value.state==='not_selected'){recent.delete(node);return true;}
      if(previewable(value,owner,node)){
        if(!prior || prior.epoch!==epoch || Date.parse(prior.value.assessed_at)<=Date.parse(value.assessed_at)){
          recent.set(node,{epoch,value});
        }
      }
      return true;
    };
  }
  async function snapshot(node){
    const epoch=session().epoch,owner=session().session?.actor.user_id;
    if(!owner || !nodes.includes(node))return null;
    const remember=livePreview();
    const source=read(node,epoch,owner);
    const value=await source.promise;
    if(!freshRead(source,Date.now()))return null;
    if(epoch!==session().epoch || session().session?.actor.user_id!==owner || !nodes.includes(node) ||
       value.node_id!==node || value.owner_id!==owner)return null;
    if(value.state!=='not_selected' && !currentWeek(value,Date.now()))return null;
    if(!remember(value))return null;
    const strip=text('div','','quota-brief');
    summary(value,strip);
    return {strip,assessedAt:value.assessed_at};
  }
  // Keep this read local to the pending navigation. No preview, DOM update or
  // cache entry until the session recheck succeeds and the calendar is shown.
  function beginNavigation(){
    const node=picker().value,{epoch,session:identity}=session();
    const owner=identity?.actor.user_id;
    if(!owner || !nodes.includes(node) || held())return null;
    const source=read(node,epoch,owner);
    source.promise.catch(()=>{}); // Navigation may be superseded before show().
    return {node,generation,...source};
  }
  async function load(entry=null,retryWeek=true){
    if(!visible)return;
    resetAlert();clearWeekTimer();refreshAt=null;
    const node=picker().value,token=++version,epoch=session().epoch;
    const allowed=nodes.includes(node);
    detailsFor(allowed?node:null);
    $('own-quota-panel').hidden=!allowed && $('own-quota-picker').hidden;
    busy=allowed;controls();
    $('own-quota-result').replaceChildren();$('own-quota-result').setAttribute('aria-busy',String(busy));
    status(allowed?node+' · 正在读取额度…':'');
    if(!allowed)return;
    const owner=session().session.actor.user_id, previous=recent.get(node);
    const now=Date.now();
    const reuse=entry?.node===node && entry.epoch===epoch && entry.owner===owner &&
      entry.generation===generation && freshRead(entry,now);
    if(previous?.epoch===epoch && previewable(previous.value,owner,node)){
      summary(previous.value);refreshLabel(previous.value);status('上次结果 · 正在更新…');
    }else recent.delete(node);
    let nextRefresh=now+freshnessMs;
    const source=reuse?entry:read(node,epoch,owner);
    try{
      refreshAt=source.started+requestTimeoutMs;
      const value=await source.promise;
      if(!valid(token,epoch))return;
      if(!freshRead(source,Date.now()))throw new Error('额度请求已过期');
      if(value.node_id!==node || value.owner_id!==owner || owner!==session().session.actor.user_id)throw new Error('额度范围不一致');
      const end=Date.parse(value.period?.end_at);
      // On a return visit the shared request can predate the navigation.
      // Validate the response period itself, even if navigation began this week.
      const received=Date.now();
      if(value.state!=='not_selected' && !currentWeek(value,received)){
        recent.delete(node);
        if(retryWeek && end<=received)return load(null,false);
        refreshLabel();$('own-quota-result').replaceChildren();
        status('暂时无法核实本周额度，请稍后刷新。',true);
        return;
      }
      if(end>received && end-received<=8*86400000){
        weekTimer=setTimeout(()=>{
          if(!visible || !valid(token,epoch))return;
          if(!document.hidden){void load();return;}
          // Remove last week's figures even when the next read must wait.
          resetAlert();refreshAt=end;
          $('own-quota-result').replaceChildren();
          status('本周额度待更新');
        },end-received+100);
      }
      if(previewable(value,owner,node))recent.set(node,{epoch,value});
      else recent.delete(node);
      nextRefresh=Math.min(source.started+freshnessMs,end>received?end:Infinity);
      summary(value);refreshLabel(value);status('');
      alertButton.hidden=!(permitsAlerts() && value.mode==='enforced' && value.limit?.kind==='limited' && value.limit.gpu_seconds>0);
    }catch(error){
      if(!valid(token,epoch))return;
      // The timeout may settle before the returning tab finishes its session check.
      // Keep that check eligible to retry without waiting for the preview lifetime.
      if(!freshRead(source,Date.now()))nextRefresh=Date.now();
      recent.delete(node);refreshLabel();$('own-quota-result').replaceChildren();
      status(error.status===403?'没有此节点的额度查看权限。':error.status===401?'请重新登录。':'暂时无法读取额度，请重试。',true);
    }finally{
      if(valid(token,epoch)){
        refreshAt=nextRefresh;
        busy=false;$('own-quota-result').setAttribute('aria-busy','false');controls();
      }
    }
  }
  // Called only on a return to this same view after the session check.
  // A suspended tab can miss the week timer or the original fetch timeout.
  function resume(){
    if(!visible || document.hidden || opening || held() || refreshAt===null || Date.now()<refreshAt)return;
    return load();
  }
  function show(entry=null){
    if(!nodes.length)return;
    visible=true;$('own-quota-picker').hidden=!$('calendar-body').hidden;
    return load(entry);
  }
  $('own-quota-refresh').addEventListener('click',load);
  $('own-quota-node').addEventListener('change',load);
  $('calendar-node').addEventListener('change',load);
  function renderInto(target,value){
    if(!session().session || value.owner_id!==session().session.actor.user_id || !nodes.includes(value.node_id))return false;
    if(value.state==='not_selected'){render(value,target);return true;}
    const strip=text('div','','quota-brief'),detail=text('details','','quota-explanation');
    summary(value,strip);
    const explanation=text('div','');
    detail.append(text('summary','查看计算依据'),explanation);
    render(value,explanation);
    target.replaceChildren(strip,detail);
    return true;
  }
  return {beginNavigation,clear,invalidate,livePreview,configure,controls,show,resume,leave,renderInto,snapshot};
};
