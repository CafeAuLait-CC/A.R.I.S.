"use strict";
window.ARISPortalPolicyWorkspace = ({ $, request, begin, session, held }) => {
  const text=(tag,value,css)=>{const node=document.createElement(tag);if(value!==undefined)node.textContent=value;if(css)node.className=css;return node;};
  const read=(action,query={})=>request('/internal/members/general',{action,query},'POST',null,'application/vnd.aris.policy+json');
  const moment=value=>new Date(value).toLocaleString('zh-CN');
  const dateRange=item=>moment(item.start_at)+' – '+moment(item.end_at);
  let data=null, version=0, busy=false, fields=null;
  function message(value,error=false) {$('policy-message').textContent=value;$('policy-message').hidden=!value;$('policy-message').classList.toggle('error',error);}
  function controls() {
    const disabled=busy || held();
    document.querySelectorAll('#policy-panel input,#policy-panel select,#policy-panel button').forEach(node=>node.disabled=disabled);
    if(fields)fields.setBusy(disabled || !data?.editor);
    $('policy-publish').disabled=disabled || !data?.preparedPublication;
    $('policy-approve').disabled=disabled || !data?.preparedApproval;
    $('policy-enforce').disabled=disabled || !data?.preparedEnforcement;
    $('policy-enforcement-disable').disabled=disabled || !data?.preparedDisable;
  }
  function clear() {
    version++;data=null;busy=false;
    if(fields)fields.clear();
    ['policy-versions','policy-source-summary','policy-sample-nodes','policy-publication-history','policy-approval-history','policy-current-usage-results','policy-enforcement-history'].forEach(id=>$(id).replaceChildren());
    ['policy-detail','policy-samples','policy-publication','policy-history','policy-editor','policy-own-approvals','policy-current-usage'].forEach(id=>$(id).hidden=true);
    $('policy-current').textContent='';$('policy-source-json').textContent='';message('');controls();
    $('policy-enforcement').hidden=true;
    $('policy-enforce').textContent='启用所选版本';
  }
  function errorText(error) {
    return {PERMISSION_DENIED:'当前账号没有这项策略权限。',POLICY_REVIEW_INCOMPLETE:'所选历史样本或当前批准尚未满足审核要求。',POLICY_REVIEW_EXPIRED:'审核样本已过期，请选择更新的样本。',POLICY_NOT_SUPPORTED:'这类规则暂未接入试运行。',CONFLICT:'策略或审核状态已变化，请刷新后重新核对。',DEPENDENCY_UNAVAILABLE:'暂时无法读取策略资料，请稍后重试。'}[error.code] || error.message || '暂时无法完成，请重试。';
  }
  function valid(token,epoch) {return token===version && epoch===session().epoch && Boolean(session().session);}
  function initializeFields() {
    if(fields)return;
    fields=window.ARISPolicyFields({$,text,run:async(action)=>{try{await action();if(!$('review-dialog').open)message('预览已更新。');}catch(error){message(errorText(error),true);}},onSubmit:startDraft,onDirty:()=>{$('policy-source-json').textContent='参数正在修改。展开此处时将更新完整规则。';},onApply:value=>{$('policy-source-json').textContent=JSON.stringify(value,null,2);},onDiscard:()=>message('已放弃未保存的参数更改。')});
  }
  function editor(source) {
    initializeFields();data.editor=structuredClone(source);
    if(data.selected)data.editor.metadata.version=Math.max(data.selected.source.metadata.version,data.maximumKnownVersion || 0)+1;
    fields.source(data.editor);$('policy-editor').hidden=false;
    $('policy-source-json').textContent=JSON.stringify(data.editor,null,2);
  }
  function rules(source) {
    const spec=source.spec, rows=[['最长预约',spec.reservation.max_duration_seconds/3600+' 小时'],['最少提前',spec.reservation.min_notice_seconds/60+' 分钟'],['最远提前',spec.reservation.max_advance_seconds/86400+' 天'],['同时使用',spec.reservation.max_concurrent_gpus+' 张 GPU'],['计时权重',spec.gpu_time_weights.default_weight.numerator+' : '+spec.gpu_time_weights.default_weight.denominator],['规则时区',spec.timezone]];
    const weekdays={monday:'周一',tuesday:'周二',wednesday:'周三',thursday:'周四',friday:'周五',saturday:'周六',sunday:'周日'};
    rows.push(['额度周期',spec.quota.window.kind==='calendar_week'?'自然周 · '+weekdays[spec.quota.window.week_starts_on]+'开始':'滚动 7 天']);
    if(spec.quota.scope==='per_node')for(const node of spec.quota.node_limits)rows.push([node.node_id+' 每人额度',node.limit.kind==='limited'?node.limit.gpu_seconds/3600+' GPU 小时':'不限额']);
    for(const role of spec.role_overrides || []){const parts=['优先级 '+role.priority];if(role.limits.quota_limit)parts.push(role.limits.quota_limit.kind==='unlimited'?'不限额':'额度 '+role.limits.quota_limit.gpu_seconds/3600+' GPU 小时');if(role.limits.max_duration_seconds)parts.push('最长 '+role.limits.max_duration_seconds/3600+' 小时');if(role.limits.max_concurrent_gpus)parts.push('并发 '+role.limits.max_concurrent_gpus+' 张 GPU');rows.push(['全局角色 '+role.role,parts.join(' · ')]);}
    if(spec.role_overrides?.length)rows.push(['角色口径','按当前全局绑定取最高优先级一条；历史样本核对基础配额，不推定历史角色。']);
    const list=$('policy-source-summary');list.replaceChildren();for(const [label,value] of rows)list.append(text('dt',label),text('dd',value));
  }
  function choose(prepared) {
    if(!prepared || busy || held())return;
    begin(prepared.command,prepared.parameters,[],null,{title:prepared.title,lines:prepared.lines});
  }
  function catalogue(page,append=false) {
    const target=$('policy-versions');if(!append)target.replaceChildren();
    for(const item of page.versions) {
      const button=text('button','版本 '+item.reference.version,'quiet policy-version');button.type='button';button.dataset.version=String(item.reference.version);button.setAttribute('aria-pressed',String(data?.selected?.source.metadata.version===item.reference.version));
      button.append(text('small',moment(item.created_at),'muted'));
      button.addEventListener('click',()=>open({preferred:{reference:item.reference,fingerprint:item.fingerprint}}));target.append(button);
    }
    data.nextVersion=page.next_after_version;$('policy-more').hidden=!data.nextVersion;
    data.maximumKnownVersion=Math.max(data.maximumKnownVersion || 0,...page.versions.map(item=>item.reference.version));
    if(!target.childElementCount)target.append(text('p','还没有保存的版本。','muted small'));
  }
  function publicationHistory(page,append=false) {
    const list=$('policy-publication-history');if(!append)list.replaceChildren();
    for(const row of page.items) {
      const item=text('div',undefined,'policy-history-row');item.append(text('strong',(row.action==='rollback'?'回退到':'选择')+'版本 '+row.source.version),text('small',moment(row.published_at),'muted'));
      if(page.current && row.revision<page.current.revision && row.source_fingerprint!==page.current.source_fingerprint) {
        const button=text('button','回退到此版本','quiet');button.type='button';button.addEventListener('click',()=>prepareRollback(row));item.append(button);
      }
      list.append(item);
    }
    if(!list.childElementCount)list.append(text('p','尚未选择过试运行版本。','muted small'));
    data.nextHistory=page.next_before_revision;$('policy-history-more').hidden=!data.nextHistory;
  }
  function enforcementHistory(page,append=false) {
    const list=$('policy-enforcement-history');if(!append)list.replaceChildren();
    for(const row of page.items) {
      const item=text('div',undefined,'policy-history-row');item.append(text('strong',row.enabled?'启用版本 '+row.source.version:'停用正式配额'),text('small',moment(row.published_at),'muted'));list.append(item);
    }
    if(!list.childElementCount)list.append(text('p','尚无正式生效记录。','muted small'));
    data.nextEnforcement=page.next_before_revision;$('policy-enforcement-more').hidden=!data.nextEnforcement;
  }
  async function prepareEnforcement(token,epoch) {
    if(!data?.access.can_publish || !data.access.enforcement_requirements_fingerprint)return;
    const active=data.enforcement;
    const currentRequirements=active?.requirements_fingerprint===data.access.enforcement_requirements_fingerprint;
    $('policy-enforcement').hidden=false;
    $('policy-enforcement-current').textContent=active?.enabled?(currentRequirements?'正式生效：版本 ':'已选版本 ')+active.source.version+(currentRequirements?' · '+moment(active.published_at):' · 生效配置待更新'):'正式配额尚未启用；时段、维护和并发上限仍适用。';
    $('policy-enforce').textContent='启用所选版本';
    data.preparedEnforcement=null;data.preparedDisable=null;
    const base={name:data.name,expected_requirements_fingerprint:data.access.enforcement_requirements_fingerprint,expected_current:active?.reference || null};
    if(active?.enabled) {
      try {const prepared=await read('prepare_enforcement',{...base,enabled:false});if(!valid(token,epoch))return;data.preparedDisable=prepared;}
      catch(error){if(valid(token,epoch))$('policy-enforcement-note').textContent=errorText(error);}
    }
    if(!data.selected || data.current?.source_fingerprint!==data.selected.fingerprint){$('policy-enforcement-note').textContent='请先将所选版本设为试运行版本，再核对并启用。';return;}
    if(active?.enabled && active.source_fingerprint===data.selected.fingerprint && active.quota_period_basis==='reservation_start_week'){
      if(currentRequirements){$('policy-enforcement-note').textContent='所选版本已正式生效。';return;}
      $('policy-enforce').textContent='更新生效配置';
    }
    $('policy-enforcement-note').textContent='正在核对正式生效条件…';
    try {const prepared=await read('prepare_enforcement',{...base,...sourceQuery(),enabled:true,expected_shadow:data.current.reference,quota_period_basis:'reservation_start_week'});if(!valid(token,epoch))return;data.preparedEnforcement=prepared;$('policy-enforcement-note').textContent='当前审核与运行配置已核对，点击后确认正式生效。';}
    catch(error){if(valid(token,epoch))$('policy-enforcement-note').textContent=errorText(error);}
  }
  async function moreEnforcements() {
    if(busy || held() || !data?.nextEnforcement)return;
    const token=version,epoch=session().epoch;busy=true;controls();
    try {const page=await read('enforcements',{name:data.name,before_revision:data.nextEnforcement,limit:10});if(valid(token,epoch))enforcementHistory(page,true);}
    catch(error){if(valid(token,epoch))message(errorText(error),true);}finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function open({preferred=null,appendVersions=false,appendHistory=false,refreshStatus=false,afterSave=false}={}) {
    if(held() && !afterSave)return;
    if(fields?.isDirty() && !refreshStatus && !appendVersions && !appendHistory){message('请先保存或放弃当前参数更改，再切换版本。',true);return;}
    const token=++version,epoch=session().epoch,previous=data;
    busy=true;message('正在读取策略资料…');controls();
    try {
      const access=previous && !refreshStatus?previous.access:await read('status');if(!valid(token,epoch))return;
      const name=access.names.includes($('policy-name').value)?$('policy-name').value:access.names[0];
      if(!previous || refreshStatus)$('policy-name').replaceChildren(...access.names.map(value=>new Option(value,value)));
      $('policy-name').value=name;
      if(appendVersions || appendHistory) {
        if(appendVersions){const page=await read('catalog',{name,after_version:previous.nextVersion,limit:20});if(!valid(token,epoch))return;catalogue(page,true);}
        else {const page=await read('publications',{name,before_revision:previous.nextHistory,limit:10});if(!valid(token,epoch))return;publicationHistory(page,true);}
        return;
      }
      data={access,name,selected:null,current:null,enforcement:null,nodes:new Map(),preparedApproval:null,preparedPublication:null,preparedEnforcement:null,preparedDisable:null,editor:null,approvalVersion:0};
      $('policy-enforcement').hidden=true;
      $('policy-sample-nodes').replaceChildren();$('policy-approval-history').replaceChildren();$('policy-current-usage-results').replaceChildren();['policy-detail','policy-editor','policy-samples','policy-own-approvals','policy-current-usage'].forEach(id=>$(id).hidden=true);
      const [page,published,enforced]=await Promise.all([read('catalog',{name,limit:20}),access.can_publish?read('publications',{name,limit:10}):Promise.resolve(null),access.can_publish && access.enforcement_requirements_fingerprint?read('enforcements',{name,limit:10}):Promise.resolve(null)]);if(!valid(token,epoch))return;
      catalogue(page);
      data.current=published?.current || null;
      data.enforcement=enforced?.current || null;if(enforced)enforcementHistory(enforced);
      $('policy-current-usage').hidden=!data.current || !access.current_usage_available;
      $('policy-current-usage-note').textContent=data.current?'按当前试运行版本 '+data.current.source.version+'，仅核对本人的已记录进程驻留量。尚未计入短空档，完整剩余额度尚未评估。':'';
      $('policy-current').textContent=data.current?'当前试运行：版本 '+data.current.source.version+' · '+moment(data.current.published_at):access.can_publish?'尚未选择试运行版本。':'当前账号没有试运行发布权限。';
      $('policy-history').hidden=!access.can_publish;if(published)publicationHistory(published);
      const selected=preferred || (data.current?{reference:data.current.source,fingerprint:data.current.source_fingerprint}:page.versions.length?{reference:page.versions[page.versions.length-1].reference,fingerprint:page.versions[page.versions.length-1].fingerprint}:null);
      if(!selected) {
        if(access.initial_source)editor(access.initial_source);
        $('policy-publication').hidden=true;message('还没有策略版本。可先保存第一份草稿。');return;
      }
      const source=await read('detail',{reference:selected.reference,expected_fingerprint:selected.fingerprint});if(!valid(token,epoch))return;
      data.selected=source;$('policy-detail').hidden=false;$('policy-source-title').textContent=source.source.metadata.name+' · 版本 '+source.source.metadata.version;
      $('policy-source-state').textContent=data.current?.source_fingerprint===source.fingerprint?'当前试运行':'草稿';rules(source.source);editor(source.source);
      for(const button of $('policy-versions').querySelectorAll('button'))button.setAttribute('aria-pressed',String(Number(button.dataset.version)===source.source.metadata.version));
      $('policy-samples').hidden=!access.can_approve;$('policy-approve').hidden=!access.can_approve;
      $('policy-publication').hidden=!access.can_publish;
      await Promise.all([
        ...(access.can_approve?[loadSamples(token,epoch),loadApprovals(token,epoch)]:[]),
        preparePublication(token,epoch),
        prepareEnforcement(token,epoch),
      ]);
      if(valid(token,epoch))message('');
    } catch(error) {
      if(valid(token,epoch)){if(error.status===401 || error.status===403)clear();message(errorText(error),true);}
      if(afterSave && error.status!==401 && error.status!==403)throw error;
    } finally {if(valid(token,epoch)){busy=false;controls();}}
  }
  function sourceQuery() {return {source:{name:data.selected.source.metadata.name,version:data.selected.source.metadata.version},expected_source_fingerprint:data.selected.fingerprint};}
  async function loadApprovals(token,epoch,append=false) {
    const page=await read('approvals',{...sourceQuery(),limit:8,...(append?{before:data.nextApproval}:{} )});if(!valid(token,epoch))return;
    const target=$('policy-approval-history');if(!append)target.replaceChildren();
    for(const approval of page.items) {
      const row=text('div',undefined,'policy-history-row');
      const state=approval.revocation_id?'已撤销':new Date(approval.expires_at)<=new Date(page.as_of)?'已到期':approval.requirements_fingerprint!==data.access.approval_requirements_fingerprint?'审核要求已变化':'已批准';
      const label=text('div');label.append(text('strong',state),text('p','批准于 '+moment(approval.approved_at),'muted small'),text('small',approval.revoked_at?'撤销于 '+moment(approval.revoked_at):'有效期至 '+moment(approval.expires_at),'muted'));row.append(label);
      if(!approval.revocation_id) {
        const button=text('button','撤销本人批准','quiet');button.type='button';button.addEventListener('click',()=>choose({command:'policy.revoke_source_approval',parameters:{...sourceQuery(),approval_id:approval.id,expected_approval_fingerprint:approval.fingerprint,reason:'Own approval retracted from the member policy workspace.'},title:'撤销本人批准',lines:[approval.source.name+' · 版本 '+approval.source.version,'批准时间：'+moment(approval.approved_at),'撤销后，这份批准不再计入后续试运行选择的审核要求。','原批准与已保存的试运行历史仍会保留。']}));row.append(button);
      }
      target.append(row);
    }
    if(!target.childElementCount)target.append(text('p','还没有本人的批准记录。','muted small'));
    data.nextApproval=page.next_cursor;$('policy-approval-more').hidden=!page.next_cursor;$('policy-own-approvals').hidden=false;
  }
  async function moreApprovals() {
    if(busy || held() || !data?.nextApproval)return;
    const token=version,epoch=session().epoch;busy=true;controls();
    try{await loadApprovals(token,epoch,true);}catch(error){if(valid(token,epoch))message(errorText(error),true);}finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function currentUsage() {
    if(busy || held() || !data?.current || !data.access.current_usage_available)return;
    const token=version,epoch=session().epoch;busy=true;controls();$('policy-current-usage-results').replaceChildren();
    $('policy-current-usage-note').textContent='正在核对当前周已记录用量…';
    try {
      const values=await Promise.all(data.access.nodes.map(node_id=>read('current_usage',{name:data.name,node_id,expected_current:data.current.reference})));
      if(!valid(token,epoch))return;
      const hours=value=>Number(value.numerator)/Number(value.denominator)/3600;
      for(const value of values) {
        const card=text('section',undefined,'policy-sample-node');card.append(text('h3',value.node_id));
        if(value.role_context?.selected_role)card.append(text('p','适用角色例外：'+value.role_context.selected_role+'。','muted small'));
        const amount=value.recorded_weighted_gpu_seconds,summary=text('dl',undefined,'policy-rules');
        summary.append(text('dt','已记录用量'),text('dd',amount?hours(amount).toLocaleString('zh-CN',{maximumFractionDigits:3})+' GPU 小时':'暂不可评估'));
        summary.append(text('dt','当前周额度'),text('dd',value.limit?.kind==='limited'?value.limit.gpu_seconds/3600+' GPU 小时':value.limit?.kind==='unlimited'?'不限额':'待评估'));
        const balance=value.recorded_balance,remaining=balance?.remaining_upper_bound_gpu_seconds;
        const lower=balance?.captured_remaining_lower_bound_gpu_seconds;
        const range=lower&&remaining?'约 '+(Math.floor(hours(lower)*1000)/1000).toLocaleString('zh-CN')+' – '+(Math.ceil(hours(remaining)*1000)/1000).toLocaleString('zh-CN')+' GPU 小时':null;
        const unlimited=value.limit?.kind==='unlimited';
        summary.append(text('dt',unlimited?'剩余额度':range?'剩余额度范围':balance?'剩余额度上限':'完整剩余额度'),text('dd',unlimited?'不限额':range??(remaining?hours(remaining).toLocaleString('zh-CN',{maximumFractionDigits:3})+' GPU 小时':'尚未评估')));card.append(summary);
        if(unlimited)card.append(text('p','本节点没有周用量上限。预约仍需通过权限、维护、冲突和并发等检查；使用统计独立记录。','muted small'));
        if(balance)card.append(text('p',remaining.numerator===0?'已核实占用已达到当前周额度。':range?'估算范围包含尚未确认的用量，已计入核实短空档；目前仍为试运行，不是预约许可。':'上限按已核实用量计算；补齐待整理或未知时段后，实际剩余额度可能更少。'+(balance.verified_short_gaps_included?' 已计入核实短空档。':''),'muted small'));
        const progress=value.day_progress;
        if(progress) {
          const stateNote={not_started:'今日数据整理尚未开始',processing:'今日数据整理中',captured:'已保存采样进度',requires_review:'今日数据需要核对',newer_than_usage_read:'数据刚更新，可再次核对'};
          const label=progress.processed_until?'今日采样处理至 '+moment(progress.processed_until):'今日采样处理进度暂不可用';
          card.append(text('p',label+' · '+(stateNote[progress.state] || '暂不可评估')+(progress.has_unknown?'；今日仍有无法确认的时段。':''),'muted small'));
        }
        const coverage=value.period_coverage;
        if(coverage) {
          if(coverage.verified_short_gaps_included) {
            const duration=time=>time===null?'暂不可评估':(time/3600000000).toLocaleString('zh-CN',{maximumFractionDigits:3})+' GPU 小时';
            summary.append(text('dt','核实短空档'),text('dd',duration(coverage.own_verified_retained_gap_microseconds)),text('dt','已核实会话占用'),text('dd',duration(coverage.own_verified_session_microseconds)));
          }
          const known=coverage.known_gpu_microseconds,total=known+coverage.unknown_gpu_microseconds+coverage.uncovered_gpu_microseconds+coverage.pending_gpu_microseconds;
          const labels=['本周节点采样覆盖 '+(total?Math.floor(known*1000/total)/10:0)+'%'];
          for(const [field,label] of [['pending_gpu_microseconds','待整理'],['unknown_gpu_microseconds','未知'],['uncovered_gpu_microseconds','未覆盖']])if(coverage[field]>0)labels.push(label+' '+(coverage[field]/3600000000).toLocaleString('zh-CN',{maximumFractionDigits:3})+' GPU 小时');
          if(coverage.requires_review)labels.push('部分来源需要核对');
          if(coverage.session_evidence_state==='partial')labels.push('部分短空档仍待核实');
          card.append(text('p',labels.join(' · '),'muted small'));
        }
        const explanation={RECORDED_LOWER_BOUND_ONLY:'已记录部分低于额度；这不代表完整用量或可预约结论。',RECORDED_LIMIT_REACHED:'已记录部分已达到额度；试运行尚未实施预约限制。',QUOTA_UNLIMITED:'当前规则未设使用额度上限。',USAGE_METHOD_MISMATCH:'记录使用了不同的计时方法，暂不比较额度。',ROLE_OVERRIDES_NOT_EVALUATED:'此规则还包含角色例外，暂不比较额度。',PERIOD_JUST_STARTED:'新周期刚开始，稍后可再次核对。'};
        if(!balance)card.append(text('p',explanation[value.reason] || '暂不可评估。','muted small'));card.append(text('small','核对于 '+moment(value.assessed_at),'muted'));$('policy-current-usage-results').append(card);
      }
      $('policy-current-usage-note').textContent=values.some(value=>value.period_coverage?.verified_short_gaps_included)?'已记录量为进程驻留；核实短空档和会话占用另列。不扣减配额或改变预约规则。':'仅按当前试运行版本核对本人的已记录进程驻留量。尚未计入短空档，不扣减配额或改变预约规则。';
    }catch(error){if(valid(token,epoch)){$('policy-current-usage-results').replaceChildren();$('policy-current-usage-note').textContent=errorText(error);}}
    finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function loadSamples(token,epoch) {
    const spec=data.selected.source.spec;
    if(spec.quota.scope!=='per_node'){$('policy-approval-note').textContent='当前工作台支持按节点分别设置的使用额度。';return;}
    const end=new Date().toISOString(),start=new Date(Date.now()-30*86400000).toISOString();
    async function loadNode(quota,index) {
      if(!valid(token,epoch))return;
      const node=quota.node_id,card=text('section',undefined,'policy-sample-node');card.append(text('h3',node));$('policy-sample-nodes').append(card);
      if(!data.access.nodes.includes(node)){card.append(text('p','当前账号无权读取此节点的本人样本。','muted small'));return;}
      const [windows,records]=await Promise.all([read('windows',{node_id:node,start_at:start,end_at:end,limit:16}),read('history_records',{...sourceQuery(),node_id:node,limit:8})]);if(!valid(token,epoch))return;
      const record=text('select'),recordId='policy-record-'+index;record.id=recordId;record.setAttribute('aria-label',node+' 已保存审核样本');record.append(new Option('请选择已保存的审核样本',''),...records.items.map(item=>new Option('保存于 '+moment(item.created_at),item.id)));if(records.items.length)record.value=records.items[0].id;
      const label=text('label','已保存审核样本');label.htmlFor=recordId;label.append(record);card.append(label);
      const details=text('details'),summary=text('summary','从统计快照保存新样本'),choices=text('select');choices.setAttribute('aria-label',node+' 统计快照');choices.append(new Option('选择一份固定统计快照',''),...windows.items.map(item=>new Option(dateRange(item),item.selection.snapshot_id)));
      const save=text('button','核对并保存样本','quiet');save.type='button';details.append(summary,choices,save);if(!windows.items.length)details.append(text('p','这个范围没有本人可用的固定统计快照。','muted small'));card.append(details);
      const entry={node,record,records,choices,windows,card,start,end};data.nodes.set(node,entry);
      record.addEventListener('change',()=>prepareApproval(version,session().epoch));
      save.addEventListener('click',()=>prepareSample(entry));
      if(windows.next_cursor) {const more=text('button','更早统计样本','quiet');more.type='button';more.addEventListener('click',()=>moreWindows(entry,more));details.append(more);}
    }
    // At most two nodes / four independent requests in flight.
    for(let offset=0;offset<spec.quota.node_limits.length;offset+=2) {
      await Promise.all(spec.quota.node_limits.slice(offset,offset+2).map((quota,index)=>loadNode(quota,offset+index)));
      if(!valid(token,epoch))return;
    }
    if(valid(token,epoch))await prepareApproval(token,epoch);
  }
  async function moreWindows(entry,button) {
    if(busy || held() || !entry.windows.next_cursor)return;
    const token=version,epoch=session().epoch;busy=true;controls();
    try {const page=await read('windows',{node_id:entry.node,start_at:entry.start,end_at:entry.end,before:entry.windows.next_cursor,limit:16});if(!valid(token,epoch))return;entry.windows.items.push(...page.items);entry.windows.next_cursor=page.next_cursor;entry.choices.append(...page.items.map(item=>new Option(dateRange(item),item.selection.snapshot_id)));button.hidden=!page.next_cursor;}
    catch(error){if(valid(token,epoch))message(errorText(error),true);}finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function prepareSample(entry) {
    if(busy || held())return;
    const item=entry.windows.items.find(value=>value.selection.snapshot_id===entry.choices.value);if(!item){message('请先选择统计快照。',true);return;}
    const token=version,epoch=session().epoch;busy=true;message('正在核对固定样本…');controls();
    try {const prepared=await read('prepare_history',{reference:sourceQuery().source,expected_fingerprint:data.selected.fingerprint,node_id:entry.node,snapshot_id:item.selection.snapshot_id,expected_snapshot_fingerprint:item.selection.expected_snapshot_fingerprint,period_at:item.start_at,expected_implementation_ref:data.access.implementation_ref});if(!valid(token,epoch))return;busy=false;choose(prepared);message('');}
    catch(error){if(valid(token,epoch))message(errorText(error),true);}finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function prepareApproval(token,epoch) {
    if(!data?.access.can_approve)return;
    const generation=++data.approvalVersion;data.preparedApproval=null;controls();
    const quota=data.selected.source.spec.quota;
    const chosen=[...data.nodes.values()].map(entry=>entry.records.items.find(item=>item.id===entry.record.value));
    if(quota.scope!=='per_node' || chosen.length!==quota.node_limits.length || chosen.some(item=>!item)){$('policy-approval-note').textContent='每个节点保存并选择一份审核样本后，即可批准草稿。';return;}
    $('policy-approval-note').textContent='正在核对所选审核样本…';
    try {const prepared=await read('prepare_approval',{...sourceQuery(),expected_requirements_fingerprint:data.access.approval_requirements_fingerprint,history:chosen.map(item=>({node_id:item.node_id,id:item.id,expected_fingerprint:item.fingerprint})).sort((a,b)=>a.node_id<b.node_id?-1:a.node_id>b.node_id?1:0),reason:'Source reviewed from the member policy workspace.'});if(!valid(token,epoch) || generation!==data.approvalVersion)return;data.preparedApproval=prepared;$('policy-approval-note').textContent='样本已核对；点击后仍需明确确认本人批准。';}
    catch(error){if(valid(token,epoch) && generation===data.approvalVersion)$('policy-approval-note').textContent=errorText(error);}finally{if(valid(token,epoch))controls();}
  }
  async function preparePublication(token,epoch) {
    if(!data?.access.can_publish)return;
    data.preparedPublication=null;
    if(data.current?.source_fingerprint===data.selected.fingerprint){$('policy-publish-note').textContent='此版本已被选择为当前试运行版本。';return;}
    $('policy-publish-note').textContent='正在核对当前批准…';
    try {const prepared=await read('prepare_publication',{...sourceQuery(),expected_requirements_fingerprint:data.access.publication_requirements_fingerprint,expected_current:data.current?.reference || null});if(!valid(token,epoch))return;data.preparedPublication=prepared;$('policy-publish-note').textContent='当前批准已满足要求，可以选择此版本试运行。';}
    catch(error){if(valid(token,epoch))$('policy-publish-note').textContent=errorText(error);}
  }
  async function prepareRollback(row) {
    if(busy || held())return;
    const token=version,epoch=session().epoch;busy=true;message('正在核对回退版本的当前审核…');controls();
    try {const prepared=await read('prepare_publication',{source:row.source,expected_source_fingerprint:row.source_fingerprint,expected_requirements_fingerprint:data.access.publication_requirements_fingerprint,expected_current:data.current.reference,rollback_to:row.reference});if(!valid(token,epoch))return;busy=false;choose(prepared);message('');}
    catch(error){if(valid(token,epoch))message(errorText(error),true);}finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function saved(intent) {
    const result=intent.outcome?.result;
    if(fields)fields.clear();
    const preferred=intent.command==='policy.record_draft' && result?.reference?{reference:result.reference,fingerprint:result.fingerprint}:data?.selected?{reference:sourceQuery().source,fingerprint:data.selected.fingerprint}:null;
    await open({preferred,refreshStatus:true,afterSave:true});
  }
  $('policy-refresh').addEventListener('click',()=>{if(fields?.isDirty()){message('请先保存或放弃当前参数更改，再刷新。',true);return;}open({refreshStatus:true});});
  $('policy-name').addEventListener('change',()=>open());
  $('policy-more').addEventListener('click',()=>open({appendVersions:true}));
  $('policy-history-more').addEventListener('click',()=>open({appendHistory:true}));
  $('policy-approval-more').addEventListener('click',moreApprovals);
  $('policy-check-current-usage').addEventListener('click',currentUsage);
  $('policy-publish').addEventListener('click',()=>choose(data?.preparedPublication));
  $('policy-approve').addEventListener('click',()=>choose(data?.preparedApproval));
  $('policy-enforce').addEventListener('click',()=>choose(data?.preparedEnforcement));
  $('policy-enforcement-disable').addEventListener('click',()=>choose(data?.preparedDisable));
  $('policy-enforcement-more').addEventListener('click',moreEnforcements);
  function startDraft(source) {
    if(busy || held())return;
    try {
      const spec=source.spec;
      $('policy-source-json').textContent=JSON.stringify(source,null,2);
      const lines=[source.metadata.name+' · 版本 '+source.metadata.version,
        '规则时区：'+spec.timezone,
        '最长预约 '+spec.reservation.max_duration_seconds/3600+' 小时 · 并发 '+spec.reservation.max_concurrent_gpus+' 张 GPU',
        '至少提前 '+spec.reservation.min_notice_seconds/60+' 分钟 · 最远提前 '+spec.reservation.max_advance_seconds/86400+' 天'];
      if(spec.quota.scope==='per_node')for(const node of spec.quota.node_limits)lines.push(node.node_id+' 每人额度：'+(node.limit.kind==='limited'?node.limit.gpu_seconds/3600+' GPU 小时':'不限额'));
      lines.push('保存草稿不会自动批准或更改当前预约规则。');
      choose({command:'policy.record_draft',parameters:{source,reason:'Policy draft saved from the member policy workspace.'},title:'保存策略草稿',lines});
    }catch(error){message(errorText(error),true);}
  }
  $('policy-json-preview').addEventListener('toggle',()=>{if(!$('policy-json-preview').open || !fields)return;try{$('policy-source-json').textContent=JSON.stringify(fields.build(),null,2);}catch(error){$('policy-source-json').textContent=errorText(error);}});
  return {open,clear,controls,saved};
};
