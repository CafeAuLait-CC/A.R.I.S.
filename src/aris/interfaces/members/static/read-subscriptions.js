"use strict";
window.ARISReadSubscriptions=({$,request,begin,session,held,selection,openUpdatedTemplate})=>{
  const dialog=$('scheduled-query-dialog'),allowed=new Set(['vega.hardware.general','lyra.usage.mine','nova.reservations.mine','nova.quota.mine']);
  let listVersion=0,loading=false,version=0,busy=false,draft=null,cursor=null,next=null,back=[],buttons=[],available=false;
  const resultsDialog=$('scheduled-query-results-dialog');
  let resultsVersion=0,resultsBusy=false,resultPlan=null,resultCursor=null,resultNext=null,resultBack=[];
  const node=(tag,value,css)=>{const e=document.createElement(tag);if(value!==undefined)e.textContent=value;if(css)e.className=css;return e;};
  function initialTime(timeZone,initial){
    draft.timeZone=timeZone;
    draft.initial=initial;
    firstInput.value=window.arisZonedClock(timeZone).format(initial);
  }
  const stamp=(value,tz)=>window.arisClockLabel(tz).format(value);
  let emptyCurrent=false;
  function message(text,error=false,empty=false){
    emptyCurrent=empty;
    const status=$('scheduled-query-status');
    if(status.textContent!==text)status.textContent=text;
    status.classList.toggle('error',error);
  }
  const digest='plugin.aris.own_reminders';
  const digestNote='仅汇总待办数量和最早三条的时间，不含提醒正文。';
  const agenda='plugin.aris.own_agenda';
  const notes=new Map([[digest,digestNote],[agenda,'按开始时间列出前三笔当前或未来的预约，不含预约用途。']]);
  const planNotes=id=>notes.has(id)?[notes.get(id)]:[];
  const supported=manifest=>Boolean(manifest?.permissions?.length && (manifest.plugin_id===digest?
    manifest.permissions.join()==='nova.reminders.mine':manifest.permissions.every(cap=>allowed.has(cap))) && manifest.steps?.every(step=>(!step.run_when || step.run_when==='all_available') && Object.values(step.arguments || {}).every(arg=>arg.source!=='task_result')));
  const call=payload=>request('/internal/members/general',payload,'POST',null,'application/vnd.aris.workspace+json');
  const stable=value=>JSON.stringify(value,(_,item)=>item && typeof item==='object' && !Array.isArray(item)?Object.fromEntries(Object.entries(item).sort(([a],[b])=>a.localeCompare(b))):item);
  const displayParameters=row=>Object.entries(row.parameters || {}).filter(([name])=>name==='node_id' || name==='period').map(([name,value])=>name==='period'?({today:'今天',week:'本周'}[value] || value):value);
  const mode=plan=>plan.notify===undefined?'always':plan.notify;
  const conditions=new Map([
    ['if_idle',{id:'idle',plugin:'plugin.aris.node_status',label:'有空闲 GPU 时才通知',
      help:'仅在计划时间查询，有空闲 GPU 时才发私信。采样过期或无法确认时不发。持续空闲时每次都会通知。'}],
    ['if_upcoming',{id:'agenda',plugin:agenda,label:'有预约时才通知',
      help:'有当前或未来的预约时才发送，包含待确认和回收中的记录。没有预约时只保存结果，已有预约未变化也会在下次查询时通知。'}],
    ['if_pending',{id:'pending',plugin:digest,label:'有待办时才通知',
      help:'每次查询时有待办才发送摘要。没有待办时只保存结果，待办未变化也会在下次查询时通知。'}],
    ['quota_milestones',{id:'quota',plugin:'plugin.aris.own_quota',label:'额度达到 80% 和 100% 时通知',
      help:'仅在计划查询时核对本人本周已核实用量。每周首次达到 80% 和 100% 分别通知，直接用满只发一次。试运行、不限额或依据不足时不发。重新安排会重新计次。'}],
  ]);
  const eligible=plugin=>draft?.manifest?.plugin_id===plugin ||
    (draft?.previous?.source?.plugin_id===plugin && draft.previous.source.revision===0);
  const modeText=plan=>conditions.get(mode(plan))?.label ?? (mode(plan)==='on_change'?'仅摘要变化时通知':'每次查询后通知');
  const upgradeLabel=row=>row.source.version===row.upgrade.source.version?'扩展已重新启用，查询内容不变。':'查询已更新到 '+row.upgrade.source.version+'，查询内容不变。';
  const upgradeReview=row=>[row.name+' · '+row.source.version+' → '+row.upgrade.name+' · '+row.upgrade.source.version,upgradeLabel(row),'按当前版本新建计划，只查询原来的内容。'];
  function validUpgrade(row){
    const current=row.upgrade?.source;
    return current && row.source?.revision>0 && current.plugin_id===row.source.plugin_id && Number.isSafeInteger(current.revision) && current.revision>row.source.revision && /^[a-f0-9]{64}$/.test(current.fingerprint) && typeof current.version==='string' && typeof row.upgrade.name==='string' && row.upgrade.name.length>0;
  }
  const noticeReview=plan=>conditions.get(mode(plan))?.help ?? (mode(plan)==='on_change'?'首次发送。之后仅摘要变化时通知，忽略查询时间。上次未读到结果或明确发送失败时，下次会发送新结果。':'每次查询后通知');
  const notifyHelp=$('scheduled-query-notify-note'),summaryHelp=notifyHelp.textContent;
  function notifyNote(){
    const choice=$('scheduled-query-notify').value;
    notifyHelp.hidden=choice==='always';
    notifyHelp.textContent=conditions.get(choice)?.help ?? summaryHelp;
  }
  function notifyChoices(current){
    for(const {id,plugin} of conditions.values()){
      const option=$('scheduled-query-'+id);
      option.hidden=option.disabled=!eligible(plugin);
    }
    $('scheduled-query-notify').value=current;
    notifyNote();
  }
  const firstInput=$('scheduled-query-first'),untilInput=$('scheduled-query-until');
  const cadence=$('scheduled-query-repeat'),preview=$('scheduled-query-preview');
  const nextWeekday=$('scheduled-query-next-weekday');
  function previewTime(){
    nextWeekday.hidden=true;
    if(!draft)return null;
    const {timeZone,initial}=draft;
    let first,error='',label='';
    untilInput.min='';
    try{first=window.arisZonedClock(timeZone).resolve(firstInput.value,initial);}
    catch(e){error=e.message;}
    if(!error && first.getTime()<Date.now()+60000)error='请选择至少一分钟后的时间。';
    if(!error){
      const anchor=firstInput.value.slice(0,10);
      untilInput.min=anchor;
      if(untilInput.value && untilInput.value<anchor)error='结束日期早于首次查询，请更新日期或清空结束日期。';
      else{
        const plan=window.arisRecurrencePreview(timeZone,first,cadence.value,untilInput.value);
        nextWeekday.hidden=!plan.monday;
        if(plan.monday)error=plan.label;
        else label=plan.label;
      }
    }
    preview.textContent=error || label;
    preview.classList.toggle('error',Boolean(error));
    return error?null:first;
  }
  nextWeekday.addEventListener('click',()=>{
    if(!dialog.open || nextWeekday.hidden || !draft || held() || busy)return;
    const first=window.arisZonedClock(draft.timeZone).resolve(firstInput.value,draft.initial);
    const plan=window.arisRecurrencePreview(draft.timeZone,first,cadence.value,untilInput.value);
    if(plan.monday){firstInput.value=plan.monday;previewTime();}
  });
  function suggestFirst(monday){
    if(!dialog.open || !draft || held() || busy)return;
    firstInput.value=window.arisZonedClock(draft.timeZone).morning(monday);
    previewTime();
  }
  $('scheduled-query-tomorrow').addEventListener('click',()=>suggestFirst(false));
  $('scheduled-query-monday').addEventListener('click',()=>suggestFirst(true));
  for(const field of [firstInput,cadence,untilInput])field.addEventListener('input',()=>{
    $('scheduled-query-editor-status').textContent='';previewTime();
  });
  $('scheduled-query-notify').addEventListener('change',notifyNote);
  function controls(){
    const manifest=available && selection()?.manifest;
    const canSchedule=available && supported(manifest);
    $('workspace-schedule').hidden=!canSchedule;
    if(emptyCurrent){
      const hint=canSchedule?'可点上方“设为定时查询”。':manifest?'当前查询仅支持单次执行。':'';
      message('还没有定时查询。'+hint,false,true);
    }
    for(const id of ['scheduled-query-filter','scheduled-query-refresh'])$(id).disabled=loading || busy || held();
    for(const id of ['workspace-schedule','scheduled-query-monday','scheduled-query-tomorrow','scheduled-query-first','scheduled-query-repeat','scheduled-query-until','scheduled-query-notify','scheduled-query-save'])$(id).disabled=busy || held();
    $('scheduled-query-pages').hidden=!back.length && !next;
    $('scheduled-query-results-pages').hidden=!resultBack.length && resultNext===null;
    $('scheduled-query-previous').disabled=loading || busy || held() || !back.length;
    $('scheduled-query-next').disabled=loading || busy || held() || !next;
    for(const button of buttons)button.disabled=busy || held();
    $('scheduled-query-results-refresh').disabled=resultsBusy || held();
    $('scheduled-query-results-previous').disabled=resultsBusy || held() || !resultBack.length;
    $('scheduled-query-results-next').disabled=resultsBusy || held() || resultNext===null;
  }
  function clear(){
    listVersion++;loading=false;version++;busy=false;draft=null;available=false;cursor=next=null;back=[];buttons=[];
    dialog.close();resultsDialog.close();clearResults();$('scheduled-query-section').hidden=true;$('scheduled-query-browser').hidden=true;
    $('scheduled-query-list').replaceChildren();$('scheduled-query-list').setAttribute('aria-busy','false');
    $('scheduled-query-form').reset();$('scheduled-query-editor-status').textContent='';message('');controls();
  }
  function configure(value){clear();available=Boolean(value);$('scheduled-query-section').hidden=!available;controls();}
  const state=row=>({active:'已安排',paused:'已暂停',stopped:'已停止',completed:'已结束'}[row.state] || '状态暂不可用');
  const reason=code=>({PLUGIN_CHANGED:'查询定义已变化，请重新安排。',PERMISSION_DENIED:'读取权限已变化，请重新安排。',READ_ACCESS_CHANGED:'读取权限或查询定义已变化。',SUBSCRIPTION_NOT_SUPPORTED:'此查询暂不支持定时执行。',READ_DEPENDENCY_UNAVAILABLE:'暂时无法读取，已记录失败。',READ_INTERRUPTED:'执行中断，将有限重试。',OCCURRENCE_EXPIRED:'错过的执行已跳过。'}[code] || '本次查询暂不可用，请稍后查看。');
  const silence={NO_UPCOMING_RESERVATIONS:'没有当前或未来的预约，未发送',ALL_GPUS_BUSY:'所有 GPU 均在使用，未发送',GPU_IDLE_UNKNOWN:'无法确认有空闲 GPU，未发送',NO_PENDING_REMINDERS:'没有待办，未发送',SUMMARY_UNCHANGED:'摘要未变化，未发送',QUOTA_BELOW:'未达到 80%，未发送',QUOTA_ALREADY_NOTIFIED:'本周该档已安排通知，未重复发送',QUOTA_UNAVAILABLE:'没有可核实的正式额度，未发送'};
  const outcome=row=>row.state==='ready' && silence[row.reason] && !row.delivery_state?silence[row.reason]:({pending:'等待读取',running:'正在读取',retry:'读取失败，等待重试',unavailable:'读取未完成',cancelled:'已取消本次读取',skipped:'已跳过'}[row.state] || ({queued:'等待发送',running:'正在发送',delivered:'已发送',failed:'发送失败',uncertain:'发送结果待确认，不会自动重发'}[row.delivery_state] || '结果已保存'));
  async function load(force=false){
    if(!available || $('scheduled-query-browser').hidden || (held() && !force))return;
    const token=++listVersion,epoch=session().epoch,current=()=>token===listVersion && epoch===session().epoch && available && !$('scheduled-query-browser').hidden;
    next=null;buttons=[];$('scheduled-query-list').replaceChildren();
    loading=true;controls();message('正在读取计划…');$('scheduled-query-list').setAttribute('aria-busy','true');
    try{
      const data=await call({intent:'read_workflow_subscriptions',request:{state:$('scheduled-query-filter').value,limit:20,...(cursor?{before:cursor}:{})}});
      if(!current())return;
      if(!Array.isArray(data.subscriptions) || data.subscriptions.length>20)throw Error('Invalid page');
      next=data.next_before;buttons=[];
      const rows=data.subscriptions.map(row=>{
        const card=node('article',undefined,'scheduled-query-record'),heading=node('div',undefined,'scheduled-query-heading');
        const outdated=Boolean(row.upgrade || row.source_issue);
        heading.append(node('h3',row.name),node('span',outdated && row.state==='active'?'需重新安排':state(row),'muted small'));card.append(heading);
        const parameters=displayParameters(row);
        card.append(node('p',[...parameters,window.ARISReminderRuleText(row.repeat),modeText(row)].join(' · '),'muted small'));
        if(row.source_issue==='incompatible'){
          card.append(node('p','查询内容已变化。选择新版会重置模板参数，核对后可新建计划。','small'));
          if(openUpdatedTemplate && row.source?.revision>0 && !row.upgrade){
            const open=node('button','打开新版模板','quiet');open.type='button';buttons.push(open);card.append(open);
            open.addEventListener('click',async()=>{
              const current=()=>epoch===session().epoch && available && buttons.includes(open) && !$('scheduled-query-browser').hidden;
              if(!current() || held() || busy)return;
              busy=true;controls();message('正在读取新版模板…');
              try{
                const shown=await openUpdatedTemplate(row.source,()=>current() && !held(),supported);
                if(current())message(shown===false?'新版查询暂不支持定时安排或已停用，请刷新列表。':'',shown===false);
              }catch(error){if(current())message(error.status===401?'登录已过期，请重新登录。':'暂时无法读取新版模板，请重试。',true);}
              finally{if(current()){busy=false;controls();}}
            });
          }
        }
        else if(row.source_issue || (row.upgrade && !validUpgrade(row)))card.append(node('p','这项查询暂不可用。扩展恢复后请刷新列表。','small'));
        else if(row.upgrade)card.append(node('p',upgradeLabel(row)+' 核对后才能按新版执行。','small'));
        if(!outdated && row.next_due_at)card.append(node('p','下次 '+stamp(row.next_due_at,row.repeat.timezone),'small'));
        if(!outdated && row.reason)card.append(node('p',reason(row.reason),'muted small'));
        const result=row.last_result;
        if(result){
          card.append(node('p',stamp(result.scheduled_for,row.repeat.timezone)+' · '+outcome(result),'muted small'));
          if(result.content){card.append(node('p',result.content.summary,'scheduled-query-summary small'));for(const text of result.content.context || [])card.append(node('p',text,'muted small'));}
          else if(result.reason)card.append(node('p',reason(result.reason),'muted small'));
        }
        if(row.skipped)card.append(node('p','错过的 '+row.skipped+' 次执行已跳过，不会补发积压消息。','muted small'));
        const results=node('button','查询结果','quiet');results.type='button';buttons.push(results);card.append(results);
        results.addEventListener('click',()=>openResults(row));
        if(!outdated || (!row.source_issue && validUpgrade(row))){
          const change=node('button',row.upgrade?'按新版安排':row.state==='active'?'修改安排':'重新安排','quiet');change.type='button';buttons.push(change);card.append(change);
          change.addEventListener('click',()=>edit(row));
        }
        if(['active','paused'].includes(row.state) || (row.state==='completed' && result && (['pending','running','retry'].includes(result.state) || ['queued','running'].includes(result.delivery_state)))){
          const button=node('button','停止','quiet');button.type='button';buttons.push(button);card.append(button);
          button.addEventListener('click',()=>{if(held() || busy)return;begin('plugin.stop_read_subscription',{id:row.id,expected_version:row.version},[],null,{title:'停止定时查询',scope:{type:'global',id:'*'},lines:[row.name,'停止此计划后续的读取和待发摘要。已保存结果保留；已经开始发送的消息可能仍会送达。'],onSaved:()=>load(true)});});
        }
        return card;
      });
      $('scheduled-query-list').replaceChildren(...rows);
      if(rows.length)message('');
      else if($('scheduled-query-filter').value==='history')message('没有已停止或已结束的计划。');
      else if(cursor)message('本页没有计划。请返回上一页。');
      else message('',false,true);
    }catch(error){if(current())message(error.status===401?'登录已过期，请重新登录。':'暂时无法读取计划，请重试。',true);}
    finally{if(current()){loading=false;$('scheduled-query-list').setAttribute('aria-busy','false');controls();}}
  }
  function clearResults(){
    resultsVersion++;resultsBusy=false;resultPlan=null;resultCursor=resultNext=null;resultBack=[];
    $('scheduled-query-results-name').textContent='';$('scheduled-query-results-status').textContent='';
    $('scheduled-query-results-list').replaceChildren();$('scheduled-query-results-list').setAttribute('aria-busy','false');controls();
  }
  function openResults(row){
    if(held() || busy || !available)return;
    clearResults();resultPlan={id:row.id,name:row.name,timezone:row.repeat.timezone};
    $('scheduled-query-results-name').textContent=row.name+' · '+row.repeat.timezone;
    resultsDialog.showModal();loadResults();
  }
  async function loadResults(){
    if(!available || held() || resultsBusy || !resultsDialog.open || !resultPlan)return;
    const plan={...resultPlan},token=++resultsVersion,epoch=session().epoch;
    const current=()=>token===resultsVersion && epoch===session().epoch && available && resultsDialog.open && resultPlan?.id===plan.id;
    resultsBusy=true;controls();$('scheduled-query-results-status').textContent='正在读取已保存结果…';
    $('scheduled-query-results-list').replaceChildren();$('scheduled-query-results-list').setAttribute('aria-busy','true');
    try{
      const data=await call({intent:'read_workflow_subscription_results',request:{id:plan.id,limit:8,...(resultCursor!==null?{before_ordinal:resultCursor}:{})}});
      if(!current())return;
      if(data.subscription_id!==plan.id || data.name!==plan.name || data.timezone!==plan.timezone || !Array.isArray(data.results) || data.results.length>8 || (data.next_before_ordinal!==null && (!Number.isSafeInteger(data.next_before_ordinal) || data.next_before_ordinal<0 || (resultCursor!==null && data.next_before_ordinal>=resultCursor))))throw Error('Saved results page differs');
      resultNext=data.next_before_ordinal;
      const rows=data.results.map(row=>{
        const item=node('article',undefined,'scheduled-query-record'),heading=node('div',undefined,'scheduled-query-heading');
        heading.append(node('h3',stamp(row.scheduled_for,plan.timezone)),node('span',outcome(row),'muted small'));item.append(heading);
        if(row.read_at)item.append(node('p','实际读取于 '+stamp(row.read_at,plan.timezone),'muted small'));
        if(row.content){item.append(node('p',row.content.summary,'scheduled-query-summary small'));for(const text of row.content.context || [])item.append(node('p',text,'muted small'));}
        else if(row.reason)item.append(node('p',reason(row.reason),'muted small'));
        return item;
      });
      $('scheduled-query-results-list').replaceChildren(...rows);
      $('scheduled-query-results-status').textContent=rows.length?'按计划时间由近到远 · 查看于 '+stamp(data.read_at,plan.timezone):'这里还没有保存的执行结果。';
    }catch(error){if(current()){$('scheduled-query-results-status').textContent=error.status===401?'登录已过期，请重新登录。':error.status===403 || error.status===404?'当前账号无法查看这项计划的结果。':'暂时无法读取结果，请重试。';resultNext=null;}}
    finally{if(current()){resultsBusy=false;$('scheduled-query-results-list').setAttribute('aria-busy','false');controls();}}
  }
  async function openQuota(node,current){
    if(!available || busy || held() || !current() || dialog.open)return false;
    const token=version;
    const catalog=await call({intent:'read_workflow_catalog'});
    if(!available || token!==version || busy || held() || !current() || dialog.open)return false;
    const matches=catalog.workflows.filter(item=>item.manifest.plugin_id==='plugin.aris.own_quota');
    const record=matches[0];
    if(matches.length!==1 || !supported(record.manifest) || record.manifest.parameters.length!==1 ||
       record.manifest.parameters[0].name!=='node_id' || record.manifest.permissions.join()!=='nova.quota.mine')return false;
    openDraft({...record,parameters:{node_id:node},labels:['节点：'+node]},'quota_milestones');
    return dialog.open;
  }
  function openDraft(selected,notify){
    if(held() || busy || !available || !supported(selected?.manifest))return;
    if(selected.error){message(selected.error,true);$('scheduled-query-browser').hidden=false;return;}
    version++;draft=structuredClone(selected);$('scheduled-query-form').reset();$('scheduled-query-name').textContent=[draft.manifest.name,...draft.labels].join(' · ');$('scheduled-query-editor-title').textContent='安排定时查询';
    if(notes.has(draft.manifest.plugin_id))$('scheduled-query-name').textContent+=' · '+notes.get(draft.manifest.plugin_id);
    notifyChoices(notify);
    if(notify==='quota_milestones')$('scheduled-query-editor-title').textContent='设置额度提醒';
    initialTime(session().session?.actor?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone,Math.ceil(Date.now()/60000)*60000+5*60000);
    $('scheduled-query-timezone').textContent='时区 '+draft.timeZone+' · 仅通知本人，不调用模型。';
    $('scheduled-query-editor-status').textContent='';previewTime();dialog.showModal();controls();
  }
  function edit(row){
    if(held() || busy || !available || !['active','paused','stopped','completed'].includes(row.state))return;
    version++;draft={previous:structuredClone(row)};$('scheduled-query-form').reset();
    $('scheduled-query-editor-title').textContent=row.upgrade?'按新版安排定时查询':row.state==='active'?'修改定时查询':'重新安排定时查询';
    $('scheduled-query-name').textContent=[row.upgrade?upgradeReview(row)[0]:row.name,...displayParameters(row)].join(' · ');
    if(notes.has(row.source.plugin_id))$('scheduled-query-name').textContent+=' · '+notes.get(row.source.plugin_id);
    notifyChoices(mode(row));
    const next=row.next_due_at && Date.parse(row.next_due_at)>Date.now()+60000?new Date(row.next_due_at):new Date(Date.now()+5*60000);
    initialTime(row.repeat.timezone,next.getTime());$('scheduled-query-repeat').value=row.repeat.frequency;$('scheduled-query-until').value=row.repeat.until || '';
    $('scheduled-query-timezone').textContent='所有时间保持 '+row.repeat.timezone+'。原查询内容保持，已保存结果保留。';
    $('scheduled-query-editor-status').textContent='';previewTime();dialog.showModal();controls();
  }
  async function save(event){
    event.preventDefault();if(held() || busy || !draft || !dialog.open)return;
    const first=previewTime(),frequency=cadence.value,until=untilInput.value;
    if(!first)return;
    const notify=$('scheduled-query-notify').value;
    const condition=conditions.get(notify);
    if(condition?!eligible(condition.plugin):!['always','on_change'].includes(notify))return;
    const captured=structuredClone(draft),epoch=session().epoch,token=++version,current=()=>epoch===session().epoch && token===version && dialog.open && available;
    busy=true;controls();$('scheduled-query-editor-status').textContent='正在核对安排…';
    try{
      if(captured.previous){
        const old=captured.previous,input={notify,previous:{id:old.id,expected_version:old.version},replacement_id:crypto.randomUUID(),first_at:first.toISOString(),repeat:{frequency,timezone:old.repeat.timezone,until:until || null}};
        if(old.upgrade)input.upgrade=old.upgrade;
        const data=await call({intent:'preview_reschedule_read_subscription',request:input});
        if(!current())return;
        const change=data.request,plan=change?.replacement,before=data.previous;
        if(data.command!=='plugin.reschedule_read_subscription' || stable(change.previous)!==stable(input.previous) || before?.id!==old.id || before.version!==old.version || before.name!==old.name || mode(before)!==mode(old) || stable(before.source)!==stable(old.source) || stable(before.parameters)!==stable(old.parameters) || !plan || mode(plan)!==notify || plan.id!==input.replacement_id || stable(change.upgrade)!==stable(old.upgrade) || stable(plan.source)!==stable(old.upgrade?.source || old.source) || stable(plan.parameters)!==stable(old.parameters) || Date.parse(plan.first_at)!==first.getTime() || stable(plan.repeat)!==stable(input.repeat))throw Error('Revised preview differs');
        const review=old.upgrade?upgradeReview(old):[old.name];
        dialog.close();begin(data.command,change,[],null,{title:old.upgrade?'按新版安排定时查询':old.state==='active'?'修改定时查询':'重新安排定时查询',scope:{type:'global',id:'*'},lines:[...review,...planNotes(old.source.plugin_id),'原安排：'+window.ARISReminderRuleText(old.repeat)+' · '+modeText(old),...(!old.upgrade && old.next_due_at?['原下次 '+stamp(old.next_due_at,old.repeat.timezone)]:[]),'新安排：首次 '+stamp(plan.first_at,plan.repeat.timezone),window.ARISReminderRuleText(plan.repeat),noticeReview(plan),'查询内容与本人范围保持。原安排将停止，已保存结果保留；已经开始发送的消息可能仍会送达。'],onSaved:async()=>{$('scheduled-query-filter').value='current';$('scheduled-query-browser').hidden=false;cursor=next=null;back=[];await load(true);}});
        return;
      }
      const input={notify,id:crypto.randomUUID(),workflow:{plugin_id:captured.manifest.plugin_id,version:captured.manifest.version,fingerprint:captured.fingerprint,parameters:captured.parameters},first_at:first.toISOString(),repeat:{frequency,timezone:captured.timeZone,until:until || null}};
      const data=await call({intent:'preview_read_subscription',request:input});
      if(!current())return;
      const plan=data.request;if(data.command!=='plugin.create_read_subscription' || !plan || mode(plan)!==notify || plan.id!==input.id || plan.source?.fingerprint!==captured.fingerprint || plan.source?.plugin_id!==captured.manifest.plugin_id || plan.source?.version!==captured.manifest.version || !Number.isSafeInteger(plan.source?.revision) || plan.source.revision<0 || Date.parse(plan.first_at)!==first.getTime() || stable(plan.parameters)!==stable(captured.parameters) || stable(plan.repeat)!==stable(input.repeat))throw Error('Preview differs');
      dialog.close();begin(data.command,plan,[],null,{title:'创建定时查询',scope:{type:'global',id:'*'},lines:[data.name,...planNotes(captured.manifest.plugin_id),'首次 '+stamp(plan.first_at,plan.repeat.timezone),window.ARISReminderRuleText(plan.repeat),...captured.labels,noticeReview(plan),'每次按你当时的权限查询，通知仅私信本人。不会创建或修改预约。'],onSaved:async()=>{$('scheduled-query-browser').hidden=false;cursor=next=null;back=[];await load(true);}});
    }catch(error){if(current())$('scheduled-query-editor-status').textContent=error.status===409?'计划或查询定义已更新，请关闭、刷新后重试；定义变化需重新选择快捷查询。':error.status===403?'当前账号没有这项查询或投递权限。':error.status===422?'请核对参数、首次时间和结束日期；工作日安排的首次日期须为周一至周五。':'暂时无法核对，请重试。';}
    finally{if(epoch===session().epoch && token===version){busy=false;controls();}}
  }
  $('workspace-schedule').addEventListener('click',()=>openDraft(selection(),'always'));
  $('scheduled-query-close').addEventListener('click',()=>dialog.close());
  $('scheduled-query-results-close').addEventListener('click',()=>resultsDialog.close());
  resultsDialog.addEventListener('close',clearResults);
  $('scheduled-query-results-refresh').addEventListener('click',()=>loadResults());
  $('scheduled-query-results-next').addEventListener('click',()=>{if(!resultsBusy && !held() && resultNext!==null){resultBack.push(resultCursor);resultCursor=resultNext;loadResults();}});
  $('scheduled-query-results-previous').addEventListener('click',()=>{if(!resultsBusy && !held() && resultBack.length){resultCursor=resultBack.pop();loadResults();}});
  dialog.addEventListener('close',()=>{if(dialog.open)return;draft=null;preview.textContent='';untilInput.min='';version++;busy=false;controls();});
  $('scheduled-query-form').addEventListener('submit',save);
  function present(){
    if(!available || loading || busy || held())return;
    $('scheduled-query-browser').hidden=false;
    return load();
  }
  $('scheduled-query-refresh').addEventListener('click',()=>load());
  $('scheduled-query-filter').addEventListener('change',()=>{cursor=next=null;back=[];load();});
  $('scheduled-query-next').addEventListener('click',()=>{if(!loading && !busy && !held() && next){back.push(cursor);cursor=next;load();}});
  $('scheduled-query-previous').addEventListener('click',()=>{if(!loading && !busy && !held() && back.length){cursor=back.pop();load();}});
  return {configure,clear,controls,present,openQuota};
};
