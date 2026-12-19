"use strict";
window.ARISReportCorrections = ({request,begin,session,held}) => {
  let context=null, generation=0, timer=null, commandTimer=null, batchTimer=null, busy=false;
  const text=(tag,value,css)=>{const el=document.createElement(tag);if(value!==undefined)el.textContent=value;if(css)el.className=css;return el;};
  const read=(action,query)=>request('/internal/members/general',{action,query},'POST',null,'application/vnd.aris.report-corrections+json');
  const active=token=>context && token===generation && context.epoch===session().epoch;
  function clear(){generation++;clearTimeout(timer);clearTimeout(commandTimer);clearTimeout(batchTimer);timer=commandTimer=batchTimer=null;context=null;busy=false;}
  function controls(){
    if(!context)return;
    const c=context;
    c.panel.querySelectorAll('button,select').forEach(el=>el.disabled=busy || held() || c.scanning || c.ledgerScanning || Boolean(c.batch));
    c.select.disabled ||= Boolean(c.command);
    c.sourceButton.disabled ||= !c.data || !c.select.value || c.sourcesLoading || Boolean(c.command);
    c.scanButton.disabled=busy || held() || !c.data || c.sourcesLoading || Boolean(c.command) || c.ledgerScanning || Boolean(c.batch);
    c.scanButton.textContent=c.scanning?'停止查找':'查找待核对日期';
    c.ledgerButton.disabled=busy || held() || !c.data || c.sourcesLoading || Boolean(c.command) || c.scanning || Boolean(c.batch);
    c.ledgerButton.textContent=c.ledgerScanning?'停止查找补记':'查找补记日期';
    if(c.command)c.sources.querySelectorAll('button').forEach(el=>el.disabled=true);
    c.prepareButton.textContent=c.command?'继续查看准备进度':'核对所选日';
    c.batchButton.hidden=!c.batch && !c.ledgerDays.length;
    c.batchButton.textContent=c.batch?'停止后续准备':`准备这些日期（${c.ledgerDays.length} 天）`;
    c.batchButton.disabled=c.batch?false:busy || held() || !c.data || c.sourcesLoading || Boolean(c.command) || c.scanning || c.ledgerScanning;
  }
  const canonical=value=>Array.isArray(value)?value.map(canonical):value && typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(key=>[key,canonical(value[key])])):value;
  const sameReference=(first,second)=>first?.id===second?.id && first?.fingerprint===second?.fingerprint;
  function batchCurrent(batch,token){
    return active(token) && context.batch===batch && !context.paused && session().session && context.panel.open
      && context.panel.isConnected!==false && !context.panel.closest?.('[hidden]')
      && sameReference(context.data?.current?.reference || context.view.original,batch.selected);
  }
  function stopBatch(message='已停止后续准备。已提交的核实任务会继续，原报告保持不变。'){
    if(!context?.batch)return;
    if(context.command?.batch===context.batch){clearTimeout(commandTimer);commandTimer=null;}
    clearTimeout(batchTimer);batchTimer=null;context.batch=null;context.batchNote.textContent=message;controls();
  }
  function continueBatch(token){
    const c=context,batch=c?.batch;
    if(!batch)return;
    if(!batchCurrent(batch,token)){stopBatch('当前报告或页面已变化，已停止后续准备。');return;}
    if(held()){stopBatch('另一项确认正在进行，已停止后续准备。');return;}
    if(busy || c.command || batchTimer!==null)return;
    if(batch.completed.length===batch.days.length){
      stopBatch(`已提交 ${batch.completed.length} 天。后台核实完成后，仍需核对并采用；原报告保持不变。`);return;
    }
    batchTimer=setTimeout(()=>{
      batchTimer=null;
      if(!batchCurrent(batch,token) || held()){stopBatch('当前报告、页面或确认状态已变化，已停止后续准备。');return;}
      const day=batch.days[batch.completed.length];c.selectedDay=day;c.select.value=day;
      c.batchNote.textContent=`已提交 ${batch.completed.length} / ${batch.days.length} 天，正在准备 ${day}…`;
      prepare(token,batch);
    },0);
  }
  function startBatch(token){
    if(!active(token))return;
    const c=context;
    if(c.batch){stopBatch();return;}
    if(busy || held() || c.command || c.scanning || c.ledgerScanning || !c.data || !c.ledgerDays.length)return;
    const selected=c.data.current?.reference || c.view.original;
    if(!sameReference(selected,c.ledgerSelected)){resetLedger('报告版本已变化，请重新查找。');return;}
    c.batch={days:[...c.ledgerDays],completed:[],selected:{...selected}};controls();continueBatch(token);
  }
  function note(message,error=false){if(!context)return;context.note.textContent=message;context.note.classList.toggle('error',error);context.note.setAttribute('role',error?'alert':'status');}
  const errorText=error=>({PERMISSION_DENIED:'当前账号没有报告修订权限。',CONFLICT:'报告或准备进度已变化，请重新打开报告核对。',REPORT_SOURCE_CHANGED:'又有新的资料到达，请重新准备这一天。',REPORT_SHARED_DAY_CONFLICT:'这一天已采用共享 GPU 修订。请先选择该日期并恢复所选日原始结果，再采用补记，最后重新核对该日的共享 GPU 用量。',REPORT_CORRECTION_LIMIT:'这份周报已达到准备次数上限。',DEPENDENCY_UNAVAILABLE:'所需资料暂不可用，或原始资料已超过保留期。'}[error.code] || error.message || '暂时无法完成，请稍后重试。');
  function schedule(token){if(!active(token) || context.paused)return;clearTimeout(timer);timer=setTimeout(()=>{timer=null;if(active(token))load(token);},2000);}
  async function load(token,before=null){
    if(!active(token) || context.paused)return;
    const readVersion=++context.readVersion;
    try {
      const data=await read('status',{plan_id:context.view.plan_id,original:context.view.original,...(before?{before_revision:before}:{})});
      if(!active(token) || context.paused || readVersion!==context.readVersion)return;
      const previous=context.data?.current?.reference,current=data.current?.reference;
      if(previous?.id!==current?.id || previous?.fingerprint!==current?.fingerprint){resetSources();resetScan();resetLedger();}
      context.data=data;context.refreshOnResume=false;render(data,token);
      if(data.works.some(work=>['pending','running'].includes(work.state))){note('正在准备核实结果…');schedule(token);}
      else if(!context.command){
        const recent=[...data.works].reverse().find(work=>work.day===context.selectedDay);
        if(recent?.state==='no_changes')note('所选日核对完成，没有新的资料变化。');
        else if(recent?.state==='failed')note('准备未完成，原报告保持不变。');
        else if(data.works.some(work=>work.state==='ready' && !work.selected))note('核实结果已准备好，可核对并采用。');
        else if(data.shared_candidate_fingerprint)note('共享用量已核对，可查看差异并决定是否采用。');
        else if(data.shared_review_available)note('已保存共享时段来源，可核对整周用量。');
        else if(data.works.some(work=>work.selected))note('已准备好的用量补记均已用于当前周报。');
        else note('选择日期核对新增资料。');
      }
    }catch(error){if(active(token)){stopBatch('未能确认最新修订状态，已停止后续准备。');note(errorText(error),true);}}
  }
  function button(label,action){const el=text('button',label,'secondary');el.type='button';el.addEventListener('click',action);return el;}
  function render(data,token){
    const c=context;
    c.current.textContent=data.current?'当前正式修订 '+data.current.revision+' · '+new Date(data.current.published_at).toLocaleString('zh-CN'):'当前采用原始报告。';
    c.select.replaceChildren(...data.days.map(day=>{const option=text('option',day);option.value=day;return option;}));
    if(c.selectedDay && data.days.includes(c.selectedDay))c.select.value=c.selectedDay;
    const names={pending:'准备中',running:'准备中',ready:'可核对',no_changes:'没有新变化',failed:'未能完成',cancelled:'已停止'};
    const works=[...data.works].reverse();
    c.works.replaceChildren(...works.map(work=>{
      const row=text('div',undefined,'policy-history-row');row.append(text('strong',work.day),text('span',work.selected?'当前周报已采用':names[work.state]));
      if(work.state==='ready' && !work.selected)row.append(button('核对并采用',()=>choose({action:'use_revision',day:work.day,work_id:work.id,expected_verified_fingerprint:work.verified_fingerprint},token)));
      if(work.state==='failed')row.append(text('small',work.reason==='REPORT_SOURCE_CHANGED'?'来源有更新，可重新准备。':'请重新准备；原报告保持可用。','muted'));
      if(work.can_stop)row.append(button('停止此次准备',()=>stop(work,token)));
      return row;
    }));
    c.history.replaceChildren(...data.history.map(item=>{
      const row=text('div',undefined,'policy-history-row');row.append(text('span','修订 '+item.revision+' · '+new Date(item.published_at).toLocaleString('zh-CN')),
        button('查看此版本',()=>c.openVersion({source:'published',reference:item.reference})));return row;
    }));
    if(data.next_before_revision)c.history.append(button('更早版本',()=>load(token,data.next_before_revision)));
    c.restore.hidden=!data.current?.selected_days.length;
    c.restoreDay.hidden=!data.current?.selected_days.includes(c.select.value);
    c.shared.hidden=!data.shared_review_available && !data.shared_candidate_fingerprint;
    c.shared.textContent=data.shared_review_available?'核对共享时段':'采用共享 GPU 用量';
    controls();
  }
  function resetSources(){
    context.sourceVersion++;
    context.sourcesLoading=false;
    context.sources.replaceChildren();
  }
  function resetLedger(message=''){
    if(!context)return;
    stopBatch('报告资料已变化，已停止后续准备。');
    context.ledgerVersion++;context.ledgerScanning=false;context.ledgerDays=[];context.ledgerSelected=null;
    context.ledgerResults.replaceChildren();context.ledgerNote.textContent=message;controls();
  }
  async function scanLedger(token){
    if(!active(token))return;
    const c=context;
    if(c.ledgerScanning){resetLedger('查找已停止，可重新查找。');return;}
    if(busy || held() || !c.data || c.sourcesLoading || c.command || c.scanning || c.batch)return;
    resetLedger();c.ledgerScanning=true;controls();c.ledgerNote.textContent='正在核对本周日报的后续用量入账…';
    const version=c.ledgerVersion,selected=c.data.current?.reference || c.view.original;
    const current=()=>active(token) && context===c && c.ledgerVersion===version && c.panel.open
      && (c.data.current?.reference || c.view.original).id===selected.id
      && (c.data.current?.reference || c.view.original).fingerprint===selected.fingerprint;
    try{
      const data=await read('ledger_changes',{plan_id:c.view.plan_id,original:c.view.original,selected});
      if(!current())return;
      if(data.node_id!==c.view.node_id || data.selected?.id!==selected.id || data.selected?.fingerprint!==selected.fingerprint
        || !Array.isArray(data.checked_days) || data.checked_days.length!==c.data.days.length || data.checked_days.length>7
        || new Set(data.checked_days).size!==data.checked_days.length || data.checked_days.some(day=>!c.data.days.includes(day))
        || !Array.isArray(data.changed_days) || new Set(data.changed_days).size!==data.changed_days.length || data.changed_days.some(day=>!data.checked_days.includes(day)))throw new Error('报告日期或来源有变化，请重新打开报告核对。');
      c.ledgerDays=[...data.changed_days];c.ledgerSelected={...selected};
      for(const day of data.changed_days){
        const row=text('div',undefined,'policy-history-row');
        row.append(text('strong',day),text('span','后来有用量补记'),button('选择这一天',()=>{
          if(!current() || c.ledgerScanning || c.scanning || busy || held() || c.command || c.batch)return;
          c.selectedDay=day;c.select.value=day;resetSources();controls();c.select.focus();
          c.restoreDay.hidden=!c.data.current?.selected_days.includes(day);
          note('已选择 '+day+'，点击“核对所选日”准备差异；当前报告仍保持不变。');
        }));c.ledgerResults.append(row);
      }
      c.ledgerNote.textContent='已核对 '+data.checked_days.length+' 天，'+(data.changed_days.length?'找到 '+data.changed_days.length+' 天有用量补记。':'没有发现后来入账的用量变化。');
    }catch(error){if(current())c.ledgerNote.textContent=error.code==='USAGE_DETAIL_EXPIRED'?'这周的逐时段来源已超过可复核范围，请查看保留的日、周汇总。':errorText(error);}
    finally{if(current()){c.ledgerScanning=false;controls();}}
  }
  function resetScan(message=''){
    if(!context)return;
    context.scanVersion++;
    context.scanning=false;
    context.scanResults.replaceChildren();
    context.scanNote.textContent=message;
    controls();
  }
  async function scanSources(token){
    if(!active(token))return;
    const c=context;
    if(c.scanning){resetScan('查找已停止，可重新查找。');return;}
    if(busy || held() || !c.data || c.sourcesLoading || c.command || c.ledgerScanning || c.batch)return;
    const days=c.data.days;
    if(!Array.isArray(days) || !days.length || days.length>7 || new Set(days).size!==days.length
      || days.some(day=>typeof day!=='string' || !/^\d{4}-\d{2}-\d{2}$/.test(day))){
      c.scanNote.textContent='报告日期有变化，请重新打开报告。';return;
    }
    resetScan();
    const version=c.scanVersion,selected=c.data.current?.reference || c.view.original;
    const current=()=>active(token) && context===c && c.scanVersion===version && c.panel.open
      && (c.data.current?.reference || c.view.original).id===selected.id
      && (c.data.current?.reference || c.view.original).fingerprint===selected.fingerprint;
    let checked=0,found=0,failed=0;
    c.scanning=true;controls();c.scanNote.textContent='正在查找 0 / '+days.length+' 天…';
    try{
      for(const day of days){
        if(!current())return;
        const row=text('div',undefined,'policy-history-row');
        let visible=false;
        try{
          const data=await read('shared_day_sources',{plan_id:c.view.plan_id,original:c.view.original,selected,day});
          if(!current())return;
          if(!Array.isArray(data.ranges) || data.ranges.length>32
            || data.ranges.some(range=>!Number.isSafeInteger(range.cell_count) || range.cell_count<1 || range.cell_count>8192))throw new Error('所选日暂时无法核对，请稍后重试。');
          if(data.ranges.length){
            found++;visible=true;
            const openDay=button('查看共享时段',async()=>{
              if(!current() || c.scanning || busy || held() || c.command || c.batch)return;
              c.selectedDay=day;c.select.value=day;resetSources();controls();await showSources(token);
            });
            openDay.setAttribute('aria-label','查看 '+day+' 共享时段');
            row.append(text('strong',day),text('span',data.ranges.reduce((sum,range)=>sum+range.cell_count,0)+' 个共享记录区间'),openDay);
          }
        }catch(error){
          if(!current())return;
          if(['PERMISSION_DENIED','LOGIN_REQUIRED','CONFLICT'].includes(error.code)){resetScan(errorText(error));return;}
          failed++;visible=true;row.append(text('strong',day),text('span','暂未能核对，请稍后重试。','muted'));
        }
        if(visible)c.scanResults.append(row);
        checked++;controls();
        c.scanNote.textContent='已检查 '+checked+' / '+days.length+' 天…';
      }
      if(current())c.scanNote.textContent=failed
        ?'找到 '+found+' 天待核对；另有 '+failed+' 天暂未能确认，可重新查找。'
        :found?'已检查 '+checked+' 天，找到 '+found+' 天待核对，请分别查看并保存来源。':'本周没有待保存的共享时段来源。';
    }finally{if(current()){c.scanning=false;controls();}}
  }
  async function showSources(token,afterSave=false){
    if(!active(token) || !context.data || !context.select.value || context.scanning || context.ledgerScanning || context.batch || (!afterSave && (busy || held() || context.command || context.sourcesLoading)))return;
    resetSources();
    const c=context,version=c.sourceVersion;
    const query={plan_id:c.view.plan_id,original:c.view.original,selected:c.data.current?.reference || c.view.original,day:c.select.value};
    const current=()=>active(token) && c.sourceVersion===version && c.select.value===query.day;
    c.sourcesLoading=true;controls();
    c.sources.append(text('p','正在核对共享时段来源…','muted'));
    try {
      const data=await read('shared_day_sources',query);
      if(!current())return;
      const rows=data.ranges.map((range,index)=>{
        const row=text('div',undefined,'policy-history-row');
        row.append(text('strong','共享时段 '+(index+1)),text('span',range.cell_count+' 个共享记录区间'));
        if(range.start_at && range.end_at){
          const options={timeZone:c.view.timezone || 'UTC',timeZoneName:'short',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false};
          row.append(text('span',new Date(range.start_at).toLocaleString('zh-CN',options)+' – '+new Date(range.end_at).toLocaleString('zh-CN',options)));
        }
        row.append(button('核对并保存来源',()=>prepareSeal(token,query,range,current)));
        return row;
      });
      c.sources.replaceChildren(...(rows.length?rows:[text('p','所选日没有待保存的共享时段来源。','muted')]));
    }catch(error){if(current())c.sources.replaceChildren(text('p',errorText(error),'error'));}
    finally{if(current()){c.sourcesLoading=false;controls();}}
  }
  async function prepareSeal(token,query,range,current){
    if(!current() || busy || held() || context.command || context.scanning || context.ledgerScanning || context.batch)return;
    busy=true;controls();
    try {
      const prepared=await read('prepare_shared_seal',{...query,first_seq:range.first_seq,last_seq:range.last_seq});
      if(!current())return;
      if(prepared.command!=='usage.seal_shared_day' || prepared.scope?.type!=='node' || prepared.scope.id!==context.view.node_id)throw new Error('共享来源与所选节点不一致，请重新核对。');
      begin(prepared.command,prepared.parameters,[],null,{title:prepared.title,lines:prepared.lines,scope:prepared.scope,onSaved:async()=>{
        if(!active(token))return;
        resetScan('来源已保存，可重新查找本周其他待核对日期。');
        await load(token);
        if(active(token) && context.select.value===query.day)await showSources(token,true);
      }});
    }catch(error){if(current())note(errorText(error),true);}
    finally{if(active(token)){busy=false;controls();}}
  }
  async function prepare(token,batch=null){
    if(!active(token) || busy || held() || context.scanning || context.ledgerScanning || (context.batch && context.batch!==batch))return;
    if(batch && !batchCurrent(batch,token)){stopBatch();return;}
    if(!batch && context.command)context.command.batch=null;
    busy=true;controls();note('正在准备…');context.selectedDay=context.select.value;
    try {
      if(!context.command){
        const query={plan_id:context.view.plan_id,original:context.view.original,day:context.selectedDay,expected_current:context.data.current?.reference || null};
        const data=await read('prepare',query);
        if(!active(token) || context.paused)return;
        if(batch && (!batchCurrent(batch,token) || held())){stopBatch();return;}
        if(data.command!=='usage.prepare_report_correction' || data.scope?.type!=='node' || data.scope.id!==context.view.node_id
          || JSON.stringify(canonical(data.parameters))!==JSON.stringify(canonical(query)))throw new Error('准备请求与所选日期不一致，已停止。');
        context.command={prepared:data,key:crypto.randomUUID(),id:null,batch};
      }
      await commandProgress(token);
    }catch(error){if(active(token)){stopBatch('未能开始核对，已停止后续日期；原报告保持不变。');note(errorText(error),true);}}
    finally{if(active(token)){busy=false;controls();continueBatch(token);}}
  }
  async function commandProgress(token){
    if(!active(token) || context.paused)return;
    const command=context.command;
    if(!command)return;
    const batch=command.batch;
    const allowed=()=>!context.paused && (!batch || (batchCurrent(batch,token) && !held()));
    try {
      if(!allowed()){stopBatch();return;}
      if(!command.id){const result=await request('/internal/commands',{command:command.prepared.command,parameters:command.prepared.parameters},'POST',command.key);if(!active(token))return;command.id=result.outcome?.command_id;if(!command.id)throw new Error('暂时无法确认准备进度。');}
      if(!allowed()){stopBatch();return;}
      const review=await request('/internal/commands/'+encodeURIComponent(command.id)+'/review',undefined,'GET');
      if(!active(token))return;
      if(!allowed()){stopBatch();return;}
      if(review.command_id!==command.id || review.outcome.command_id!==command.id || review.request.command!==command.prepared.command || JSON.stringify(canonical(review.request.parameters))!==JSON.stringify(canonical(command.prepared.parameters)) || review.request.scope.type!=='node' || review.request.scope.id!==context.view.node_id)throw new Error('准备请求不一致，已停止。');
      const outcome=review.outcome;
      if(outcome.state==='succeeded'){
        context.command=null;context.ledgerDays=context.ledgerDays.filter(day=>day!==command.prepared.parameters.day);
        if(batch)batch.completed.push(command.prepared.parameters.day);
        note(outcome.result.state==='no_changes'?'这一天没有新的资料变化。':'正在准备核实结果…');await load(token);
      }
      else if(['failed','expired','cancelled'].includes(outcome.state)){context.command=null;throw {code:outcome.code,message:'未能开始准备，请重试。'};}
      else if(outcome.state==='queued'){
        clearTimeout(commandTimer);
        commandTimer=setTimeout(()=>{
          commandTimer=null;
          if(active(token) && context.command===command)commandProgress(token);
        },1500);
      }
      else throw new Error('准备请求状态不一致，已停止。');
    }catch(error){if(active(token)){stopBatch('本次准备结果尚未确认，已停止后续日期。已提交任务不会自动取消。');note(errorText(error)+(context.command?' 点击“继续查看准备进度”核对同一请求。':''),true);}}
    finally{if(active(token)){controls();continueBatch(token);}}
  }
  async function choose(action,token){
    if(!active(token) || busy || held() || !context.data || context.scanning || context.ledgerScanning || context.batch)return;
    busy=true;controls();note('正在核对修订…');
    try {
      const c=context,current=c.data.current?.reference || null;
      const review=action.action==='review_shared_week';
      const prepared=await read(review?'prepare_shared_review':'prepare_publication',{
        plan_id:c.view.plan_id,original:c.view.original,
        ...(review?{selected:current || c.view.original}:{expected_current:current,...action}),
      });
      if(!active(token))return;
      busy=false;controls();note('请在确认窗口核对后保存。');
      begin(prepared.command,prepared.parameters,[],null,{title:prepared.title,lines:prepared.lines,scope:prepared.scope,onSaved:async()=>{if(c.epoch===session().epoch && session().session)await c.reload();}});
    }catch(error){if(active(token))note(errorText(error),true);}
    finally{if(active(token)){busy=false;controls();}}
  }
  async function stop(work,token){
    if(!active(token) || busy || held() || !context.data || context.scanning || context.ledgerScanning || context.batch)return;
    busy=true;controls();note('正在核对准备状态…');
    try {
      const c=context,prepared=await read('prepare_cancellation',{plan_id:c.view.plan_id,original:c.view.original,work_id:work.id,expected_work_fingerprint:work.state_fingerprint});
      if(!active(token))return;
      busy=false;controls();note('请在确认窗口核对。');
      begin(prepared.command,prepared.parameters,[],null,{title:prepared.title,lines:prepared.lines,scope:prepared.scope,onSaved:async()=>{if(c.epoch===session().epoch && session().session)await c.reload();}});
    }catch(error){if(active(token))note(errorText(error),true);}
    finally{if(active(token)){busy=false;controls();}}
  }
  function attach({container,view,reload,openVersion}){
    clear();
    if(view.scope!=='node' || !view.plan_id || !view.original || !session().session?.report_correction_nodes?.includes(view.node_id))return;
    const panel=text('details',undefined,'report-corrections-panel'),summary=text('summary','报告修订 · 管理员'),content=text('div'),noteEl=text('p','正在读取修订状态…','muted'),select=text('select'),label=text('label','日期'),prepareButton=button('核对所选日',()=>prepare(token));
    const current=text('p'),works=text('div'),history=text('div'),actions=text('div',undefined,'export-actions'),restore=button('恢复原始周报',()=>choose({action:'use_original_week'},token)),restoreDay=button('恢复所选日原始结果',()=>choose({action:'use_original_day',day:select.value},token));
    const token=generation;
    const shared=button('核对共享时段',()=>{
      if(!active(token))return;
      if(context.data?.shared_review_available){choose({action:'review_shared_week'},token);return;}
      const fingerprint=context.data?.shared_candidate_fingerprint;
      if(fingerprint)choose({action:'use_shared_candidate',candidate_fingerprint:fingerprint},token);
    });
    const sources=text('div'),sourceButton=button('核对共享时段来源',()=>showSources(token));
    const scanButton=button('查找待核对日期',()=>scanSources(token)),scanNote=text('p','','muted small'),scanResults=text('div');
    const ledgerButton=button('查找补记日期',()=>scanLedger(token)),ledgerNote=text('p','','muted small'),ledgerResults=text('div'),ledgerDiscovery=text('div');
    const batchButton=button('准备这些日期',()=>startBatch(token)),batchNote=text('p','','muted small');batchButton.hidden=true;batchNote.setAttribute('aria-live','polite');
    ledgerButton.disabled=true;ledgerNote.setAttribute('aria-live','polite');
    const ledgerHeading=text('h4','用量补记'),sharedHeading=text('h4','共享 GPU 用量');
    ledgerDiscovery.append(ledgerHeading,text('p','找出日报保存后又有用量入账的日期，可逐日或一起准备差异。查找只读；准备不修改当前报告，结果仍需核对并采用。新增采样与共享来源单独核对。','muted small'),ledgerButton,ledgerNote,ledgerResults,batchButton,batchNote);
    scanButton.disabled=true;
    const discovery=text('div');scanNote.setAttribute('aria-live','polite');
    discovery.append(sharedHeading,text('p','先查找并核对共享 GPU 来源，保存后再核对本周用量。查找不会修改报告。','muted small'),scanButton,scanNote,scanResults,sources,shared);
    sources.setAttribute('aria-live','polite');sourceButton.disabled=true;
    const targets=new Map([['ledger',ledgerHeading],['sources',sharedHeading],['shared',sharedHeading]]);
    label.append(select);actions.append(label,prepareButton,sourceButton,restoreDay,restore);shared.hidden=true;restore.hidden=true;restoreDay.hidden=true;
    content.append(current,text('p','仅在新增资料或更正需要影响已保存周报时使用。准备不会修改当前结果。','muted small'),ledgerDiscovery,actions,discovery,noteEl,works,text('h4','发布历史'),history);panel.append(summary,content);container.append(panel);
    context={panel,view,reload,openVersion,current,select,targets,shared,restore,restoreDay,works,history,note:noteEl,prepareButton,sources,sourceButton,sourcesLoading:false,sourceVersion:0,scanButton,scanNote,scanResults,scanVersion:0,scanning:false,ledgerButton,ledgerNote,ledgerResults,ledgerVersion:0,ledgerScanning:false,ledgerDays:[],ledgerSelected:null,batchButton,batchNote,batch:null,paused:false,refreshOnResume:false,epoch:session().epoch,data:null,selectedDay:null,command:null,readVersion:0};
    select.addEventListener('change',()=>{if(active(token)){resetSources();if(context.ledgerScanning)resetLedger('查找已停止，可重新查找。');context.selectedDay=select.value;controls();restoreDay.hidden=!context.data?.current?.selected_days.includes(select.value);}});
    panel.addEventListener('toggle',()=>{
      if(!active(token))return;
      if(!panel.open){pause();if(context.scanning)resetScan('查找已停止，可重新查找。');if(context.ledgerScanning)resetLedger('查找已停止，可重新查找。');}
      else if(panel.open){context.paused=false;if(!context.data)load(token);else resume();}
    });
  }
  function reveal(node,id,check){
    if(!context || !active(generation) || !session().session?.report_correction_nodes?.includes(node) || context.view.node_id!==node || context.view.original.id!==id)return false;
    context.panel.open=true;
    const target=context.targets.get(check);
    if(target){
      target.tabIndex=-1;
      target.focus();
      target.scrollIntoView?.({block:'center'});
    }else context.panel.querySelector('summary')?.focus();
    return true;
  }
  function pause(){stopBatch();clearTimeout(timer);clearTimeout(commandTimer);timer=commandTimer=null;if(context){context.paused=true;context.refreshOnResume=true;}}
  function resume(){
    if(!context?.panel.open || context.panel.isConnected===false || context.panel.closest?.('[hidden]'))return;
    context.paused=false;
    if(timer===null && !busy && !context.batch && (context.refreshOnResume || context.data?.works.some(work=>['pending','running'].includes(work.state))))load(generation);
  }
  return {attach,clear,controls,reveal,pause,resume};
};
