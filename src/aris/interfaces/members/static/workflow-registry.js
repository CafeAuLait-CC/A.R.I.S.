"use strict";
window.ARISWorkflowDateError = (manifest,parameters) => {
  const dates=new Map();
  for(const parameter of (Array.isArray(manifest?.parameters)?manifest.parameters:[])){
    if(parameter.input_type!=='date')continue;
    const value=parameters[parameter.name] ?? parameter.default;if(value===null || value===undefined || value==='')continue;
    const date=new Date(value+'T00:00:00Z');
    if(typeof value!=='string' || !/^\d{4}-\d{2}-\d{2}$/.test(value) || Number.isNaN(date.getTime()) || date.toISOString().slice(0,10)!==value)return '请为“'+parameter.title+'”选择有效日期（年-月-日）。';
    dates.set(parameter.name,date);
  }
  for(const step of (Array.isArray(manifest?.steps)?manifest.steps:[])){
    const argument=step.arguments?.week;
    if(step.capability==='lyra.reports.weekly.mine' && argument?.source==='parameter' && dates.has(argument.name) && dates.get(argument.name).getUTCDay()!==1)return '周报起始日期请选择周一。';
  }
  return '';
};
window.ARISWorkflowRegistry = ({$,request,begin,session,held,onSaved,renderQuery}) => {
  const media='application/vnd.aris.workspace+json';
  const labels={enabled:'已启用',disabled:'已停用',removed:'已移除'};
  const capabilities={'lyra.reports.daily.mine':'本人已保存日报','lyra.reports.weekly.mine':'本人已保存周报','vega.hardware.general':'GPU 状态','lyra.usage.mine':'我的用量','nova.reservations.mine':'我的预约','nova.reminders.create_preview':'提醒建议','nova.reminders.cancel_preview':'取消提醒建议','nova.reminders.replace_preview':'修改提醒建议','nova.reservations.choices':'可预约设备','nova.reservations.create_preview':'预约建议','nova.quota.mine':'本人额度','nova.reminders.mine':'本人提醒'};
  const queries=['hardware','usage','reservations'];
  const queryLabels={hardware:'GPU 状态',usage:'本人用量',reservations:'本人预约'};
  const trialCapabilities=new Set(['vega.hardware.general','lyra.usage.mine','lyra.reports.daily.mine','lyra.reports.weekly.mine','nova.reservations.mine','nova.quota.mine','nova.reminders.mine']);
  const templates={saved_day:'plugin.aris.personal_saved_day',saved_week:'plugin.aris.personal_saved_week',quota:'plugin.aris.own_quota',reminders:'plugin.aris.own_reminders',reminder:'plugin.aris.quick_reminder',recurring_reminder:'plugin.aris.recurring_reminder',reminder_delay:'plugin.aris.delay_reminder',reminder_cancel:'plugin.aris.cancel_reminder',conference:'plugin.aris.conference_deadline',conference_bundle:'plugin.aris.conference_bundle',booking:'plugin.aris.quick_booking'};
  const fields=['name','id','version','description'];
  const defaults=new Map();
  const defaultRows=new Map();
  let generation=0,busy=false,data=null,selected=null,historyVersion=0,historyNext=null,checkVersion=0,checking=false;
  let trialVersion=0,trialRunning=false,trialDraft=null;
  let transferVersion=0,transferring=false;
  const trialInputs=new Map();
  const node=(tag,text,css)=>{const item=document.createElement(tag);if(text!==undefined)item.textContent=text;if(css)item.className=css;return item;};
  const message=(text,error=false)=>{const item=$('extensions-message');item.textContent=text;item.hidden=!text;item.classList.toggle('error',error);};
  const permitted=()=>Boolean(session().session?.workflow_management_available && session().session.actor.role==='admin');
  const valid=(token,epoch)=>token===generation && epoch===session().epoch && permitted();
  const discard=$('extensions-discard');
  let dirty=false,pendingReplace=null;
  function cancelReplace(){
    pendingReplace=null;
    if(discard.open)discard.close();
  }
  function replaceDraft(action,proceed){
    if(!dirty)return proceed();
    if(discard.open || !permitted() || held())return;
    pendingReplace={proceed,token:generation,epoch:session().epoch};
    $('extensions-discard-note').textContent=action+'会覆盖当前输入。已保存的扩展不受影响。';
    discard.showModal();
  }
  $('extensions-keep').addEventListener('click',cancelReplace);
  discard.addEventListener('cancel',cancelReplace);
  $('extensions-replace').addEventListener('click',()=>{
    const change=pendingReplace;
    cancelReplace();
    if(!change || !valid(change.token,change.epoch) || $('extensions-panel').hidden || held() || busy || trialRunning || transferring)return;
    change.proceed();
    controls();
  });
  const call=payload=>request('/internal/members/general',payload,'POST',null,media);
  const permissionText=manifest=>(manifest.permissions || []).map(value=>capabilities[value] || value).join(' · ');
  function permissionReview(next,previous=null){
    const lines=['所需能力：'+permissionText(next)];
    if(!previous)return lines;
    const before=new Set(previous.permissions || []),after=new Set(next.permissions || []);
    const added=[...after].filter(value=>!before.has(value)),removed=[...before].filter(value=>!after.has(value));
    if(added.length)lines.push('新增能力：'+permissionText({permissions:added}));
    if(removed.length)lines.push('不再申请的能力：'+permissionText({permissions:removed}));
    if(!added.length && !removed.length)lines.push('能力范围与当前版本相同。');
    return lines;
  }
  const stable=value=>JSON.stringify(value,(_,item)=>item && typeof item==='object' && !Array.isArray(item)?Object.fromEntries(Object.entries(item).sort(([a],[b])=>a.localeCompare(b))):item);
  const nextVersion=value=>{
    if(!/^(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$/.test(value))return null;
    const parts=value.split('.').map(Number);
    for(let index=2;index>=0;index--){if(parts[index]<9999){parts[index]++;for(let tail=index+1;tail<3;tail++)parts[tail]=0;return parts.join('.');}}
    return null;
  };
  const editableDefaults=value=>(value.parameters || []).filter(param=>!['date','datetime-local','reservation-device','own-reminder'].includes(param.input_type));
  function originalTemplate(kind){
    const value=data?.builtins.find(item=>item.plugin_id===templates[kind]);
    if(!value)throw Error('模板暂时不可用，请刷新重试。');
    return value;
  }
  function renderDefaults(value=null){
    defaults.clear();defaultRows.clear();$('extensions-defaults').replaceChildren();
    const kind=$('extensions-kind').value;
    const original=kind==='query'?data?.builtins.find(item=>item.plugin_id==='plugin.aris.personal_overview'):(value || originalTemplate(kind));
    if(!original)return;
    for(const param of editableDefaults(original)){
      const label=node('label','默认'+param.title+'（可选）'),input=node(param.choices?.length?'select':'input');
      input.id='extensions-default-'+param.name;label.setAttribute('for',input.id);
      if(param.choices?.length){
        const blank=node('option','使用时填写');blank.value='';input.append(blank);
        for(const choice of param.choices){const option=node('option',param.choice_labels?.[choice] || choice);option.value=choice;input.append(option);}
      }else{input.maxLength=param.max_length;input.type='text';}
      input.value=(value?.parameters.find(item=>item.name===param.name)?.default ?? (value?null:param.default)) || '';label.append(input);$('extensions-defaults').append(label);defaults.set(param.name,input);defaultRows.set(param.name,label);
    }
  }
  function queryOptions(value=null){
    const chosen=value?.steps.map(step=>step.id) || queries.filter(id=>$('extensions-query-'+id).checked);
    const dependencies=Object.fromEntries(chosen.map(id=>[id,value?value.steps.find(step=>step.id===id).depends_on:chosen.filter(other=>other!==id && $('extensions-dep-'+id+'-'+other).checked)]));
    const conditions=Object.fromEntries(chosen.map(id=>[id,value?(value.steps.find(step=>step.id===id).run_when || 'all_available'):($('extensions-when-'+id).value || 'all_available')]));
    for(const id of chosen)if(!['all_available','any_unavailable'].includes(conditions[id]) || (conditions[id]==='any_unavailable' && !dependencies[id].length))throw Error('备用查询需要先选择至少一项前置查询。');
    const number=(id,fallback,min,max)=>{
      const raw=$('extensions-'+id).value.trim(),result=raw?Number(raw):fallback;
      if(!Number.isSafeInteger(result) || result<min || result>max)throw Error('请核对查询次数、执行时间和结果大小上限。');
      return result;
    };
    const options=value?{max_calls:value.max_calls,timeout_seconds:value.timeout_seconds,max_fact_bytes:value.max_fact_bytes}:{max_calls:number('max-calls',chosen.length,Math.max(1,chosen.length),8),timeout_seconds:number('timeout',8,1,8),max_fact_bytes:number('max-fact-bytes',131072,1,131072)};
    const done=new Set();
    while(done.size<chosen.length){const ready=chosen.filter(id=>!done.has(id) && dependencies[id].every(other=>done.has(other)));if(!ready.length)throw Error('查询依赖形成循环，请取消其中一项依赖。');for(const id of ready)done.add(id);}
    return {...options,dependencies,conditions};
  }
  function fillQueryOptions(value=null){
    const chosen=value?.steps.map(step=>step.id) || [];
    for(const id of queries)for(const other of queries.filter(other=>other!==id))$('extensions-dep-'+id+'-'+other).checked=Boolean(value?.steps.find(step=>step.id===id)?.depends_on.includes(other));
    for(const id of queries)$('extensions-when-'+id).value=value?.steps.find(step=>step.id===id)?.run_when || 'all_available';
    $('extensions-max-calls').value=value && value.max_calls!==chosen.length?String(value.max_calls):'';
    $('extensions-timeout').value=String(value?.timeout_seconds ?? 8);$('extensions-max-fact-bytes').value=String(value?.max_fact_bytes ?? 131072);$('extensions-query-options').open=false;
  }
  function compose(header,chosen,kind='query',values={},options=null){
    const original=kind==='query'?data?.builtins.find(item=>item.plugin_id==='plugin.aris.personal_overview'):originalTemplate(kind);
    if(!original || (kind==='query' && (!chosen.length || chosen.some(id=>!queries.includes(id)))))throw Error('请选择至少一种查询。');
    const value=structuredClone(original);
    value.plugin_id=header.plugin_id;value.name=header.name;value.description=header.description;value.version=header.version;
    value.provided_tools=[value.plugin_id+'.run'];
    if(kind!=='query'){
      for(const param of editableDefaults(value))if(Object.hasOwn(values,param.name))param.default=values[param.name] || null;
      return value;
    }
    value.steps=value.steps.filter(step=>chosen.includes(step.id));
    if(value.steps.length!==chosen.length)throw Error('查询模板暂时不可用，请刷新重试。');
    value.permissions=value.steps.map(step=>step.capability);value.provided_tools=[value.plugin_id+'.run'];value.max_calls=value.steps.length;
    const names=new Set(value.steps.flatMap(step=>Object.values(step.arguments).filter(arg=>arg.source==='parameter').map(arg=>arg.name)));
    value.parameters=value.parameters.filter(param=>names.has(param.name));
    for(const param of value.parameters)if(Object.hasOwn(values,param.name)){
      const input=values[param.name] || null;
      if(input!==null && (typeof input!=='string' || input.length>param.max_length || (param.choices.length && !param.choices.includes(input))))throw Error('请核对查询参数默认值。');
      param.default=input;
    }
    if(options){
      if(![options.max_calls,options.timeout_seconds,options.max_fact_bytes].every(Number.isSafeInteger) || options.max_calls<chosen.length || options.max_calls>8 || options.timeout_seconds<1 || options.timeout_seconds>8 || options.max_fact_bytes<1 || options.max_fact_bytes>131072)throw Error('此查询预算需要使用高级 JSON 编辑。');
      value.max_calls=options.max_calls;value.timeout_seconds=options.timeout_seconds;value.max_fact_bytes=options.max_fact_bytes;
      for(const step of value.steps)step.depends_on=queries.filter(other=>(options.dependencies[step.id] || []).includes(other));
      for(const step of value.steps)if(options.conditions[step.id]==='any_unavailable')step.run_when='any_unavailable';
      if(value.steps.some(step=>step.run_when==='any_unavailable')){value.compatible_sdk=2;value.entry='declarative_read_v2';}
    }
    return value;
  }
  function builderValue(){
    const kind=$('extensions-kind').value;
    return compose({plugin_id:$('extensions-id').value.trim(),name:$('extensions-name').value.trim(),description:$('extensions-description').value.trim(),version:$('extensions-version').value.trim()},queries.filter(id=>$('extensions-query-'+id).checked),kind,Object.fromEntries([...defaults].map(([name,input])=>[name,input.value.trim()])),kind==='query'?queryOptions():null);
  }
  function fillBuilder(value){
    const chosen=(value.steps || []).map(step=>step.id);
    let kind=null;
    const values=Object.fromEntries(editableDefaults(value).map(param=>[param.name,param.default]));
    for(const candidate of ['query',...Object.keys(templates)]){
      try{if(stable(compose(value,chosen,candidate,values,candidate==='query'?queryOptions(value):null))===stable(value)){kind=candidate;break;}}catch{}
    }
    if(!kind)throw Error('此清单包含高级设置，请继续使用 JSON 编辑，以保留原有内容。');
    $('extensions-id').value=value.plugin_id;$('extensions-name').value=value.name;$('extensions-version').value=value.version;$('extensions-description').value=value.description;
    $('extensions-kind').value=kind;renderDefaults(value);
    for(const id of queries)$('extensions-query-'+id).checked=chosen.includes(id);
    fillQueryOptions(kind==='query'?value:null);
  }
  function editor(value=null){
    $('extensions-json').value=value?JSON.stringify(value,null,2):'';
    if(value){
      try{fillBuilder(value);$('extensions-mode').value='form';}
      catch{$('extensions-mode').value='json';}
    }else{
      $('extensions-mode').value='form';$('extensions-kind').value='query';renderDefaults();$('extensions-id').value='';$('extensions-name').value='';$('extensions-version').value='1.0.0';$('extensions-description').value='';
      for(const id of queries)$('extensions-query-'+id).checked=id==='hardware';
      fillQueryOptions();
    }
  }
  function changeMode(){
    if(busy || held() || !permitted())return;
    resetCheck();
    try{
      if($('extensions-mode').value==='json')$('extensions-json').value=JSON.stringify(builderValue(),null,2);
      else fillBuilder(JSON.parse($('extensions-json').value));
      message('');
    }catch(error){$('extensions-mode').value='json';message(error instanceof SyntaxError?'JSON 格式有误，请检查清单。':error.message,true);}
    controls();
  }
  function controls(){
    const blocked=busy || trialRunning || transferring || held() || !data || !permitted();
    for(const item of document.querySelectorAll('#extensions-panel input,#extensions-panel select,#extensions-panel textarea,#extensions-panel button')){
      const searching=item===$('extensions-search') && !data && busy && permitted() && !held();
      item.disabled=blocked && !searching;
    }
    const advanced=$('extensions-mode').value==='json';
    $('extensions-builder').hidden=advanced;$('extensions-json-field').hidden=!advanced;
    for(const id of [...fields,'kind',...queries.map(id=>'query-'+id)])$('extensions-'+id).disabled=blocked || advanced;
    const query=$('extensions-kind').value==='query';
    const chosen=queries.filter(id=>$('extensions-query-'+id).checked),needed=new Set(query?[$('extensions-query-hardware').checked || $('extensions-query-usage').checked?'node_id':null,$('extensions-query-usage').checked?'period':null]:defaults.keys());
    for(const [name,input] of defaults){input.disabled=blocked || advanced || !needed.has(name);defaultRows.get(name).hidden=!needed.has(name);}
    $('extensions-query-fields').hidden=!query;$('extensions-query-options').hidden=!query;$('extensions-defaults').hidden=![...defaults.keys()].some(name=>needed.has(name));
    for(const id of queries){$('extensions-deps-'+id).hidden=!chosen.includes(id);for(const other of queries.filter(other=>other!==id))$('extensions-dep-'+id+'-'+other).disabled=blocked || advanced || !query || !chosen.includes(id) || !chosen.includes(other);}
    for(const id of queries)$('extensions-when-'+id).disabled=blocked || advanced || !query || !chosen.includes(id);
    for(const id of ['max-calls','timeout','max-fact-bytes'])$('extensions-'+id).disabled=blocked || advanced || !query;
    $('extensions-kind-note').textContent=query || ['quota','reminders','saved_day','saved_week'].includes($('extensions-kind').value)?'默认值可在使用时修改，仅查看本人有权读取的信息。':'默认值可在使用时修改。此扩展只准备建议，成员核对确认后才会保存；不会自动执行。';
    $('extensions-json').disabled=blocked || !advanced;$('extensions-json').required=advanced;
    $('extensions-refresh').disabled=busy || trialRunning || transferring || held() || !permitted();
    $('extensions-new').disabled=blocked;
    $('extensions-import').disabled=blocked;$('extensions-import-file').disabled=blocked;
    $('extensions-copy').hidden=!selected;
    $('extensions-copy').disabled=blocked || !selected;
    $('extensions-validate').disabled=blocked || checking;
    $('extensions-trial-close').disabled=!permitted() || held();
    $('extensions-trial-run').disabled=blocked || !trialDraft;
    $('extensions-history-more').hidden=!historyNext;
  }
  function resetCheck(){
    checkVersion++;checking=false;$('extensions-check-result').replaceChildren();$('extensions-check-result').hidden=true;$('extensions-check-result').setAttribute('aria-busy','false');
  }
  function resetTrial(){
    trialVersion++;trialRunning=false;trialDraft=null;trialInputs.clear();
    $('extensions-trial').hidden=true;$('extensions-trial-parameters').replaceChildren();$('extensions-trial-results').replaceChildren();$('extensions-trial-results').setAttribute('aria-busy','false');$('extensions-trial-status').textContent='';
  }
  function resetTransfer(){
    transferVersion++;transferring=false;$('extensions-import-file').value='';$('extensions-panel').setAttribute('aria-busy','false');
  }
  async function transfer(file=null){
    if(!data || busy || trialRunning || transferring || held() || !permitted())return;
    const token=generation,epoch=session().epoch,version=++transferVersion;
    const current=()=>valid(token,epoch) && version===transferVersion && !held() && !$('extensions-panel').hidden;
    transferring=true;resetCheck();resetTrial();message(file?'正在检查导入配置…':'正在准备配置文件…');$('extensions-panel').setAttribute('aria-busy','true');controls();
    try{
      if(file && (!Number.isSafeInteger(file.size) || file.size<1 || file.size>16384))throw Error('请选择最多 16 KB 的 JSON 配置文件；当前草稿已保留。');
      const raw=file?new TextDecoder('utf-8',{fatal:true}).decode(await file.arrayBuffer()):draft();
      if(!current())return;
      if(new TextEncoder().encode(raw).length>16384)throw Error('配置文件不能超过 16 KB；当前草稿已保留。');
      const result=await call({intent:'read_workflow_validation',request:{manifest_json:raw}});
      if(!current())return;
      const summary=result.summary;
      if(result.kind!=='declaration_check' || result.valid!==true || !summary || typeof summary.plugin_id!=='string' || typeof summary.version!=='string' || !/^[a-f0-9]{64}$/.test(summary.fingerprint))throw Error('配置未通过结构或能力检查；当前草稿已保留。');
      if(file){
        const value=JSON.parse(raw),exists=data.builtins.some(item=>item.plugin_id===value.plugin_id) || data.workflows.some(item=>item.manifest.plugin_id===value.plugin_id);
        message('');
        replaceDraft('导入配置',()=>{
          select();editor(value);$('extensions-enabled').checked=false;
          $('extensions-editor-title').textContent='导入扩展配置';$('extensions-current').textContent='未保存的新草稿 · '+summary.plugin_id;
          message(exists?'已导入为停用草稿。此标识已存在，请修改标识后保存；原扩展保持。':'已导入为停用草稿。核对配置后，点击保存更改。');
          dirty=true;
        });
      }else{
        const blob=new Blob([raw],{type:'application/json;charset=utf-8'}),url=URL.createObjectURL(blob),link=node('a');
        link.href=url;link.download=(summary.plugin_id+'-'+summary.version).replace(/[^a-zA-Z0-9_.-]/g,'_').slice(0,120)+'.json';
        try{document.body.append(link);link.click();message('配置文件已准备好。仅导出当前配置，未保存更改。');}
        finally{link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);}
      }
    }catch(error){if(current())message(error.status===403?'当前账号没有扩展管理权限。':error instanceof TypeError?'无法读取文件，请选择 UTF-8 编码的 JSON 配置；当前草稿已保留。':error.status?'暂时无法检查配置，请稍后重试；当前草稿已保留。':error.message,true);}
    finally{if(valid(token,epoch) && version===transferVersion){transferring=false;$('extensions-import-file').value='';$('extensions-panel').setAttribute('aria-busy','false');}controls();}
  }
  function prepareTrial(){
    if(!data || busy || trialRunning || held() || !permitted())return;
    try{
      const raw=draft(),value=JSON.parse(raw);
      if(!value || !Array.isArray(value.permissions) || !value.permissions.length || value.permissions.some(item=>!trialCapabilities.has(item)))throw Error('试运行仅支持查询。此配置可先检查结构，再通过正式入口准备建议。');
      if(!Array.isArray(value.parameters) || value.parameters.length>8)throw Error('请先检查配置中的参数。');
      resetTrial();trialDraft=raw;
      for(const param of value.parameters){
        if(typeof param.name!=='string' || trialInputs.has(param.name) || typeof param.title!=='string' || !Number.isSafeInteger(param.max_length) || param.max_length<1 || param.max_length>128 || !Array.isArray(param.choices) || param.choices.some(choice=>typeof choice!=='string'))throw Error('请先检查配置中的参数。');
        const label=node('label',param.title),input=node(param.choices.length?'select':'input');input.id='extensions-trial-param-'+param.name;label.setAttribute('for',input.id);
        if(param.choices.length){for(const choice of param.choices){const option=node('option',param.choice_labels?.[choice] || choice);option.value=choice;input.append(option);}}
        else{input.type=param.input_type==='date'?'date':'text';input.maxLength=param.max_length;}
        input.value=param.default || '';input.required=!param.default;
        input.addEventListener('input',()=>{trialVersion++;$('extensions-trial-results').replaceChildren();$('extensions-trial-status').textContent='参数已更改，请重新运行查询。';});
        label.append(input);trialInputs.set(param.name,input);$('extensions-trial-parameters').append(label);
      }
      $('extensions-trial').hidden=false;$('extensions-trial-status').textContent='填写参数后运行；当前草稿尚未保存。';message('');controls();
    }catch(error){resetTrial();message(error instanceof SyntaxError?'JSON 格式有误，请检查清单。':error.message,true);controls();}
  }
  async function runTrial(){
    if(!trialDraft || !data || busy || trialRunning || held() || !permitted())return;
    const raw=trialDraft;
    if(draft()!==raw){resetTrial();controls();return;}
    const parameters=Object.fromEntries([...trialInputs].map(([name,input])=>[name,input.value.trim()]).filter(([,value])=>value));
    if([...trialInputs].some(([name,input])=>input.required && !parameters[name])){$('extensions-trial-status').textContent='请填写查询参数。';return;}
    const dateError=window.ARISWorkflowDateError(JSON.parse(raw),parameters);if(dateError){$('extensions-trial-status').textContent=dateError;return;}
    const token=generation,epoch=session().epoch,version=++trialVersion,box=$('extensions-trial-results');trialRunning=true;box.replaceChildren();box.setAttribute('aria-busy','true');$('extensions-trial-status').textContent='正在查询…';controls();
    try{
      const reply=await call({intent:'read_workflow_trial',request:{manifest_json:raw,parameters}});
      if(!valid(token,epoch) || version!==trialVersion || held())return;
      const result=reply.result,value=JSON.parse(raw);
      if(reply.kind!=='declaration_trial' || !result || result.plugin_id!==value.plugin_id || result.version!==value.version || !/^[a-f0-9]{64}$/.test(result.fingerprint) || !['completed','partial','unavailable'].includes(result.state) || !Array.isArray(result.tasks) || result.tasks.length>8 || result.tasks.some(task=>!trialCapabilities.has(task.tool)) || (result.proposals || []).length || (result.reservation_proposals || []).length || (result.reminder_change_proposals || []).length)throw Error('试运行结果暂时不可用。');
      box.replaceChildren(...result.tasks.map(task=>renderQuery?.(task) || node('p',(capabilities[task.tool] || task.task_id)+' · '+(task.state==='available'?'查询完成':'暂不可用'),'small')));
      $('extensions-trial-status').textContent=(result.state==='completed'?'试运行完成':'部分查询暂不可用')+' · 未保存或启用扩展 · '+new Date(result.read_at).toLocaleString('zh-CN');
    }catch(error){if(valid(token,epoch) && version===trialVersion)$('extensions-trial-status').textContent=error.status===403?'当前账号没有扩展管理权限。':error.status===422?'请核对配置、查询能力和参数。':'暂时无法完成试运行，请稍后重试。';}
    finally{if(valid(token,epoch) && version===trialVersion){trialRunning=false;box.setAttribute('aria-busy','false');}controls();}
  }
  const draft=()=>{
    const raw=$('extensions-mode').value==='json'?$('extensions-json').value:JSON.stringify(builderValue());
    if(!raw.trim() || new TextEncoder().encode(raw).length>16384)throw Error('请填写最多 16 KB 的扩展配置。');
    return raw;
  };
  async function check(){
    if(!data || busy || held() || checking || !permitted())return;
    let raw;try{raw=draft();}catch(error){message(error.message,true);return;}
    const token=generation,epoch=session().epoch,version=++checkVersion,resultBox=$('extensions-check-result');
    checking=true;message('');resultBox.hidden=false;resultBox.setAttribute('aria-busy','true');resultBox.replaceChildren(node('p','正在检查配置…','muted small'));controls();
    try{
      const result=await call({intent:'read_workflow_validation',request:{manifest_json:raw}});
      if(!valid(token,epoch) || version!==checkVersion)return;
      let same=false;try{same=draft()===raw;}catch{}
      if(!same || held()){resetCheck();return;}
      if(result.kind!=='declaration_check' || typeof result.valid!=='boolean' || !Array.isArray(result.issues) || result.issues.length>8)throw Error('检查结果暂时不可用。');
      if(result.valid){
        const summary=result.summary;
        if(!summary || !/^[a-f0-9]{64}$/.test(summary.fingerprint) || !Array.isArray(summary.permissions))throw Error('检查结果暂时不可用。');
        resultBox.replaceChildren(node('p','结构检查通过。','small'),node('p',summary.name+' · '+summary.version+' · '+summary.steps+' 个步骤 / '+summary.parameters+' 个参数','muted small'),node('p','所需能力：'+permissionText(summary),'muted small'),node('p','最多 '+summary.max_calls+' 次调用 / '+summary.timeout_seconds+' 秒。保存时仍核对当前版本与权限。','muted small'));
      }else{
        if(!result.issues.length || result.summary || result.issues.some(issue=>typeof issue.field!=='string' || typeof issue.message!=='string'))throw Error('检查结果暂时不可用。');
        const issues=node('ul');for(const issue of result.issues)issues.append(node('li',issue.field+'：'+issue.message));
        resultBox.replaceChildren(node('p','请先调整以下配置：','small'),issues);
      }
    }catch(error){if(valid(token,epoch) && version===checkVersion)resultBox.replaceChildren(node('p',error.status===403?'当前账号没有扩展管理权限。':'暂时无法检查配置，请稍后重试。','error small'));}
    finally{if(valid(token,epoch) && version===checkVersion){checking=false;resultBox.setAttribute('aria-busy','false');}controls();}
  }
  function clear(){
    cancelReplace();dirty=false;
    generation++;historyVersion++;busy=false;data=null;selected=null;historyNext=null;
    resetCheck();
    resetTrial();
    resetTransfer();
    $('extensions-list').replaceChildren();$('extensions-builtins').replaceChildren();$('extensions-history-content').replaceChildren();
    $('extensions-search').value='';$('extensions-catalog').hidden=true;$('extensions-resume').hidden=true;
    editor();$('extensions-current').textContent='';$('extensions-editor-title').textContent='添加扩展';$('extensions-enabled').checked=true;$('extensions-editor').hidden=true;$('extensions-history').hidden=true;message('');controls();
  }
  function select(item=null,keepCatalog=false){
    cancelReplace();dirty=false;
    historyVersion++;historyNext=null;selected=item;
    resetCheck();
    resetTrial();
    resetTransfer();
    $('extensions-catalog').hidden=!keepCatalog;
    $('extensions-editor').hidden=keepCatalog;$('extensions-editor-title').textContent=item?item.manifest.name:'添加扩展';
    $('extensions-current').textContent=item?item.manifest.plugin_id+' · '+item.manifest.version+' · '+labels[item.state]+' · 修订 '+item.revision:'新的快捷查询或待确认建议';
    editor(item?.manifest || null);
    $('extensions-enabled').checked=!item || item.state==='enabled';
    $('extensions-state').hidden=!item || item.state==='removed';
    $('extensions-enable').hidden=item?.state!=='disabled';$('extensions-disable').hidden=item?.state!=='enabled';
    $('extensions-remove').hidden=!item || item.state==='removed';
    $('extensions-history').hidden=!item;$('extensions-history').open=false;$('extensions-history-content').replaceChildren();
    list();controls();
  }
  function list(){
    $('extensions-installed').hidden=!data?.workflows.length;
    const values=(data?.workflows || []).filter(item=>$('extensions-removed').checked || item.state!=='removed');
    $('extensions-list').replaceChildren(...values.map(item=>{
      const button=node('button',undefined,'quiet extension-item');button.type='button';button.setAttribute('aria-pressed',String(selected?.manifest.plugin_id===item.manifest.plugin_id));
      button.append(node('strong',item.manifest.name),node('span',item.manifest.version+' · '+labels[item.state],'muted small'));
      button.addEventListener('click',()=>{if(!data?.workflows.includes(item) || busy || trialRunning || transferring || held() || !permitted())return;
        if(selected===item){
          $('extensions-catalog').hidden=true;$('extensions-editor').hidden=false;$('extensions-editor-title').focus?.();return;
        }
        replaceDraft('打开“'+item.manifest.name+'”',()=>{select(item);message('');$('extensions-editor-title').focus?.();});
      });return button;
    }));
    if(!values.length)$('extensions-list').append(node('p','尚未添加扩展。','muted small'));
  }
  function browse(resume=true){
    if(!data || !permitted() || busy || trialRunning || transferring || held())return;
    $('extensions-resume').hidden=!resume;
    $('extensions-editor').hidden=true;
    $('extensions-catalog').hidden=false;
    if(resume)$('extensions-catalog-title').focus?.();
  }
  function catalog(){
    if(!data || !permitted())return;
    const query=$('extensions-search').value.trim().toLowerCase();
    const entries=data.builtins.filter(item=>(item.name+' '+item.description).toLowerCase().includes(query));
    $('extensions-empty').hidden=entries.length!==0;
    $('extensions-builtins').replaceChildren(...entries.map(item=>{
      const button=node('button',undefined,'quiet extension-builtin');
      button.type='button';
      button.append(node('strong',item.name),node('span',item.description,'muted small'),node('span','使用模板','extension-use'));
      button.addEventListener('click',()=>{
        if(!data?.builtins.includes(item) || !permitted() || busy || trialRunning || transferring || held())return;
        const value=structuredClone(item);
        const base='plugin.custom.'+item.plugin_id.split('.').at(-1);
        let id=base,number=2;
        while(data.workflows.some(entry=>entry.manifest.plugin_id===id))id=base+'_'+number++;
        value.plugin_id=id;value.provided_tools=[id+'.run'];
        replaceDraft('使用“'+item.name+'”模板',()=>{
          select();editor(value);
          $('extensions-enabled').checked=false;
          $('extensions-current').textContent='来自“'+item.name+'” · 尚未安装';
          message('');controls();$('extensions-editor-title').focus?.();
        });
      });
      return button;
    }));
  }
  async function load({force=false,id=selected?.manifest.plugin_id}={}){
    if(!permitted() || busy || trialRunning || (!force && held()))return;
    const first=!data && !dirty && !selected;
    if(first){
      $('extensions-installed').hidden=true;
      $('extensions-editor').hidden=true;
      $('extensions-catalog').hidden=false;
      $('extensions-resume').hidden=true;
      $('extensions-empty').hidden=true;
      $('extensions-builtins').replaceChildren();
    }
    const token=++generation,epoch=session().epoch;busy=true;message('正在读取扩展…');controls();
    try{
      const next=await call({intent:'read_workflow_management'});
      if(!valid(token,epoch))return;
      if(!Array.isArray(next.workflows) || next.workflows.length>64 || !Array.isArray(next.builtins))throw Error('扩展列表暂时不可用。');
      data=next;busy=false;
      const current=next.workflows.find(item=>item.manifest.plugin_id===id);
      select(current || null,first && !current);
      if(!first)$('extensions-search').value='';
      catalog();
      if(!current)browse(false);
      message('');
    }catch(error){if(valid(token,epoch)){data=null;message(error.status===403?'当前账号没有扩展管理权限。':'暂时无法读取扩展，请刷新重试。',true);}}
    finally{if(valid(token,epoch)){busy=false;controls();}}
  }
  async function saved(id){
    await load({force:true,id});onSaved();
  }
  function duplicate(){
    if(!selected || !data || busy || held() || !permitted())return;
    try{
      const value=JSON.parse(draft());
      if(!value || typeof value!=='object' || Array.isArray(value) || typeof value.name!=='string' || !value.name || !/^plugin\.[a-z][a-z0-9_.-]{0,79}$/.test(value.plugin_id) || !Array.isArray(value.provided_tools) || value.provided_tools.length!==1 || value.provided_tools[0]!==value.plugin_id+'.run')throw Error('请先核对当前配置的标识、名称和入口。');
      const source=value.plugin_id;
      value.plugin_id='plugin.'+source.slice(7,69)+'.copy_'+crypto.randomUUID().replaceAll('-','').slice(0,8);
      value.provided_tools=[value.plugin_id+'.run'];value.name=Array.from(value.name).slice(0,92).join('')+'（副本）';value.version='1.0.0';
      select();editor(value);$('extensions-enabled').checked=false;
      $('extensions-editor-title').textContent='另存为新扩展';$('extensions-current').textContent='来自 '+source+'；原扩展和历史记录保留。';
      message('已复制当前配置。可修改新标识和名称；保存时才会安装，默认停用。');controls();
    }catch(error){message(error instanceof SyntaxError?'JSON 格式有误，当前草稿已保留。':error.message,true);}
  }
  function template(){
    if(!data || held() || busy)return;
    const kind=$('extensions-kind').value || 'query';
    const value=structuredClone(data.builtins.find(item=>item.plugin_id===(templates[kind] || 'plugin.aris.node_status')));
    if(!value)return;
    value.plugin_id='plugin.custom.'+(kind==='query'?'node_status':kind);value.provided_tools=[value.plugin_id+'.run'];
    select();editor(value);$('extensions-enabled').checked=false;controls();message('填写名称、标识和默认值；保存前会显示能力和启用范围。');
  }
  function scheduleImpact(item,enabled){
    if(!item)return [];
    return [enabled?'已有定时查询不会自动换版，成员需重新核对安排。':'使用此扩展的定时查询将无法继续。重新启用后，成员仍需核对安排。'];
  }
  function save(event){
    event.preventDefault();if(!data || busy || held() || !permitted())return;
    resetCheck();
    try{
      const raw=$('extensions-mode').value==='json'?$('extensions-json').value:JSON.stringify(builderValue());
      if(new TextEncoder().encode(raw).length>16384)throw Error('清单不能超过 16 KB。');
      const value=JSON.parse(raw);
      if(!value || typeof value!=='object' || Array.isArray(value) || !/^plugin\.[a-z][a-z0-9_.-]{0,79}$/.test(value.plugin_id) || typeof value.name!=='string' || !value.name || typeof value.version!=='string' || !Array.isArray(value.permissions) || !value.permissions.length || value.permissions.some(item=>!data.approved_capabilities.includes(item)))throw Error('请核对标识、名称、版本和所需能力。');
      if($('extensions-mode').value==='form' && (!value.description || !/^(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})\.(0|[1-9][0-9]{0,3})$/.test(value.version)))throw Error('请填写说明和有效的版本号，例如 1.0.0。');
      if(data.builtins.some(item=>item.plugin_id===value.plugin_id))throw Error('内置模板不能覆盖，请使用新的扩展标识。');
      if(selected && selected.manifest.plugin_id!==value.plugin_id)throw Error('修改标识时，请先点击“添加扩展”。');
      if(!selected && data.workflows.some(item=>item.manifest.plugin_id===value.plugin_id))throw Error('该标识已经登记，请先从左侧选择它。');
      const enabled=$('extensions-enabled').checked;
      begin('plugin.save_read_workflow',{manifest_json:raw,expected_revision:selected?.revision || 0,approved_permissions:value.permissions,enabled},new Set(),null,{
        title:selected?.state==='removed'?'重新安装扩展':selected?'更新扩展':'安装扩展',
        lines:[value.name+' · '+value.version,value.plugin_id,...permissionReview(value,selected?.manifest),...(value.steps?.every(step=>queries.includes(step.id))?['依赖：'+value.steps.map(step=>queryLabels[step.id]+(step.depends_on.length?' 等待 '+step.depends_on.map(id=>queryLabels[id] || id).join('、'):' 独立查询')).join('；'),'预算：最多 '+value.max_calls+' 次查询 / '+value.timeout_seconds+' 秒 / '+value.max_fact_bytes+' 字节。','默认值：'+(value.parameters.filter(param=>param.default!==null && param.default!==undefined).map(param=>param.title+'：'+param.default).join('；') || '使用时填写')]:[]),...fallbackReview(value),...scheduleImpact(selected,enabled),enabled?'保存后启用，已登录成员可按本人权限使用。':'保存后停用。',value.permissions.some(item=>item.endsWith('_preview'))?'只准备建议；成员另行核对确认后才会保存提醒或预约，不自动执行。':'只执行声明的只读查询，不加载脚本或修改预约。'],onSaved:()=>saved(value.plugin_id),
      });
    }catch(error){message(error instanceof SyntaxError?'JSON 格式有误，请检查清单。':error.message,true);}
  }
  function fallbackReview(manifest){
    return (manifest.steps || []).filter(step=>step.run_when==='any_unavailable').map(step=>'备用查询 '+step.id+'：仅当 '+(step.depends_on || []).join('、')+' 中有查询暂不可用时执行；无权限、取消或达到计划限额时不执行。');
  }
  function state(next){
    if(!selected || busy || held() || !permitted())return;
    if(dirty){message('请先保存修改，或刷新列表放弃修改，再变更启用状态。',true);return;}
    const item=selected;
    begin('plugin.change_read_workflow_state',{plugin_id:item.manifest.plugin_id,expected_revision:item.revision,state:next},new Set(),null,{
      title:{enabled:'启用扩展',disabled:'停用扩展',removed:'移除扩展'}[next],
      lines:[item.manifest.name+' · '+item.manifest.version,item.manifest.plugin_id,'所需能力：'+permissionText(item.manifest),...scheduleImpact(item,next==='enabled'),next==='enabled'?'已登录成员可按本人权限使用。':'停止后续快捷查询；变更记录保留。'],onSaved:()=>saved(item.manifest.plugin_id),
    });
  }
  function restore(item,source){
    if(selected!==item || busy || held() || !permitted())return;
    if(dirty){message('请先保存修改，或刷新列表放弃修改，再恢复历史版本。',true);return;}
    const version=nextVersion(item.manifest.version),manifest=source.manifest;
    if(!version){message('当前版本号已达到上限，无法生成新的恢复版本。',true);return;}
    if(manifest.plugin_id!==item.manifest.plugin_id || !Number.isSafeInteger(source.revision) || source.revision>item.revision || !/^[a-f0-9]{64}$/.test(source.fingerprint) || !Array.isArray(manifest.permissions) || manifest.permissions.some(value=>!data.approved_capabilities.includes(value))){message('历史版本暂时不可用，请重新读取。',true);return;}
    const enabled=item.state==='enabled';
    const defaults=manifest.parameters.filter(param=>param.default!==null && param.default!==undefined).map(param=>param.title+'：'+param.default);
    begin('plugin.restore_read_workflow',{plugin_id:manifest.plugin_id,expected_revision:item.revision,source_revision:source.revision,source_fingerprint:source.fingerprint,version,approved_permissions:manifest.permissions,enabled},new Set(),null,{
      title:'恢复扩展历史版本',
      lines:[manifest.name+' · '+manifest.plugin_id,'从修订 '+source.revision+'（版本 '+manifest.version+'）恢复内容；保存为版本 '+version+'、新修订 '+(item.revision+1)+'。','当前版本 '+item.manifest.version+' 及全部历史记录保留。',...permissionReview(manifest,item.manifest),'步骤：'+manifest.steps.map(step=>step.id+' · '+(capabilities[step.capability] || step.capability)+(step.depends_on.length?'（依赖 '+step.depends_on.join('、')+'）':'')).join('；'),...fallbackReview(manifest),...scheduleImpact(item,enabled),'默认值：'+(defaults.join('；') || '无')+'。预算：最多 '+manifest.max_calls+' 次调用 / '+manifest.timeout_seconds+' 秒。',enabled?'保存后保持启用；成员仍按本人权限使用。':'保存后保持停用，需要时可再明确启用。'],
      onSaved:()=>saved(manifest.plugin_id),
    });
  }
  async function history(more=false){
    if(!selected || !permitted() || held() || busy)return;
    const item=selected,epoch=session().epoch,token=++historyVersion;
    if(!more){historyNext=null;$('extensions-history-content').replaceChildren();}
    $('extensions-history-more').disabled=true;
    try{
      const result=await call({intent:'read_workflow_history',request:{plugin_id:item.manifest.plugin_id,limit:20,...(more && historyNext?{before_revision:historyNext}:{})}});
      if(token!==historyVersion || epoch!==session().epoch || !permitted() || selected!==item)return;
      $('extensions-history-content').append(...result.entries.map(entry=>{
        const source=entry.workflow,card=node('div',undefined,'extension-history-entry');
        card.append(node('p','修订 '+source.revision+' · '+source.manifest.version+' · '+labels[source.state]+' · '+new Date(source.updated_at).toLocaleString('zh-CN'),'muted small'));
        if(source.fingerprint!==item.fingerprint || item.state==='removed'){
          const button=node('button','恢复此版本','quiet');button.type='button';button.addEventListener('click',()=>restore(item,source));card.append(button);
        }
        return card;
      }));
      historyNext=result.next_before_revision;
    }catch(error){if(token===historyVersion && epoch===session().epoch && permitted())message(error.status===403?'当前账号没有扩展管理权限。':'暂时无法读取变更记录。',true);}
    finally{if(token===historyVersion && epoch===session().epoch && permitted())controls();}
  }
  $('extensions-refresh').addEventListener('click',()=>replaceDraft('刷新扩展列表',()=>load()));$('extensions-new').addEventListener('click',()=>{
    if(!data || !permitted() || busy || trialRunning || transferring || held())return;
    replaceDraft('新建空白扩展',()=>{select();message('');$('extensions-editor-title').focus?.();});
  });
  $('extensions-search').addEventListener('input',catalog);
  $('extensions-browse').addEventListener('click',()=>browse());
  $('extensions-resume').addEventListener('click',()=>{
    if(!data || !permitted() || busy || trialRunning || transferring || held() || $('extensions-resume').hidden)return;
    $('extensions-catalog').hidden=true;$('extensions-editor').hidden=false;$('extensions-editor-title').focus?.();
  });
  $('extensions-copy').addEventListener('click',duplicate);
  $('extensions-import').addEventListener('click',()=>{if(!busy && !trialRunning && !transferring && !held() && data && permitted())$('extensions-import-file').click();});
  $('extensions-import-file').addEventListener('change',()=>{const file=$('extensions-import-file').files?.[0];if(file)void transfer(file);});
  $('extensions-export').addEventListener('click',()=>void transfer());
  $('extensions-try').addEventListener('click',prepareTrial);$('extensions-trial-run').addEventListener('click',runTrial);$('extensions-trial-close').addEventListener('click',()=>{resetTrial();controls();});
  $('extensions-mode').addEventListener('change',changeMode);
  $('extensions-kind').addEventListener('change',()=>{if(busy || held() || !permitted())return;resetCheck();try{renderDefaults();message('');}catch(error){message(error.message,true);}controls();});
  $('extensions-template').addEventListener('click',()=>replaceDraft('填入示例',template));$('extensions-form').addEventListener('submit',save);
  $('extensions-validate').addEventListener('click',check);
  for(const event of ['input','change'])$('extensions-form').addEventListener(event,e=>{
    if(e?.target!==$('extensions-mode'))dirty=true;
    resetCheck();resetTrial();controls();
  });
  $('extensions-removed').addEventListener('change',()=>{list();controls();});
  $('extensions-enable').addEventListener('click',()=>state('enabled'));$('extensions-disable').addEventListener('click',()=>state('disabled'));$('extensions-remove').addEventListener('click',()=>state('removed'));
  $('extensions-history').addEventListener('toggle',()=>{if($('extensions-history').open)history();});$('extensions-history-more').addEventListener('click',()=>history(true));
  return {clear,controls,open:load};
};
