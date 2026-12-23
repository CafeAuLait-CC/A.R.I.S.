"use strict";
window.ARISPortalPolicyWorkspace = ({$,request,begin,session,held}) => {
  const read=(action,query={})=>request('/internal/members/general',{action,query},'POST',null,'application/vnd.aris.policy+json');
  const text=(tag,value,css)=>{const el=document.createElement(tag);el.textContent=value;if(css)el.className=css;return el;};
  const moment=value=>window.arisClockLabel(session().session?.actor?.timezone || 'UTC').format(value);
  const amount=limit=>limit.kind==='unlimited'?'不限额':(limit.gpu_seconds/3600).toLocaleString('zh-CN',{maximumFractionDigits:6})+' GPU 小时';
  const idleRule=()=>data.effective_idle_reclaim || data.source.spec.idle_reclaim;
  const idleHelp='仅适用于规则生效后开始的预约。每张卡单独判断，利用率持续为 0% 且无 GPU 进程才计时。监控异常或提醒发送失败时不释放。';
  const idleReply='收到提醒后，可选「仍在使用」重新计时、延长一次同等宽限期或立即释放。到期未回应且仍空闲，只释放剩余预约，不停止程序。';
  let data=null,loadedAt=0,generation=0,busy=false,editing=false,historyLoaded=false,nextHistory=null,inputs=[];
  const valid=(stamp,epoch)=>stamp===generation && epoch===session().epoch && Boolean(session().session);
  function message(value,error=false){$('policy-message').textContent=value;$('policy-message').hidden=!value;$('policy-message').classList.toggle('error',error);}
  function controls(){
    const blocked=busy || held();
    $('policy-refresh').disabled=blocked || editing;
    $('policy-refresh').hidden=editing;
    $('quota-policy-edit').hidden=!data?.can_edit || editing;
    $('quota-policy-edit').disabled=blocked;
    for(const el of document.querySelectorAll('#quota-policy-form input,#quota-policy-form button'))el.disabled=blocked || !editing;
    for(const row of inputs)row.value.disabled=blocked || !editing || row.unlimited.checked;
    const enabled=$('quota-idle-enabled').checked;
    $('quota-idle-fields').hidden=!enabled;
    for(const id of ['quota-idle-observe','quota-idle-grace'])$(id).disabled=blocked || !editing || !enabled;
    $('quota-policy-history-more').disabled=blocked;
  }
  function clear(){
    generation++;data=null;loadedAt=0;busy=false;editing=false;historyLoaded=false;nextHistory=null;inputs=[];
    for(const id of ['quota-policy-current','quota-policy-editor','quota-policy-history'])$(id).hidden=true;
    for(const id of ['quota-policy-limits','quota-policy-rules','quota-policy-inputs','quota-policy-history-list'])$(id).replaceChildren();
    $('quota-policy-history').open=false;$('quota-policy-history-more').hidden=true;message('');controls();
  }
  function failure(error){return {PERMISSION_DENIED:'当前账号没有修改配额规则的权限。',CONFLICT:'规则已有更新，请取消修改并刷新后重新核对。',DEPENDENCY_UNAVAILABLE:'当前规则暂时无法读取，请稍后重试。',POLICY_NOT_READY:'当前尚未启用配额策略。',POLICY_NOT_SUPPORTED:'当前规则暂不支持这个修改。'}[error.code] || error.message || '暂时无法保存，请重试。';}
  function render(){
    $('quota-policy-limits').replaceChildren();
    for(const row of data.source.spec.quota.node_limits){const tr=text('tr',''),node=text('th',row.node_id);node.setAttribute('scope','row');tr.append(node,text('td',amount(row.limit)));$('quota-policy-limits').append(tr);}
    const rule=data.source.spec.reservation,rows=[['周期',data.source.spec.timezone==='America/Vancouver'?'温哥华时间每周一重置':'每周一重置 · '+data.source.spec.timezone],['最长预约',rule.max_duration_seconds/3600+' 小时'],['至少提前',rule.min_notice_seconds/60+' 分钟'],['最远提前',rule.max_advance_seconds/86400+' 天'],['同时预约',rule.max_concurrent_gpus+' 张 GPU（所有节点合计）']];
    $('quota-policy-rules').replaceChildren();for(const [key,value] of rows)$('quota-policy-rules').append(text('dt',key),text('dd',value));
    $('quota-policy-updated').textContent='更新于 '+moment(data.changed_at);
    const idle=idleRule(),enabled=idle?.mode==='enabled';
    $('quota-idle-state').textContent=enabled
      ? '空闲 '+idle.observation_seconds/60+' 分钟后发送 Slack 提醒，宽限 '+idle.grace_seconds/60+' 分钟'
      : '已关闭';
    $('quota-idle-description').hidden=!enabled;
    $('quota-idle-description').textContent=enabled?idleHelp+idleReply:'';
    const roles=data.source.spec.role_overrides || [];$('quota-policy-extra').hidden=!roles.length;
    $('quota-policy-extra').textContent=roles.length?'部分角色另有单独限制，修改这里的基础额度会保留这些规则。':'';
    $('quota-policy-current').hidden=false;$('quota-policy-history').hidden=!data.can_edit;
    $('quota-policy-editor').hidden=true;editing=false;inputs=[];
    if(data.needs_runtime_update)message('当前规则需要重新应用。点击修改规则，再保存即可。');
    controls();
  }
  function present(){
    const age=Date.now()-loadedAt;
    if(busy || editing || (data && age>=0 && age<60000))return;
    return open({readOnly:true});
  }
  async function open({afterSave=false,readOnly=false}={}){
    if((busy || (held() && !readOnly)) && !afterSave)return;
    if(editing && !afterSave){message('请先保存或取消当前修改。');return;}
    const stamp=++generation,epoch=session().epoch;busy=true;message('正在读取当前规则…');controls();
    try{
      const current=await read('quota_settings');if(!valid(stamp,epoch))return;
      data=current;loadedAt=Date.now();historyLoaded=false;nextHistory=null;$('quota-policy-history-list').replaceChildren();$('quota-policy-history').open=false;$('quota-policy-history-more').hidden=true;message('');render();
    }catch(error){if(valid(stamp,epoch)){clear();message(failure(error),true);}if(afterSave)throw error;}
    finally{if(valid(stamp,epoch)){busy=false;controls();}}
  }
  function edit(){
    if(!data?.can_edit || busy || held())return;
    inputs=data.source.spec.quota.node_limits.map((row,index)=>{
      const label=text('label',row.node_id+' · 每人每周额度（GPU 小时）'),value=document.createElement('input');
      value.id='quota-policy-amount-'+index;value.type='number';value.min='0';value.max='168000';value.step='any';value.required=true;value.value=row.limit.kind==='limited'?String(row.limit.gpu_seconds/3600):'';label.htmlFor=value.id;label.append(value);
      const choice=text('label','','check'),unlimited=document.createElement('input');unlimited.type='checkbox';unlimited.checked=row.limit.kind==='unlimited';unlimited.setAttribute('aria-label',row.node_id+' 不限额');choice.append(unlimited,text('span','不限额'));unlimited.addEventListener('change',controls);
      const group=text('div','','quota-policy-node-input');group.append(label,choice);return {node:row.node_id,value,unlimited,group};
    });
    $('quota-policy-inputs').replaceChildren(...inputs.map(row=>row.group));
    const rule=data.source.spec.reservation;
    const idle=idleRule();
    $('quota-idle-enabled').checked=idle?.mode==='enabled';
    $('quota-idle-observe').value=String((idle?.observation_seconds ?? 900)/60);
    $('quota-idle-grace').value=String((idle?.grace_seconds ?? 600)/60);
    $('quota-idle-help').textContent='两项均可设置 1–120 分钟的整数。'+idleHelp+idleReply;
    $('quota-policy-duration').value=String(rule.max_duration_seconds/3600);$('quota-policy-notice').value=String(rule.min_notice_seconds/60);$('quota-policy-advance').value=String(rule.max_advance_seconds/86400);$('quota-policy-concurrent').value=String(rule.max_concurrent_gpus);
    editing=true;$('quota-policy-current').hidden=true;$('quota-policy-history').hidden=true;
    $('quota-policy-editor').hidden=false;message('');controls();
    const first=inputs[0];if(first)(first.unlimited.checked?first.unlimited:first.value).focus();
  }
  function cancel(){
    if(!editing || busy || held())return;
    $('quota-policy-inputs').replaceChildren();message('');render();$('quota-policy-edit').focus();
  }
  function number(input,scale,minimum,maximum,label){
    const value=Number(input.value),scaled=value*scale,integer=Math.round(scaled);
    if(!input.value.trim() || !Number.isFinite(value) || !Number.isSafeInteger(integer) || Math.abs(integer-scaled)>0.000001 || integer<minimum || integer>maximum)throw Error(label+'超出范围或精度无效。');
    return integer;
  }
  function values(){
    const reservation={max_duration_seconds:number($('quota-policy-duration'),3600,1,31622400,'最长预约时长'),min_notice_seconds:number($('quota-policy-notice'),60,0,31622400,'最少提前时间'),max_advance_seconds:number($('quota-policy-advance'),86400,0,31622400,'最远提前时间'),max_concurrent_gpus:number($('quota-policy-concurrent'),1,1,128,'并发 GPU 上限')};
    if(reservation.min_notice_seconds>reservation.max_advance_seconds)throw Error('最少提前时间不能超过最远提前时间。');
    const idle_reclaim=$('quota-idle-enabled').checked?{
      mode:'enabled',utilization_below_percent:1,action:'release_reservation',
      observation_seconds:number($('quota-idle-observe'),1,1,120,'连续空闲分钟数')*60,
      grace_seconds:number($('quota-idle-grace'),1,1,120,'宽限分钟数')*60
    }:{mode:'disabled'};
    return {reservation,idle_reclaim,limits:inputs.map(row=>({node_id:row.node,limit:row.unlimited.checked?{kind:'unlimited'}:{kind:'limited',gpu_seconds:number(row.value,3600,0,604800000,row.node+'额度')}})).sort((a,b)=>a.node_id.localeCompare(b.node_id))};
  }
  async function save(event){
    event.preventDefault();if(!data?.can_edit || !editing || busy || held())return;
    const stamp=generation,epoch=session().epoch;let proposed;
    try{proposed=values();}catch(error){message(error.message,true);return;}
    const query={name:data.name,expected_current:data.current,expected_runtime_fingerprint:data.runtime_fingerprint,expected_catalog_version:data.latest_catalog_version,values:proposed};
    busy=true;message('正在核对修改…');controls();
    try{
      const prepared=await read('prepare_quota_settings',query);if(!valid(stamp,epoch))return;
      busy=false;controls();if(prepared.changed===false){message('规则没有变化。');return;}
      begin(prepared.command,prepared.parameters,[],null,{title:prepared.title,lines:prepared.lines});message('');
    }catch(error){if(valid(stamp,epoch)){if(error.status===401 || error.status===403)clear();message(failure(error),true);}}
    finally{if(valid(stamp,epoch)){busy=false;controls();}}
  }
  async function history(more=false){
    if(!data?.can_edit || busy || held() || (historyLoaded && !more))return;
    const stamp=generation,epoch=session().epoch;busy=true;controls();
    try{
      const page=await read('quota_settings_history',{name:data.name,limit:10,...(more?{before_revision:nextHistory}:{})});if(!valid(stamp,epoch))return;
      const list=$('quota-policy-history-list');if(!more)list.replaceChildren();
      for(const row of page.items)list.append(text('p',moment(row.published_at)+' · '+(row.action==='settings_saved'?'规则已保存并生效':row.enabled?'生效配置已更新':'正式配额已停用'),'muted small'));
      if(!list.childElementCount)list.append(text('p','暂无修改记录。','muted small'));
      historyLoaded=true;nextHistory=page.next_before_revision;$('quota-policy-history-more').hidden=!nextHistory;
    }catch(error){if(valid(stamp,epoch))message(failure(error),true);}
    finally{if(valid(stamp,epoch)){busy=false;controls();}}
  }
  $('quota-idle-enabled').addEventListener('change',controls);
  $('policy-refresh').addEventListener('click',()=>open());$('quota-policy-edit').addEventListener('click',edit);$('quota-policy-cancel').addEventListener('click',cancel);$('quota-policy-form').addEventListener('submit',save);
  $('quota-policy-history').addEventListener('toggle',()=>{if($('quota-policy-history').open)history();});$('quota-policy-history-more').addEventListener('click',()=>{if(nextHistory)history(true);});
  return {open,present,clear,controls,saved:async intent=>{if(intent.command==='policy.update_quota_settings')await open({afterSave:true});}};
};
