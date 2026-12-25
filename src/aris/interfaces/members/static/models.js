"use strict";
window.ARISModels = ({ $, request, session, reviewReservation, reviewReminder, openReservations, findSlots, readHardware, readQuota, idleAlert, held = () => false }) => {
  const media = 'application/vnd.aris.models+json';
  const endpoint = '/internal/members/general';
  let version = 0, visible = false, busy = false, timer = null, run = null;
  let connections = [], editId = null, editVersion = 0, proposed = null, saving = false;
  let pendingAsk = null, branchDraft = null, endingDraft = null;
  const searchPrompts=$('models-search-prompts');
  let searchedPrompts=false;
  const dateFilter=$('models-history-period'),dayFilter=$('models-history-day');
  let periodQuery=null;
  let searchQuery = '', purposeQuery = '', conversationCursor = null, renameDraft = null;
  let historyReady=true, searchVersion=0, searchDelay=null, searchRead=null, selecting=null;
  let pageRead=null;
  const moreButton=$('models-more-chats');
  let explanationTurns = null;
  let sourceRestricted = false;
  const explanationSequences={'vega,nova':['vega','nova'],'lyra,nova':['lyra','nova'],'vega,lyra':['vega','lyra'],'vega,lyra,nova':['vega','lyra','nova']};
  const roleLabels={vega:'Vega',lyra:'Lyra',nova:'Nova'};
  const roleDescriptions={vega:'解释当前硬件状态',lyra:'解释本人已记录用量及覆盖情况',nova:'解释本人预约和额度'};
  let recent = [];
  let conversation = null, conversations = [], turns = [], olderTurn = null, moreChats = false, canContinue = true;
  const active = value => value && ['pending', 'running'].includes(value.state);
  const call = (body,controller) => request(endpoint, body, 'POST', null, media,controller);
  const usage = window.ARISModelUsage({$,call,session});
  const dailyBudget = window.ARISDailyModelBudget({$,call,session,held});
  const conversationUsage = window.ARISConversationUsage({$,call,session});
  const chatgpt = window.ARISChatGPT({ $, call, session, reload: () => open() });
  const current = epoch => epoch === session().epoch && Boolean(session().session);
  const catalog = window.ARISModelCatalog({$,call,session,editor:()=>({connection:connections.find(item=>item.id===editId),id:editId,version:editVersion,blocked:busy || saving || held()})});
  const dailyErrors={MODEL_DAILY_TOKEN_LIMIT:'工作区今日 Token 已达到阈值，请下一自然日再试或联系管理员。',MODEL_DAILY_COST_LIMIT:'工作区今日估算费用已达到阈值，请下一自然日再试或联系管理员。',MODEL_DAILY_USAGE_UNVERIFIED:'今日部分 Token 用量缺报，暂时无法核对预算，请联系管理员。',MODEL_DAILY_COST_UNVERIFIED:'今日部分费用未知，暂时无法核对预算，请联系管理员。'};
  const explanationErrors={MODEL_DIALOGUE_TOKEN_LIMIT:'本次说明已达到 Token 阈值，未继续下一步。',MODEL_DIALOGUE_USAGE_UNVERIFIED:'此前调用未返回完整 Token 用量，无法按所选阈值继续下一步。',MODEL_DIALOGUE_COST_LIMIT:'本次说明已达到估算费用阈值，未继续下一步。',MODEL_DIALOGUE_COST_UNVERIFIED:'此前调用的费用未知，无法按所选费用阈值继续下一步。',MODEL_STEP_LIMIT:'本次说明已达到执行次数或时间上限。',TOOL_BUDGET_EXHAUSTED:'本次说明已达到共用的查询次数上限。',timeout:'本次说明等待超时。',process_restarted:'服务重启后已停止本次说明，没有重新发送模型调用。'};
  const element = (tag, text, css) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (css) node.className = css;
    return node;
  };
  let draftNotice=false, initialDraft=false;
  function message(text, error = false, working = false) {
    draftNotice=false;
    $('models-message').textContent = text;
    $('models-message').hidden = !text;
    $('models-message').classList.toggle('error', error);
    $('models-message').classList.toggle('working', working);
  }
  let pane='chat';
  let pollVersion=0, pollFailures=0, resumeMode=null;
  function offerResume(mode=null){
    resumeMode=mode;
    $('models-resume').hidden=!mode;
    $('models-resume').textContent=mode==='open'?'重新加载对话':'查看回答进度';
  }
  $('models-resume').addEventListener('click',()=>{
    if(!visible || busy || !resumeMode)return;
    const mode=resumeMode;
    offerResume();
    if(mode==='open')void start();
    else if(active(run)){message('正在读取原回答…',false,true);schedule(0);}
  });
  // Keep only the selected conversation identifier in the history entry.
  // The server still verifies ownership and current source permissions on reload.
  const threadId=value=>typeof value==='string' && /^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value);
  function historyThread(){
    try{
      if(window.location?.hash!=='#models')return;
      const saved=window.history.state?.arisThread;
      if(saved?.owner && saved.owner===session().session?.actor.user_id &&
         (saved.id===null || threadId(saved.id)))return saved.id;
    }catch{ /* A disabled History API must not block chat. */ }
  }
  function rememberThread(id){
    if(!visible || window.location?.hash!=='#models' || (id!==null && !threadId(id)))return;
    const owner=session().session?.actor.user_id;
    if(!owner || historyThread()===id)return;
    try{
      window.history.replaceState({...window.history.state,arisThread:{owner,id}},'');
    }catch{ /* Selection is still usable in this page. */ }
  }
  // Never persist prompts or move them to another conversation or login.
  const drafts=new Map();
  const newDrafts=[];
  const draftFields=['purpose','max-turns','max-tokens','max-cost','accept-until'];
  const restoreButton=$('chat-resume-draft'),draftPicker=$('chat-draft-picker');
  function updateDraftPicker(){
    const outside=[...drafts].reverse().filter(([id])=>id!==conversation?.id && !conversations.some(item=>item.id===id));
    const count=newDrafts.length+outside.length;
    restoreButton.hidden=count!==1 || outside.length>0;
    draftPicker.hidden=!count || !restoreButton.hidden;
    draftPicker.replaceChildren();
    if(draftPicker.hidden)return;
    const label=new Option('继续草稿（'+count+'）','');
    label.disabled=true;
    draftPicker.append(label);
    newDrafts.forEach((draft,index)=>{
      const preview=Array.from(draft.text.trim().replace(/\s+/g,' '));
      draftPicker.append(new Option((index+1)+'. '+preview.slice(0,32).join('')+(preview.length>32?'…':''),String(index)));
    });
    for(const [id,draft] of outside){
      draftPicker.append(new Option('追问 · '+draft.title,'thread:'+id));
    }
    draftPicker.value='';
  }
  function sameConnection(draft){
    return connections.some(item=>item.id===draft.id && item.version===draft.version && item.enabled && (item.owned || item.shared));
  }
  function rememberDraft(){
    if(sourceRestricted || pendingAsk || branchDraft)return;
    if(!conversation){
      if(run || !question.value.trim())return;
      const selected=connections.find(item=>item.id===$('models-connection').value);
      newDrafts.unshift({text:question.value,id:selected?.id,version:selected?.version,
        fields:draftFields.map(key=>$('models-'+key).value),
        explanationTurns});
      if(newDrafts.length>20)newDrafts.pop();
      updateDraftPicker();
      return;
    }
    drafts.delete(conversation.id);
    if(!question.value.trim())return;
    if(drafts.size>=20)drafts.delete(drafts.keys().next().value);
    drafts.set(conversation.id,{text:question.value,title:conversation.title});
  }
  function copyButton(label,readText,codeBlock=false){
    const copy=element('button',undefined,'quiet '+(codeBlock?'chat-copy-code':'chat-copy')),epoch=session().epoch;
    let reset;
    copy.type='button';copy.setAttribute('aria-live','polite');
    function show(text){
      if(codeBlock){copy.dataset.label=text;copy.setAttribute('aria-label',text);}
      else {copy.textContent=text;copy.dataset.feedback=String(label!==text);}
    }
    show(label);
    copy.addEventListener('click',async()=>{
      if(!current(epoch) || !visible || !copy.isConnected || sourceRestricted || copy.disabled)return;
      clearTimeout(reset);copy.disabled=true;
      try{
        await window.navigator.clipboard.writeText(readText());
        show('已复制');
      }catch{show('请手动选择文字复制');}
      finally{copy.disabled=false;reset=setTimeout(()=>show(label),2200);}
    });
    return copy;
  }
  function allowCopy(item){
    return item.answer && item.state==='completed' && item.source_access!=='restricted' &&
      !sourceRestricted && window.navigator?.clipboard?.writeText;
  }
  function codeTools(answer,item){
    if(!allowCopy(item))return;
    for(const code of answer.querySelectorAll?.('pre > code') || []){
      if(!code.textContent.trim())continue;
      const tools=element('div',undefined,'chat-code-tools');
      const language=/^language-([a-z0-9_+#.-]{1,24})$/i.exec(code.className);
      tools.dataset.language=language?.[1] || '代码';
      tools.append(copyButton('复制代码',()=>code.textContent,true));
      code.parentElement.before(tools);
    }
  }
  function appendReuse(node,item){
    if(!canContinue || sourceRestricted || item.source_access==='restricted' || item.role_dialogue ||
       item.state!=='completed' || !item.prompt || !conversation || conversation.id!==item.conversation_id)return;
    const reuse=element('button','再次编辑','quiet chat-reuse'),epoch=session().epoch;
    reuse.type='button';reuse.dataset.modelReuse=item.id;
    reuse.title='把这条问题放回输入框，作为新消息编辑';
    reuse.addEventListener('click',()=>{
      if(!current(epoch) || !reuse.isConnected || conversation?.id!==item.conversation_id ||
          busy || held() || pendingAsk || !canContinue || sourceRestricted || question.disabled)return;
      if(question.value.trim() && question.value!==item.prompt){
        message('输入框已有草稿。请先发送或清空后再编辑这条问题。',true);
      }else{
        question.value=item.prompt;updateComposer();
        message('已放入输入框，发送时会作为新的追问。');
      }
      draftNotice=true;question.focus();
    });
    node.append(reuse);
  }
  function selectPane(name){
    if(name!==pane){
      closeReading?.();
      if(pane==='chat')rememberPlace();
    }
    pane=name;
    for(const item of ['chat','usage','settings']){
      $('assistant-'+item+'-pane').hidden=item!==name;
      $('assistant-'+item).setAttribute('aria-pressed',String(item===name));
    }
    if(name==='chat' && conversation && readingPlaces.has(conversation.id))restorePlace(conversation.id);
    latestVisibility();
    if(name==='usage' && !busy){void refreshUsage();void dailyBudget.refreshVisible();}
    if(name==='settings' && !$('chatgpt-panel').hidden)$('chatgpt-panel').open=true;
  }
  for(const name of ['chat','usage','settings']){
    $('assistant-'+name).addEventListener('click',()=>{if(name!==pane)selectPane(name);});
  }
  const question=$('models-question');
  const examples=['status','quota','calendar'].map(id=>$('chat-example-'+id));
  const starters={
    resources:['想了解什么？',...examples.map(button=>button.textContent)],
    vega:['查看 GPU 状态','现在有哪些空闲 GPU？','哪张卡剩余显存最多？','各张 GPU 的温度如何？'],
    lyra:['查看我的用量','我本周用了多少 GPU 小时？','上周我的用量是多少？','对比我本周在各节点的用量。'],
    nova:['管理预约和提醒','我接下来有哪些预约？','我有哪些预约提醒？','帮我查询本周的剩余额度。'],
    chat:['今天想聊些什么？'],
    'vega,nova':['对照硬件和预约','哪些 GPU 空闲？我今天有哪些预约？','对照当前负载和我的预约时间。','查一下 GPU 状态和我的本周额度。'],
    'lyra,nova':['核对我的用量与额度','本周用了多少？还剩多少额度？','各节点本周的用量和额度分别是多少？','总结我今天的用量和接下来的预约。'],
    'vega,lyra':['对照硬件和我的用量','哪些 GPU 空闲？我今天用了多少？','对比各节点当前负载和我的本周用量。','列出显存余量和我本周的 GPU 小时。'],
    'vega,lyra,nova':['一起看硬件、用量和预约','查一下空闲 GPU、我的用量和剩余额度。','汇总当前负载、今日用量和我的预约。','对比各节点显存、我的用量和额度。'],
  };
  const jointMode=()=>Object.hasOwn(explanationSequences,$('models-purpose').value);
  const promptLimit=8192;
  function promptLength(value){
    // The API counts Unicode code points. Native maxlength truncates UTF-16 on paste.
    let count=0;
    for(const _ of value)count++;
    return count;
  }
  function updateComposer(){
    const prompt=question.value.trim(),length=promptLength(prompt),excess=length-promptLimit;
    const note=$('chat-length');
    note.hidden=excess < -500;
    note.textContent=note.hidden?'':excess>0?'超出 '+excess+' 个字符，请缩短后发送。':length+' / '+promptLimit;
    note.classList.toggle('error',excess>0);
    question.setAttribute('aria-invalid',String(excess>0));
    $('models-send').disabled = !prompt || excess>0 || busy || active(run) || !canContinue ||
      sourceRestricted || !connections.some(item=>item.enabled && item.id===$('models-connection').value) || !modelChangeConfirmed();
    if(branchDraft){
      const back=$('chat-branch-return');
      back.disabled=busy || Boolean(pendingAsk) || active(run);
      const original=drafts.get(branchDraft.conversation_id)?.text;
      back.textContent=prompt && original!==question.value?'放弃未发送的问题，返回原对话':'返回原对话';
    }
    for(const example of examples)example.disabled=busy || Boolean(prompt);
  }
  for(const example of examples){
    example.addEventListener('click',()=>{
      if(busy || run || branchDraft || conversation || example.hidden || $('chat-examples').hidden || question.value.trim())return;
      question.value=example.textContent;
      updateComposer();question.focus();
    });
  }
  $('chat-connect').addEventListener('click',()=>selectPane('settings'));
  question.addEventListener('input',()=>{updateComposer();if(draftNotice)message('');});
  question.addEventListener('keydown',event=>{
    if(event.key!=='Enter' || event.isComposing || event.keyCode===229 || event.shiftKey ||
       event.altKey || event.ctrlKey || event.metaKey || event.repeat || event.defaultPrevented)return;
    if(window.matchMedia?.('(pointer: coarse)').matches)return;
    if(!question.value.trim() || $('models-send').disabled || question.disabled)return;
    event.preventDefault();$('models-question-form').requestSubmit();
  });
  const chatViewport=$('chat-scroll'),latest=$('chat-latest');
  const sending=$('chat-sending'),outgoing=$('chat-outgoing');
  sending.hidden=true;
  const progress=value=>value.state==='pending'?'已收到，等待处理…':'正在回答…';
  // A saved chat turn carries its own status. Only standalone questions need a banner.
  const progressBanner=()=>active(run) && !run.conversation_id?progress(run):'';
  function clearOutgoing(){
    sending.hidden=true;outgoing.textContent='';
  }
  const nearBottom=()=>chatViewport.scrollHeight-chatViewport.clientHeight-chatViewport.scrollTop<64;
  // Keep only the first visible turn and its offset in this login. Reopen
  // from a fresh authorized page; a missing anchor never triggers a fetch.
  const readingPlaces=new Map();
  function storePlace(id,place){
    if(readingPlaces.size>=20)readingPlaces.delete(readingPlaces.keys().next().value);
    readingPlaces.set(id,place);
  }
  function rememberPlace(){
    if(!conversation || !visible || pane!=='chat' || !chatViewport.clientHeight)return;
    readingPlaces.delete(conversation.id);
    if(nearBottom() || sourceRestricted)return;
    const top=chatViewport.getBoundingClientRect().top;
    for(const row of $('models-messages').children){
      const rect=row.getBoundingClientRect();
      if(rect.bottom<=top)continue;
      if(rect.top>=top+chatViewport.clientHeight || !row.dataset.turn)return;
      storePlace(conversation.id,{id:row.dataset.turn,offset:rect.top-top});
      return;
    }
  }
  function restorePlace(id){
    // A connection refresh can finish while the transcript is hidden.
    // Its row positions are measurable only after returning to chat.
    if(pane!=='chat' && !sourceRestricted){
      if(!readingPlaces.has(id))storePlace(id,null);
      return;
    }
    const place=readingPlaces.get(id);
    readingPlaces.delete(id);
    const row=place && !sourceRestricted && Array.from($('models-messages').children)
      .find(item=>item.dataset.turn===place.id);
    if(!row || !chatViewport.clientHeight){scrollEnd();return;}
    const rect=row.getBoundingClientRect();
    chatViewport.scrollTop+=rect.top-chatViewport.getBoundingClientRect().top-
      Math.max(place.offset,Math.min(0,44-rect.height));
    latestVisibility();
  }
  function latestVisibility(){
    latest.hidden=!visible || pane!=='chat' || !conversation || !chatViewport.clientHeight || nearBottom();
  }
  function scrollEnd(){
    chatViewport.scrollTop=chatViewport.scrollHeight;
    latest.hidden=true;
  }
  // A long answer arrives as one block. Keep its first line on screen, not just
  // the last few lines. Never move the outer page or interrupt a history read.
  function followAnswer(follow){
    if(!follow || !visible || pane!=='chat'){latestVisibility();return;}
    const answer=run?.state==='completed' && run.conversation_id &&
      $('models-messages').lastElementChild?.querySelector('.model-answer-text');
    if(!answer || !chatViewport.clientHeight){scrollEnd();return;}
    const start=chatViewport.scrollTop+answer.getBoundingClientRect().top-chatViewport.getBoundingClientRect().top;
    chatViewport.scrollTop=Math.max(0,Math.min(chatViewport.scrollHeight-chatViewport.clientHeight,start-44));
    latestVisibility();
  }
  chatViewport.addEventListener('scroll',latestVisibility,{passive:true});
  latest.addEventListener('click',()=>{
    scrollEnd();
    (question.disabled?chatViewport:question).focus({preventScroll:true});
  });
  if(window.ResizeObserver){
    const observer=new window.ResizeObserver(latestVisibility);
    observer.observe(chatViewport);
    observer.observe($('models-messages'));
  }
  function modelChangeConfirmed() {
    if (!branchDraft?.changeModel) return true;
    const target = connections.find(item => item.id === $('models-connection').value), saved = branchDraft.confirmedTarget;
    if (pendingAsk) return Boolean($('models-model-change-confirm').checked && saved && pendingAsk.connection_id === saved.id && pendingAsk.expected_connection_version === saved.version && (branchDraft.recover_run_id ? pendingAsk.recover_run_id === branchDraft.recover_run_id : pendingAsk.parent_conversation_id === branchDraft.conversation_id && pendingAsk.parent_turn === branchDraft.turn));
    return Boolean($('models-model-change-confirm').checked && target && saved && target.enabled && (target.owned || target.shared) && saved.id === target.id && saved.version === target.version);
  }
  function navigationControls(){
    const blocked=Boolean((busy && !selecting) || active(run));
    $('models-new-chat').disabled=blocked;
    $('models-conversation').disabled=blocked;
    for(const button of $('models-history-list').children){
      button.disabled=blocked;
      button.setAttribute('aria-busy',String(selecting?.legacy===button.dataset.run));
    }
    for(const button of $('chat-recent').children){
      button.disabled=blocked;
      button.setAttribute('aria-busy',String(selecting?.id===button.dataset.thread));
    }
  }
  function branchable(item) {
    return item?.source_access !== 'restricted' && !item?.role_dialogue && item?.state === 'completed' &&
      item.answer && item.conversation_id && (item.parent?.depth || 0) < 8;
  }
  const switchLatest = $('chat-switch-model');
  function canSwitchLatest() {
    // An active thread with readable history can lose its pinned model even
    // when the replacement personal connection keeps the same ID.
    const replaced = canContinue === false && !conversation?.ending;
    return !sourceRestricted && conversation && branchable(run) && run.id === turns.at(-1)?.id &&
      run.conversation_id === conversation.id && run.turn_index === conversation.version &&
      connections.some(item => (item.id !== run.connection_id || replaced) && item.enabled && (item.owned || item.shared));
  }
  switchLatest.addEventListener('click', () => {
    if (visible && canSwitchLatest()) forkFrom(run, true);
  });
  function controls() {
    switchLatest.hidden = !canSwitchLatest();
    switchLatest.disabled = busy || active(run) || held() || Boolean(pendingAsk);
    updateComposer();
    draftPicker.disabled=restoreButton.disabled=busy || active(run) || Boolean(branchDraft || pendingAsk);
    $('models-refresh').disabled=busy || saving || active(run);
    navigationControls();
    catalog.controls();
    dailyBudget.controls();
    $('chat-options').hidden=Boolean(conversation && !conversation.limits && !branchDraft);
    $('models-connection').disabled = busy || active(run) || Boolean(conversation) || Boolean(branchDraft && !branchDraft.changeModel) || Boolean(branchDraft?.changeModel && pendingAsk);
    $('models-model-change-confirm').disabled = busy || active(run) || Boolean(pendingAsk) ||
      !branchDraft?.changeModel || !$('models-connection').value;
    $('models-purpose').disabled = busy || active(run) || Boolean(conversation || branchDraft);
    const readingEarlier=selecting?.older===true;
    const drafting=active(run) && conversation && canContinue && !sourceRestricted;
    question.disabled = sourceRestricted || (busy && !initialDraft && !readingEarlier) || (active(run) && !drafting) || !canContinue || Boolean(branchDraft?.changeModel && pendingAsk);
    question.placeholder=initialDraft?'可以先写问题，模型就绪后再发送':drafting?'可以先写下一条，回答结束后再发送':'发消息给 Aris';
    moreButton.disabled=Boolean(pageRead) || busy || active(run) || !historyReady;
    for (const id of ['models-older-turns', 'chat-find-older']) $(id).disabled = busy || active(run) || Boolean(pendingAsk);
    for (const id of ['models-search', 'models-search-prompts', 'models-history-purpose', 'models-history-period', 'models-history-day', 'models-search-submit', 'models-search-clear', 'models-title-input', 'models-rename-save', 'models-rename-cancel']) $(id).disabled = busy || active(run);
    $('models-rename').disabled = busy || active(run) || !conversation || held();
    $('models-end').hidden = !conversation || Boolean(conversation.ending);
    $('models-end').disabled = busy || active(run) || held();
    $('models-dialogue-settings').hidden = Boolean(conversation);
    for (const id of ['models-max-turns', 'models-max-tokens', 'models-max-cost', 'models-accept-until', 'models-end-confirm', 'models-end-cancel']) $(id).disabled = busy || active(run) || Boolean(branchDraft?.changeModel && pendingAsk);
    if (jointMode()) $('models-max-turns').disabled = true;
    document.querySelectorAll('[data-model-proposal]').forEach(node => node.disabled = busy || active(run) || held());
    document.querySelectorAll('[data-model-fork], [data-model-switch]').forEach(node => node.disabled = busy || active(run) || held() || Boolean(pendingAsk));
    document.querySelectorAll('[data-model-reuse]').forEach(node=>node.disabled=question.disabled || held() || Boolean(pendingAsk));
    document.querySelectorAll('[data-model-retry]').forEach(node => node.disabled = busy || active(run) || held() || !canContinue || Boolean(pendingAsk));
    document.querySelectorAll('[data-model-recover]').forEach(node => node.disabled = busy || active(run) || held() || Boolean(pendingAsk));
    $('models-cancel').hidden = !active(run);
    $('models-cancel').disabled = busy;

    for (const id of ['models-save', 'models-new', 'models-edit']) $(id).disabled = saving;
    $('models-pricing-enabled').disabled = saving; pricingControls();
    for (const id of ['models-confirm-save', 'models-confirm-cancel', 'models-confirm-close']) $(id).disabled = saving;
  }
  function clearTimer() {
    ++pollVersion; clearTimeout(timer); timer=null; pollFailures=0; offerResume();
  }
  function clear() {
    stopRestoring();readingPlaces.clear();
    clearOutgoing();
    initialDraft=false;showHistory(true);drafts.clear();newDrafts.length=0;updateDraftPicker();selectPane('chat');
    $('chat-options').open=false;
    catalog.clear();
    usage.clear();
    dailyBudget.clear();
    conversationUsage.clear();
    stopPaging();selecting?.controller.abort();searchRead?.abort();searchRead=null;
    selecting=null;version++; visible = false; busy = saving = false; run = null; connections = [];
    editId = null; proposed = null; pendingAsk = null; branchDraft = null; recent = []; clearTimer(); chatgpt.clear();
    sourceRestricted=false; conversation = null; conversations = []; turns = []; olderTurn = null; moreChats = false; canContinue = true;
    historyReady=true;++searchVersion; clearTimeout(searchDelay); searchDelay=null;
    searchPanel(false);filterPanel(false);
    periodQuery=null;dateFilter.value=dayFilter.value='';
    searchPrompts.checked=searchedPrompts=false;
    searchQuery = ''; purposeQuery = ''; conversationCursor = null; $('models-search').value = ''; $('models-history-purpose').value = ''; closeRename(); closeEnding(); resetLimits();
    $('models-purpose').value = 'resources';
    renderConversationList(); renderThread();
    $('models-key').value = ''; $('models-question').value = '';
    $('models-pricing-enabled').checked = false; pricingControls();
    $('models-input-price').value = ''; $('models-output-price').value = '';
    $('models-fixed-links').hidden = true;
    $('models-answer-text').textContent = ''; $('models-answer').hidden = true;
    $('models-history-list').replaceChildren(); $('models-history').hidden = true;
    $('models-usage').replaceChildren(); $('models-usage-rows').replaceChildren(); $('models-usage-breakdown').hidden = true; $('models-confirm').close(); message(''); controls();
  }
  function configureConnection(value = null) {
    catalog.clear();
    editId = value?.id || crypto.randomUUID(); editVersion = value?.version || 0;
    $('models-label').value = value?.label || '';
    $('models-protocol').value = value?.configuration?.protocol || 'chat_completions';
    $('models-url').value = value?.configuration?.base_url || 'https://api.openai.com/v1';
    $('models-model').value = value?.model || '';
    $('models-chat-limit').value = value?.configuration?.chat_token_parameter || 'max_tokens';
    $('models-chat-role').value = value?.configuration?.chat_instructions_role || 'system';
    $('models-anthropic-version').value = value?.configuration?.anthropic_version || '2026-10-21';
    $('models-key').value = ''; $('models-key').required = !value;
    $('models-key').placeholder = value ? '留空保留原密钥' : '';
    $('models-shared').checked = value?.shared === true;
    $('models-enabled').checked = value?.enabled !== false;
    $('models-pricing-enabled').checked = Boolean(value?.pricing);
    $('models-input-price').value = value?.pricing?.input_usd_per_million ?? '';
    $('models-output-price').value = value?.pricing?.output_usd_per_million ?? '';
    pricingControls();
    $('models-refresh').disabled=busy || saving || active(run);
    navigationControls();
    catalog.controls();
  }
  function pricingControls() {
    for (const id of ['models-input-price','models-output-price']) $(id).disabled = !$('models-pricing-enabled').checked || saving;
  }
  function requireModelChoice(){
    const select=$('models-connection');
    select.append(new Option('请重新选择模型',''));
    select.value='';
  }
  function renderModelChoices() {
    if (branchDraft?.changeModel && pendingAsk) return;
    const previous = $('models-connection').value, usable = connections.filter(item => item.enabled && (item.owned || item.shared));
    const choices = usable.map(item => new Option(item.label+' · '+item.model,item.id));
    if (branchDraft?.changeModel) choices.unshift(new Option('选择要使用的模型',''));
    $('models-connection').replaceChildren(...choices);
    if (!usable.length) $('models-connection').append(new Option('尚未配置可用的模型连接', ''));
    $('models-connection').value = usable.some(item => item.id === previous) ? previous : branchDraft?.changeModel ? '' : usable[0]?.id || '';
  }
  function renderConnections(value) {
    catalog.clear();
    connections = value.connections;
    $('models-fixed-links').hidden = connections.some(item => item.enabled);
    chatgpt.render(value.chatgpt, connections);
    renderModelChoices();
    $('models-settings').hidden = !value.can_manage_shared;
    usage.configure(value.can_manage_shared);
    dailyBudget.configure(value.can_manage_shared);
    const editable = connections.filter(item => item.editable && item.protocol !== 'chatgpt_responses');
    $('models-edit').replaceChildren(new Option('新增连接', ''), ...editable.map(item => new Option(item.label, item.id)));
    if (!editId || !connections.some(item => item.id === editId)) configureConnection();
    else $('models-edit').value = editId;
    recent = value.recent_runs; renderHistory();
    if (!searchQuery && !purposeQuery && !periodQuery) {
      conversations = value.conversations; moreChats = value.conversations_more;
      const last = conversations.at(-1); conversationCursor = moreChats && last ? {before:last.updated_at,before_id:last.id} : null;
    }
    renderConversationList();
    if (value.active_run) { run = value.active_run; }
    controls();
  }
  const historyToggle=$('chat-sidebar-toggle');
  let historyOpen=true;
  function showHistory(open){
    historyOpen=open;
    historyToggle.title=open?'收起历史对话':'展开历史对话';
    historyToggle.setAttribute('aria-label',historyToggle.title);
    historyToggle.setAttribute('aria-expanded',String(open));
    $('assistant-chat-pane').classList.toggle('history-hidden',!open);
  }
  historyToggle.addEventListener('click',()=>{
    const atEnd=chatViewport.scrollHeight-chatViewport.scrollTop-chatViewport.clientHeight<32;
    showHistory(!historyOpen);
    if(atEnd)chatViewport.scrollTop=chatViewport.scrollHeight;
    latestVisibility();
  });
  function renderConversationList() {
    updateDraftPicker();
    const shown = conversation && !conversations.some(item => item.id === conversation.id) ? [conversation, ...conversations] : conversations;
    const date=new Intl.DateTimeFormat('zh-CN',{timeZone:session().session?.actor?.timezone || 'UTC',year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'});
    const rows=shown.map(item=>{
      if(!item.updated_at)return {item,day:'',time:'',updated:''};
      const part=Object.fromEntries(date.formatToParts(new Date(item.updated_at)).map(p=>[p.type,p.value]));
      const day=part.year+'/'+part.month+'/'+part.day,time=part.hour+':'+part.minute;
      return {item,day,time,updated:day+' '+time};
    });
    $('models-conversation').replaceChildren(new Option('新对话', ''), ...rows.map(({item,updated}) => {
      const pinned=(searchQuery || purposeQuery || periodQuery) && !conversations.some(result => result.id === item.id);
      return new Option((drafts.has(item.id)?'草稿 · ':'')+(pinned?'当前对话 · ':'')+(updated?updated+' · ':'')+item.title,item.id);
    }));
    if (conversation) $('models-conversation').value = conversation.id;
    const history=[];
    let previousDay;
    for(const {item,day,time,updated} of rows){
      const pinned=conversation===item && !conversations.some(result=>result.id===item.id);
      if(pinned || (day && day!==previousDay)){
        const label=element('h3',pinned?'当前对话':day,'chat-day');
        if(pinned)label.dataset.pinned='true';
        history.push(label);
      }
      previousDay=pinned?'':day;
      const button=element('button',undefined,'chat-link');
      button.type='button';button.title=item.title;
      button.append(element('span',item.title));
      if(drafts.has(item.id)){
        button.classList.toggle('has-draft',true);
        button.append(element('small','草稿'));
      }
      if(updated){
        const timestamp=element('time',time);
        timestamp.dateTime=item.updated_at;
        button.append(timestamp);
        button.title+=' · 更新于 '+updated;
        button.setAttribute('aria-label',item.title+(drafts.has(item.id)?' · 草稿':'')+' · '+updated);
      }
      button.setAttribute('aria-current',String(item.id===conversation?.id));
      button.dataset.thread=item.id;
      if(pinned)button.dataset.pinned='true';
      button.addEventListener('click',()=>openHistoryResult(item.id));
      history.push(button);
    }
    $('chat-recent').dataset.ready=String(historyReady && conversations.length>0);
    $('chat-recent').replaceChildren(...history);
    if(selecting?.id)$('models-conversation').value=selecting.id;
    navigationControls();
    moreButton.hidden=!moreChats || !historyReady;
    updateFilterButtons();
    $('models-search-note').hidden = !searchQuery && !purposeQuery && !periodQuery;
    const purposeLabel={resources:'资源助手',chat:'通用对话',vega:'Vega',lyra:'Lyra',nova:'Nova'}[purposeQuery];
    $('models-search-note').textContent = searchQuery || purposeQuery || periodQuery ? [purposeLabel,periodQuery?.label,searchQuery?(searchedPrompts?'标题或提问包含“':'标题包含“')+searchQuery+'”':null].filter(Boolean).join(' · ')+'：'+conversations.length+(moreChats?' 条以上':' 条') : '';
  }
  function closeRename() {
    renameDraft = null; $('models-rename-form').hidden = true; $('models-title-input').value = '';
  }
  function closeEnding() {
    endingDraft = null; $('models-end-dialog').close(); $('models-end-status').textContent = '';
  }
  function resetLimits() {
    explanationTurns=null;
    if(jointMode())$('models-purpose').value='resources';
    $('models-model-change-confirm').checked = false;
    $('models-max-turns').value = ''; $('models-max-tokens').value = ''; $('models-max-cost').value = ''; $('models-accept-until').value = ''; $('chat-options').open = false;
  }
  const chatZone=()=>session().session?.actor?.timezone || 'UTC';
  function requestedLimits() {
    const count = jointMode() ? '1' : $('models-max-turns').value, until = $('models-accept-until').value, tokens = Number($('models-max-tokens').value || 0);
    if (!Number.isInteger(tokens) || tokens < 0 || tokens > 1000000000000) throw Error('累计 Token 阈值须为 0 至 1,000,000,000,000 的整数；0 表示不限。');
    const cost = $('models-max-cost').value.trim() || '0';
    if (!/^\d{1,7}(?:\.\d{1,6})?$/.test(cost) || Number(cost) > 1000000) throw Error('费用阈值须为 0 至 1,000,000 USD，最多六位小数；0 表示不限。');
    if (!count && !until && !tokens && !Number(cost)) return null;
    const max = count ? Number(count) : 2000;
    if (!Number.isInteger(max) || max < 1 || max > 2000) throw Error('问题上限须为 1 至 2000 的整数。');
    const value = {max_turns:max};
    if (tokens) value.max_tokens = tokens;
    if (Number(cost)) value.max_cost_usd = cost;
    if (until) {
      const deadline=window.arisZonedClock(chatZone()).resolve(until).getTime(),distance=deadline-Date.now();
      if (!Number.isFinite(deadline) || distance < 60000 || distance > 30*86400000) throw Error('截止时间须在 1 分钟至 30 天后。');
      value.accept_until = new Date(deadline).toISOString();
    }
    return value;
  }
  async function refreshDialogue() {
    if (!conversation) return;
    const epoch = session().epoch, id = conversation.id,shown=conversation;
    const value = await call({action:'conversation',conversation_id:id});
    if (!current(epoch) || conversation?.id !== id) return;
    if((shown!==conversation || pendingAsk) && !restrictedPage(value))return;
    if(restrictedPage(value) || value.conversation.version!==conversation.version){
      return loadConversation(id,false,()=>true,undefined,value);
    }
    const preserveMessages=!sourceRestricted && canContinue===value.can_continue;
    conversation = value.conversation; sourceRestricted=false; canContinue = value.can_continue; keepConversation(conversation);
    renderConversationList(); renderThread({preserveMessages}); controls();
    await conversationUsage.refreshVisible();
  }
  function keepConversation(value) {
    const outside=periodQuery && !(Date.parse(value.updated_at)>=Date.parse(periodQuery.range.updated_from) &&
      Date.parse(value.updated_at)<Date.parse(periodQuery.range.updated_until));
    const inResults=conversations.some(item=>item.id===value.id);
    const titleMatch=value.title.toLowerCase().includes(searchQuery.toLowerCase());
    if (outside || (purposeQuery && !inResults) || (!titleMatch && !(searchedPrompts && inResults))) {
      conversations = conversations.filter(item => item.id !== value.id); return;
    }
    if (!conversations.some(item => item.id === value.id)) conversations.unshift(value);
    else conversations = conversations.map(item => item.id === value.id ? value : item);
  }
  function searchPanel(open){
    $('chat-search').dataset.open=String(open);
    $('chat-search-toggle').setAttribute('aria-expanded',String(open));
    $('chat-search-toggle').textContent=open?'收起':'搜索';
    if(open)$('models-search').focus();
  }
  function historyPeriod(){
    const kind=dateFilter.value;
    if(!kind)return null;
    const zone=chatZone(),[monday,today]=window.arisCalendarRange(zone,'week');
    let from=monday,to=today;
    if(kind==='previous_week')[from,to]=window.arisCalendarRange(zone,'previous_week');
    if(kind==='today')from=today;
    if(kind==='day'){
      from=to=dayFilter.value;
      if(!from || from>today)throw Error('请选择今天或更早的日期。');
    }
    const dates=window.arisCalendarWindow(zone,from,to);
    const label=from===to?from:from.slice(5)+' 至 '+to.slice(5);
    return {label,range:{updated_from:dates.start_at,updated_until:dates.end_at}};
  }
  function filterPanel(open){
    dateFilter.hidden=!open;
    dayFilter.hidden=!open || dateFilter.value!=='day';
    $('models-history-purpose').hidden=!open;
    $('chat-filter-toggle').setAttribute('aria-expanded',String(open));
    if(open)$('models-history-purpose').focus();
  }
  function updateFilterButtons(){
    const purpose=$('models-history-purpose').value;
    $('chat-filter-toggle').dataset.active=String(Boolean(purpose || dateFilter.value));
    $('models-search').placeholder=searchPrompts.checked?'搜索标题和提问':'搜索对话标题';
    $('models-search').setAttribute('aria-label',searchPrompts.checked?'按标题和本人提问查找':'按标题查找');
    $('chat-search-scope').hidden=!searchPrompts.checked && !$('models-search').value.trim();
    $('models-search-clear').hidden=!(searchPrompts.checked || searchQuery || purposeQuery || periodQuery || dateFilter.value || purpose || $('models-search').value.trim());
  }
  $('chat-search-toggle').addEventListener('click',()=>searchPanel($('chat-search').dataset.open!=='true'));
  $('chat-filter-toggle').addEventListener('click',()=>filterPanel($('models-history-purpose').hidden));
  function pageStatus(label='更多对话'){
    moreButton.textContent=label;
    moreButton.setAttribute('aria-busy',String(Boolean(pageRead)));
    moreButton.disabled=Boolean(pageRead) || busy || active(run) || !historyReady;
  }
  function stopPaging(){
    pageRead?.abort();pageRead=null;
    pageStatus();
  }
  function queueSearch(event){
    stopPaging();moreButton.hidden=true;
    updateFilterButtons();
    historyReady=false;$('chat-recent').dataset.ready='false';clearTimeout(searchDelay);++searchVersion;searchRead?.abort();
    if(event.isComposing || !visible)return;
    searchDelay=setTimeout(findConversations,300);
  }
  async function findConversations() {
    stopPaging();
    updateFilterButtons();
    clearTimeout(searchDelay);
    historyReady=false;$('chat-recent').dataset.ready='false';
    const token=++searchVersion, epoch=session().epoch;
    if(!current(epoch))return;
    const query=$('models-search').value.trim(), purpose=$('models-history-purpose').value;
    const include=Boolean(searchPrompts.checked);
    const kind=dateFilter.value,day=dayFilter.value;
    searchRead?.abort();
    const controller=searchRead=new AbortController();
    const note=$('models-search-note');
    const fresh=()=>current(epoch) && token===searchVersion &&
      include===Boolean(searchPrompts.checked) && kind===dateFilter.value && day===dayFilter.value && query===$('models-search').value.trim() && purpose===$('models-history-purpose').value;
    note.hidden=false;note.textContent='正在查找…';
    $('models-more-chats').hidden=true;
    try {
      let period;
      try{period=historyPeriod();}catch(error){note.textContent=error.message+' 仍显示上次结果。';return;}
      const value=await call({action:'conversations',search:query,...(query && include?{include_prompts:true}:{}),...(purpose?{purpose}:{}),...period?.range},controller);
      if(!fresh())return;
      historyReady=true;pageStatus();searchedPrompts=Boolean(query && include);
      searchQuery=query;purposeQuery=purpose;periodQuery=period;conversations=value.items;moreChats=Boolean(value.before);
      conversationCursor=moreChats?{before:value.before,before_id:value.before_id}:null;
      renderConversationList();
    }catch{
      if(fresh()){
        note.hidden=false;note.textContent='查找失败，仍显示上次结果。请重新查找。';
      }
    }finally{if(controller===searchRead)searchRead=null;}
  }
  function stopSelecting(){
    if(!selecting)return;
    selecting.controller.abort();
    selecting=null;busy=false;
    $('models-conversation').value=conversation?.id || '';
    controls();message('');
  }
  function newChat() {
    stopSelecting();
    if (busy || active(run)) return;
    rememberPlace();rememberDraft();rememberThread(null);closeRename(); closeEnding(); resetLimits();
    clearTimer(); sourceRestricted=false; conversation = null; turns = []; olderTurn = null; canContinue = true; run = null; pendingAsk = null; branchDraft = null; renderModelChoices();
    $('models-question').value = ''; $('models-answer-text').textContent = ''; $('models-answer').hidden = true;
    renderConversationList(); renderThread(); message(''); controls(); $('chat-options').open=false;question.focus();
  }
  function suggestDevice({node,gpuIndex}){
    if(!visible || !session().session?.nodes?.includes(node) || !Number.isInteger(gpuIndex) || gpuIndex<0)return;
    selectPane('chat');
    if(busy || active(run) || pendingAsk || held() || resumeMode)return;
    if(branchDraft || renameDraft || endingDraft || question.value.trim()){
      message('已保留当前编辑内容。请先完成或清空草稿，再从 GPU 详情提问。');
      draftNotice=true;
      return;
    }
    $('models-purpose').value='vega';
    newChat();
    question.value='请查询 '+node+' 的 GPU '+gpuIndex+' 当前状态，说明利用率、显存占用和温度。';
    updateComposer();
    if(!$('models-connection').value)message('请先在「模型连接」中设置模型，再发送问题。');
  }
  restoreButton.addEventListener('click',()=>restoreDraft(0));
  draftPicker.addEventListener('change',()=>{
    const choice=draftPicker.value;
    draftPicker.value='';
    if(choice.startsWith('thread:')){
      const id=choice.slice(7);
      if(!busy && !held() && !pendingAsk && !branchDraft && drafts.has(id))void chooseConversation(id);
    }else if(choice!=='')restoreDraft(Number(choice));
  });
  function restoreDraft(index){
    if(!newDrafts[index] || busy || active(run) || branchDraft || pendingAsk || held())return;
    const [saved]=newDrafts.splice(index,1);
    updateDraftPicker();
    const compatible=sameConnection(saved);
    newChat();
    if(compatible)$('models-connection').value=saved.id;
    else requireModelChoice();
    draftFields.forEach((key,i)=>{$('models-'+key).value=saved.fields[i];});
    explanationTurns=saved.explanationTurns;
    question.value=saved.text;
    renderThread();controls();question.focus();
    message(compatible?'已恢复新对话草稿，尚未发送。':'已恢复文字，原模型连接有变化，请重新选择模型。',!compatible);
    draftNotice=true;
  }
  $('chat-branch-return').addEventListener('click',async()=>{
    if(!branchDraft || !visible || busy || held() || pendingAsk || active(run) || sourceRestricted)return;
    const id=branchDraft.conversation_id;
    // Keep the draft and chosen model in place until the parent can be read.
    await chooseConversation(id);
  });
  function forkFrom(item, changeModel = false) {
    if(sourceRestricted || item.source_access==='restricted' || pendingAsk)return;
    if (busy || active(run) || held()) return;
    const carry=changeModel && question.value.trim()?question.value:'';
    if (!changeModel && !connections.some(value => value.id === item.connection_id && value.enabled)) {
      message('原模型连接当前不可用；请新建对话并选择模型。', true); return;
    }
    const sourceTitle = conversation?.title || '原对话';
    newChat();
    branchDraft = {conversation_id:item.conversation_id,turn:item.turn_index,connection_id:item.connection_id,purpose:item.purpose,title:sourceTitle,changeModel};
    renderModelChoices(); $('models-connection').value = changeModel ? '' : item.connection_id;
    $('models-purpose').value = item.purpose;
    question.value=carry;
    renderThread(); controls();
    (changeModel?$('models-connection'):question).focus();
    message(carry?'已复制草稿，原对话仍保留草稿。请选择模型，核对后再发送。':'');
  }
  function retryQuestion(item, epoch) {
    if (!current(epoch) || busy || active(run) || held() || !canContinue || !conversation || conversation.id !== item.conversation_id || conversation.version !== item.turn_index || run?.id !== item.id) return;
    if (pendingAsk) {
      message('上次发送的结果尚未确认，请先刷新查看；输入框中的问题已保留。', true); return;
    }
    if (!connections.some(value => value.id === item.connection_id && value.enabled && (value.owned || value.shared))) {
      message('原模型连接当前不可用；请检查连接，或新建对话并选择模型。', true); return;
    }
    const draft = $('models-question').value.trim();
    if (draft && draft !== item.prompt) {
      message('输入框中已有未发送的问题，请先发送或清空，再重新提问。', true); return;
    }
    pendingAsk = null;
    $('models-question').value = item.prompt; updateComposer();$('models-question').focus();
    message('问题已放回输入框。点击“发送”会重新调用模型，可能产生新的费用。');
  }
  function recoverQuestion(item, epoch) {
    if (!current(epoch) || busy || active(run) || held() || !conversation || conversation.id !== item.conversation_id || conversation.version !== item.turn_index || run?.id !== item.id) return;
    if (pendingAsk) { message('上次发送的结果尚未确认，请先刷新查看；问题已保留。', true); return; }
    const draft = $('models-question').value.trim();
    if (draft && draft !== item.prompt) { message('输入框中已有未发送的问题，请先发送或清空，再换模型重新提问。', true); return; }
    const title = conversation.title;
    newChat();
    branchDraft = {recover_run_id:item.id,conversation_id:item.conversation_id,turn:item.turn_index,purpose:item.purpose,title,changeModel:true};
    renderModelChoices(); $('models-connection').value = ''; $('models-purpose').value = item.purpose;
    $('models-question').value = item.prompt;
    renderThread(); controls(); $('models-question').focus();
    message('请选择模型并确认发送上下文。点击“发送”才会重新调用，可能产生新的费用；原失败记录保留。');
  }
  const findBar=$('chat-find'),findInput=$('chat-find-input'),findToggle=$('chat-find-toggle');
  let searchThread=null, hits=[], hit=-1, findVersion=0;
  const findOlder=$('chat-find-older'),jump=$('chat-jump');
  function questionIndex(){
    jump.replaceChildren();
    jump.hidden=true;
    if(!conversation || sourceRestricted || searchThread!==conversation.id)return;
    const options=[];
    for(const item of turns){
      if(!item.prompt || item.source_access==='restricted')continue;
      const text=Array.from(item.prompt.trim().replace(/\s+/gu,' '));
      const title=text.slice(0,40).join('')+(text.length>40?'…':'');
      options.push(new Option(item.turn_index+' · '+title,item.id+'-q'));
    }
    if(options.length<2)return;
    const placeholder=new Option('跳转到提问','');
    placeholder.disabled=true;
    jump.replaceChildren(placeholder,...options);
    jump.value='';
    jump.hidden=Boolean(findInput.value.trim());
  }
  jump.addEventListener('change',()=>{
    if(jump.hidden || !jump.value || !searchThread || searchThread!==conversation?.id || sourceRestricted)return;
    const key=jump.value;
    jump.value='';
    for(const row of $('models-messages').children){
      const prompt=Array.from(row.children).find(field=>field.dataset.messageKey===key);
      if(prompt && key.endsWith('-q')){
        closeFind();
        prompt.tabIndex=-1;
        prompt.focus({preventScroll:true});
        prompt.scrollIntoView({block:'start',inline:'nearest'});
        return;
      }
    }
  });
  // Ranges keep the original markdown, code copy controls and selection intact.
  const matchPaint='aris-chat-term';
  function paintMatches(field,term){
    if(!window.CSS?.highlights || !window.Highlight || !document.createTreeWalker || !term)return null;
    const text=field.textContent;
    const pattern=new RegExp(term.replace(/[.*+?^$()|[\]\\]/g,'\\$&'),'giu');
    const walker=document.createTreeWalker(field,4); // SHOW_TEXT
    let offset=0,node=walker.nextNode(),match;
    const ranges=[];
    while(node && ranges.length<128 && (match=pattern.exec(text))){
      const end=match.index+match[0].length;
      while(node && offset+node.length<=match.index){offset+=node.length;node=walker.nextNode();}
      if(!node)break;
      const range=document.createRange();
      range.setStart(node,match.index-offset);
      while(node && offset+node.length<end){offset+=node.length;node=walker.nextNode();}
      if(!node)break;
      range.setEnd(node,end-offset);
      ranges.push(range);
    }
    if(!ranges.length)return null;
    window.CSS.highlights.set(matchPaint,new window.Highlight(...ranges));
    return ranges[0];
  }
  function selectHit(index,move){
    window.CSS?.highlights?.delete(matchPaint);
    hits[hit]?.classList.toggle('chat-match',false);
    hit=hits.length?(index+hits.length)%hits.length:-1;
    $('chat-find-previous').disabled=$('chat-find-next').disabled=hits.length<2;
    findOlder.hidden=!olderTurn || !searchThread || sourceRestricted || !findInput.value.trim();
    $('chat-find-count').textContent=!findInput.value.trim()?'':hit<0?(findOlder.hidden?'未找到':'本页未找到'):(hit+1)+' / '+hits.length;
    if(hit<0)return;
    hits[hit].classList.toggle('chat-match',true);
    const range=paintMatches(hits[hit],findInput.value.trim());
    if(!move)return;
    if(!range || !chatViewport.clientHeight){
      hits[hit].scrollIntoView({block:'center',inline:'nearest'});return;
    }
    const rect=range.getBoundingClientRect();
    chatViewport.scrollTop+=rect.top-chatViewport.getBoundingClientRect().top-(chatViewport.clientHeight-rect.height)/2;
    // Reveal matches in wide tables and code without scrolling the whole page.
    for(let box=range.startContainer.parentElement;box && box!==chatViewport;box=box.parentElement){
      if(box.scrollWidth<=box.clientWidth)continue;
      const bounds=box.getBoundingClientRect(),target=range.getBoundingClientRect();
      if(target.left<bounds.left || target.right>bounds.right)box.scrollLeft+=target.left-bounds.left-16;
    }
  }
  function findMessages(move){
    const query=findInput.value.trim().toLowerCase();
    jump.hidden=Boolean(query) || jump.children.length<3;
    hits[hit]?.classList.toggle('chat-match',false);
    const previous=move?null:hits[hit]?.dataset.messageKey;
    hits=[];
    if(query && searchThread && !sourceRestricted){
      for(const row of $('models-messages').children){
        for(const field of row.children){
          if(field.dataset.messageKey && field.textContent.toLowerCase().includes(query))hits.push(field);
        }
      }
    }
    const last=hits.findIndex(node=>node.dataset.messageKey===previous);
    hit=-1;selectHit(last<0?hits.length-1:last,move);
  }
  function closeFind(focus=false){
    findVersion++;searchThread=null;findBar.hidden=true;findInput.value='';questionIndex();findMessages(false);
    findToggle.setAttribute('aria-expanded','false');
    if(focus)findToggle.focus();
  }
  findToggle.addEventListener('click',()=>{
    if(!conversation || sourceRestricted)return;
    if(!findBar.hidden){closeFind(true);return;}
    searchThread=conversation.id;findBar.hidden=false;findToggle.setAttribute('aria-expanded','true');
    questionIndex();findMessages(false);findInput.focus();
  });
  $('chat-find-close').addEventListener('click',()=>closeFind(true));
  $('chat-find-previous').addEventListener('click',()=>selectHit(hit-1,true));
  $('chat-find-next').addEventListener('click',()=>selectHit(hit+1,true));
  findInput.addEventListener('input',event=>{findVersion++;if(!event.isComposing)findMessages(true);});
  findOlder.addEventListener('click',async()=>{
    if(findOlder.hidden || findOlder.disabled || !olderTurn || !searchThread || sourceRestricted)return;
    const previous=new Set(hits.map(item=>item.dataset.messageKey));
    const epoch=session().epoch,thread=searchThread,token=++findVersion,term=findInput.value;
    const loaded=await chooseConversation(thread,true);
    if(!loaded || document.activeElement===question || token!==findVersion || !current(epoch) || searchThread!==thread || term!==findInput.value)return;
    const added=hits.filter(item=>!previous.has(item.dataset.messageKey));
    if(added.length)selectHit(hits.indexOf(added.at(-1)),true);
    else if(hits.length)$('chat-find-count').textContent+=' · 无新增';
    findInput.focus();
  });
  findBar.addEventListener('keydown',event=>{
    if(event.isComposing || event.keyCode===229)return;
    if(event.key==='Escape'){event.preventDefault();closeFind(true);}
    if(event.key==='Enter' && event.target===findInput){event.preventDefault();selectHit(hit+(event.shiftKey?-1:1),true);}
  });
  function renderThread({preserveMessages=false,prepend=null}={}) {
    if(!preserveMessages)closeReading?.();
    findToggle.hidden=sourceRestricted;
    if(!conversation || sourceRestricted || conversation.id!==searchThread)closeFind();
    conversationUsage.select(conversation?.id || null);
    $('chat-title').hidden=!conversation;
    if(!conversation)latest.hidden=true;
    $('chat-start').hidden=Boolean(conversation || run || !sending.hidden);
    const available=connections.some(item=>item.enabled && (item.owned || item.shared));
    const [greeting,...prompts]=starters[$('models-purpose').value] || starters.resources;
    const branching=Boolean(branchDraft && !sourceRestricted);
    $('chat-branch-origin').hidden=!branching;
    $('chat-branch-source').textContent=branching?branchDraft.title+' · 第 '+branchDraft.turn+' 轮':'';
    $('chat-branch-info').textContent=!branching?'':branchDraft.recover_run_id?
      '选择模型后重新提问，原失败记录和用量会保留。':
      (branchDraft.changeModel?'先选择模型并核对上下文。':'沿用原模型和对话用途。')+'发送后创建分支，原对话保持不变。';
    $('chat-greeting').textContent=branching?(branchDraft.recover_run_id?'换模型重新提问':'从这里继续'):(available?greeting:'先连接模型，开始对话');
    $('chat-connect').hidden=available || branching;
    $('chat-examples').hidden=branching || !available || !prompts.length;
    examples.forEach((button,i)=>{button.hidden=!prompts[i];button.textContent=prompts[i] || '';});
    $('models-thread').hidden = !conversation;
    $('models-deadline-zone').textContent=chatZone()==='America/Vancouver'?'温哥华时间':chatZone();
    $('models-thread-title').textContent = conversation?.title || '';
    $('models-thread-title').title=conversation?.title || '';
    $('models-older-turns').hidden = !olderTurn;
    const parent = turns.find(item => item.parent)?.parent;
    $('models-parent-note').hidden = !parent;
    $('models-parent-note').replaceChildren();
    if (parent) {
      const link = element('button', '打开原对话', 'quiet'); link.type = 'button';
      link.addEventListener('click', () => chooseConversation(parent.conversation_id));
      $('models-parent-note').append(document.createTextNode((parent.failed_run_id ? '从原对话的失败问题新建 · 只继承失败前已完成的文字' : '从原对话第 '+parent.through_turn+' 轮新建 · 只继承此前文字')+'，当前状态仍重新查询。 '),link);
    }
    $('models-model-change').hidden = !branchDraft?.changeModel;
    const selectedModel = branchDraft?.changeModel && pendingAsk ? branchDraft.confirmedTarget : connections.find(value => value.id === $('models-connection').value);
    if (branchDraft?.changeModel && !pendingAsk && branchDraft.confirmedTarget && (branchDraft.confirmedTarget.id !== selectedModel?.id || branchDraft.confirmedTarget.version !== selectedModel?.version)) {
      branchDraft.confirmedTarget = null; $('models-model-change-confirm').checked = false;
    }
    $('models-model-change-target').textContent = branchDraft?.changeModel ? (selectedModel ? '所选模型：'+selectedModel.label+' · '+selectedModel.model+'。' : '请先选择要使用的模型。')+(branchDraft.recover_run_id ? '只带入失败前已完成的问答文字和本次问题；原失败记录及用量保留。' : '只带入选定回答及之前的问答文字；原对话和之后的内容保持。') : '';
    const general = $('models-purpose').value === 'chat';
    const savedExplanation=turns.find(item=>item.role_dialogue)?.role_dialogue;
    if(conversation && savedExplanation){
      $('models-purpose').value=(savedExplanation.settings.roles || ['vega','nova']).join(',');
    }
    const explanation=Boolean(savedExplanation || (!conversation && !branchDraft && jointMode()));
    const explanationRoles=explanationSequences[$('models-purpose').value] || ['vega','nova'];
    const focused = {vega:'GPU 状态（Vega）· 仅查询硬件状态，不查询用量或预约。',lyra:'本人用量（Lyra）· 仅查询本人已记录用量。',nova:'预约与提醒（Nova）· 查询本人记录并准备操作建议，保存仍需你确认。'}[$('models-purpose').value];
    const endText = {owner_ended:'对话已结束，历史保留。可以新建对话，或从已完成的回答新建分支。',turn_limit:'已达到本对话的问题上限，历史保留。可以新建对话或分支。',expired:'已到本对话的提问截止时间，历史保留。可以新建对话或分支。',token_limit:'已达到本对话的累计 Token 阈值，不再接收新问题。历史与用量保留，可以新建对话或分支。',usage_unverified:'此前调用未返回完整 Token 用量，无法按所选阈值继续本对话。已知用量与历史保留，可以新建对话。',cost_limit:'已达到本对话的已记录费用阈值，不再接收新问题。历史与用量保留，可以新建对话或分支。',cost_unverified:'此前调用的费用未知，无法按所选费用阈值继续本对话。已知用量与历史保留，可以新建对话。'}[conversation?.ending?.reason];
    const cannotContinue = canSwitchLatest() ? '原模型连接已变更或不可用。点击「换模型」可从最新回答继续，原对话保留。' : '此对话无法继续，请开始新对话。';
    $('models-conversation-note').textContent = (sourceRestricted ? '此对话含节点统计，当前权限不足；请新建对话继续。' : endText) || (!canContinue ? cannotContinue : focused ? focused+(conversation ? ' 已固定用途和模型，当前事实会重新查询。' : ' 发送首问后固定用途和模型。') : !conversation ? (general ? '通用对话不使用资源工具；对话内容仅本人可见。' : '新对话可选择模型；对话内容仅本人可见。') : general ? '通用对话 · 不使用资源工具。已固定用途和模型，仅发送近期最多 16 轮已完成问答。' : '资源助手 · 已固定用途和模型。仅发送近期最多 16 轮已完成问答，实时状态会重新查询。');
    if (explanation && !sourceRestricted) $('models-conversation-note').textContent = explanationRoles.map(role=>roleLabels[role]+' '+roleDescriptions[role]).join('，再由 ')+'。'+
      (conversation?'本次只回答一个问题，已完成步骤保留。':'仅回答一个问题，分'+(explanationRoles.length===3?'三':'两')+'步说明，不更改预约。')+
      '合计最多 6 次模型调用、8 次工具读取，限时 3 分钟。';
    $('models-conversation-note').hidden=branching || !(sourceRestricted || endText || !canContinue || explanation || (!conversation && focused));
    const limits = conversation?.limits;
    $('models-dialogue-note').hidden = !limits;
    $('models-dialogue-note').textContent = limits ? '已受理 '+conversation.version+' / '+limits.max_turns+' 个问题'+(limits.max_tokens ? ' · 累计 Token 阈值 '+Number(limits.max_tokens).toLocaleString('zh-CN') : '')+(Number(limits.max_cost_usd || 0) ? ' · 已记录费用阈值 '+limits.max_cost_usd+' USD' : '')+(limits.accept_until ? ' · 提问截止 '+window.arisClockLabel(chatZone()).format(limits.accept_until) : '')+'。已受理的回答可继续完成。' : '';
    // Post-answer metadata can arrive after a user expands sources or selects text.
    if(preserveMessages)return;
    const rows=(prepend || turns).map(item => {
      const node = element('article', undefined, 'model-turn');
      const prompt=element('div',item.prompt,'model-prompt');
      node.append(element('h3','你'),prompt);
      const heading=element('div',undefined,'chat-answer-heading');
      heading.append(element('h3','Aris'));
      const promptTools=element('div',undefined,'chat-prompt-tools');
      if(item.prompt && allowCopy(item)){
        const copy=copyButton('复制问题',()=>item.prompt);
        copy.title='仅复制你的问题';
        promptTools.append(copy);
      }
      appendReuse(promptTools,item);
      if(promptTools.children.length)heading.append(promptTools);
      node.append(heading);
      const answer = element('div', undefined, 'model-answer-text');
      if (item.source_access === 'restricted') answer.textContent='当前权限已变更，无法查看这条节点统计回答。请新建对话继续。';
      else if (item.answer_html !== undefined) answer.innerHTML = item.answer_html;
      else answer.textContent = item.answer;
      if (!item.answer && item.source_access!=='restricted') answer.textContent = active(item) ? progress(item) : dailyErrors[item.error_code] || (item.state === 'cancelled' ? '已停止回答。' : '这次回答未完成。可继续提问。');
      if(active(item) && !item.answer && item.source_access!=='restricted')answer.classList.toggle('chat-progress',true);
      if (item.role_dialogue && !item.answer && !active(item)) answer.textContent = dailyErrors[item.error_code] || (item.state === 'cancelled' ? '本次说明已停止。' : explanationErrors[item.error_code] || '本次联合说明未完成。');
      if(item.source_access!=='restricted'){
        node.dataset.turn=item.id;
        prompt.dataset.messageKey=item.id+'-q';
        if(item.answer)answer.dataset.messageKey=item.id+'-a';
      }
      node.append(answer);
      if (item.role_dialogue && item.source_access!=='restricted') {
        const done = item.role_dialogue.responses.length;
        const roles=item.role_dialogue.settings.roles || ['vega','nova'];
        node.append(element('p','联合说明 · '+roles.map(role=>roleLabels[role]).join(' → ')+' · 已完成 '+done+' / '+roles.length+' 个角色'+(active(item) ? ' · 正在处理 '+(roleLabels[roles[done]] || '') : done === roles.length && item.state === 'completed' ? ' · 已完成' : ' · 已停止，已完成步骤保留'),'muted small'));
        if (!item.answer) for (const step of item.role_explanations || []) {
          node.append(element('h3',roleLabels[step.role]));
          const partial=element('div',undefined,'model-answer-text');partial.innerHTML=step.answer_html;node.append(partial);
        }
        if(item.role_usage?.length){
          const details=element('details',undefined,'model-sources'),wrap=element('div',undefined,'model-usage-table'),table=element('table'),head=element('tr');
          details.append(element('summary','角色调用用量'));
          for(const title of ['角色','调用','状态','已知输入 Token','已知输出 Token','已记录估算费用'])head.append(element('th',title));table.append(head);
          for(const value of item.role_usage.slice(0,3)){
            const row=element('tr'),totals=value.totals || {},started=Number(totals.attempts || 0)>0;
            const tokens=(known,missing)=>Number(known || 0).toLocaleString('zh-CN')+(missing?' · '+missing+' 次缺报':'');
            const status=!started?'未调用':value.in_progress?(active(item)?'执行中 · ':'结果未确认 · ')+value.in_progress+' 次':('已记录 · '+(totals.completed || 0)+' 成功'+(totals.failed?' / '+totals.failed+' 失败':'')+(totals.interrupted?' / '+totals.interrupted+' 中断':''));
            const cost=!started?'—':String(totals.known_cost_usd || '0')+' USD'+(totals.missing_cost_reports?' · 总费用未知':'');
            for(const text of [roleLabels[value.role] || value.role,String(totals.attempts || 0),status,started?tokens(totals.known_input_tokens,totals.missing_input_reports):'—',started?tokens(totals.known_output_tokens,totals.missing_output_reports):'—',cost])row.append(element('td',text));table.append(row);
          }
          wrap.append(table);details.append(wrap,element('p','各角色共享本次说明的原预算；缺报和未定价部分保持未知。','muted small'));node.append(details);
        }
      }
      appendSources(node, item);
      appendSuggestions(node, item);
      if (canContinue && conversation?.id === item.conversation_id && conversation?.version === item.turn_index && run?.id === item.id && !item.answer && ['failed','interrupted'].includes(item.state)) {
        const retry = element('button','重新提问','quiet'), epoch = session().epoch;
        retry.type = 'button'; retry.dataset.modelRetry = item.id;
        retry.addEventListener('click', () => retryQuestion(item, epoch)); node.append(retry);
      }
      if (!item.role_dialogue && conversation?.id === item.conversation_id && conversation?.version === item.turn_index && run?.id === item.id && !item.answer && ['failed','interrupted'].includes(item.state) && (item.parent?.depth || 0) < 8) {
        const recover = element('button','换模型重新提问','quiet'), epoch = session().epoch;
        recover.type = 'button'; recover.dataset.modelRecover = item.id;
        recover.addEventListener('click', () => recoverQuestion(item, epoch)); node.append(recover);
      }
      const actions=element('div',undefined,'chat-turn-actions');
      if(allowCopy(item)){
        codeTools(answer,item);
        actions.append(copyButton('复制回答',()=>item.answer));
      }
      const reading=liveReading(actions,item);
      appendSlotLinks(actions,item);
      if (branchable(item)) {
        const branchEpoch = session().epoch;
        const options=element('details',undefined,'chat-branch');
        options.append(element('summary','分支对话'));
        const fork = element('button','从这里新建对话','quiet'); fork.type = 'button'; fork.dataset.modelFork = item.id;
        fork.addEventListener('click', () => { if (current(branchEpoch) && conversation?.id === item.conversation_id) forkFrom(item); }); options.append(fork);
        const switchModel = element('button','换模型继续','quiet'); switchModel.type = 'button'; switchModel.dataset.modelSwitch = item.id;
        switchModel.addEventListener('click', () => { if (current(branchEpoch) && conversation?.id === item.conversation_id) forkFrom(item, true); }); options.append(switchModel);
        actions.append(options);
      }
      if(actions.children.length)node.append(actions);
      if(reading)node.append(reading);
      if (item.context_omitted) node.append(element('p', '本次带入最近 ' + item.context_turns + ' 轮；更早的 ' + item.context_omitted + ' 轮未发送给模型。', 'muted small'));
      return node;
    });
    if(prepend)$('models-messages').prepend(...rows);
    else $('models-messages').replaceChildren(...rows);
    if(searchThread){questionIndex();findMessages(false);}
  }
  const sourceTitles = {'vega.hardware.general':'Vega · 节点状态','lyra.usage.mine':'Lyra · 本人用量','lyra.reports.monthly.mine':'Lyra · 本人月度用量','lyra.reports.daily.mine':'Lyra · 本人已保存日报','lyra.reports.daily.node':'Lyra · 节点已保存日报','lyra.reports.weekly.mine':'Lyra · 本人已保存周报','lyra.reports.weekly.node':'Lyra · 节点已保存周报','lyra.reports.weekly.combined.node':'Lyra · 跨节点已保存周报','lyra.reports.weekly.combined.mine':'Lyra · 本人跨节点已保存周报','nova.reservations.mine':'Nova · 本人预约','nova.reservations.change_preview':'Nova · 预约操作预览','nova.reservations.choices':'Nova · 可预约设备','nova.reservations.availability':'Nova · 时段评估','nova.reservations.create_preview':'Nova · 新建预约预览','nova.reservations.extend_preview':'Nova · 延长预约预览','nova.reminders.mine':'Nova · 本人提醒','nova.reminders.create_preview':'Nova · 新建提醒预览','nova.reminders.cancel_preview':'Nova · 取消提醒预览'};
  const sourceTime = value => new Date(value).toLocaleString('zh-CN', {timeZone:session().session?.actor.timezone || 'UTC'});
  sourceTitles['nova.reminders.replace_preview']='Nova · 修改提醒预览';
  sourceTitles['nova.quota.mine']='Nova · 本人额度';
  // On-demand reads are separate from the saved answer and its model context.
  let closeReading;
  function liveReading(actions,item){
    if(item.state!=='completed' || item.purpose==='chat' ||
       item.source_access==='restricted' || sourceRestricted || !item.conversation_id)return;
    const epoch=session().epoch, targets=new Map();
    const eligible=(node,quota)=>node && (quota?readQuota && session().session?.own_quota_nodes?.includes(node):
      readHardware && session().session?.nodes?.includes(node));
    for(const source of item.evidence || []){
      if(source.task && source.task.state!=='available')continue;
      const node=source.facts?.node_id;
      const quota=['nova.quota.mine','lyra.usage.mine'].includes(source.tool);
      if((quota || source.tool==='vega.hardware.general') && eligible(node,quota)){
        targets.set((quota?'quota:':'gpu:')+node,{node,quota});
      }
    }
    if(!targets.size)return;
    const panel=element('section',undefined,'chat-reading');
    panel.hidden=true;
    panel.setAttribute('aria-live','polite');
    for(const {node,quota} of targets.values()){
      const button=element('button',quota?'核对 '+node+' 本周额度':'查看 '+node+' 现况','quiet chat-copy');
      button.type='button';button.title=quota?'重新读取本人额度，不向模型发送消息':'重新读取 GPU 状态，不向模型发送消息';
      const allowed=()=>current(epoch) && visible && pane==='chat' && button.isConnected &&
        !sourceRestricted && conversation?.id===item.conversation_id && eligible(node,quota);
      button.addEventListener('click',async()=>{
        if(!allowed() || held() || button.disabled)return;
        closeReading?.();
        const reset=()=>{
          panel.hidden=true;panel.replaceChildren();button.disabled=false;closeReading=null;
        };
        const valid=()=>closeReading===reset && allowed();
        closeReading=reset;
        button.disabled=true;
        const cancel=element('button','收起','quiet chat-copy');
        cancel.type='button';
        cancel.addEventListener('click',()=>{if(closeReading===reset){reset();button.focus({preventScroll:true});}});
        const status=element('strong','正在读取 '+node+'…');
        const header=element('header');
        header.append(status,cancel);panel.replaceChildren(header);panel.hidden=false;
        panel.scrollIntoView?.({block:'nearest'});
        try{
          if(quota){
            const result=await readQuota(node);
            if(!valid())return;
            if(!result)throw Error();
            status.textContent='本人本周额度'+(result.assessedAt?' · 核对于 '+sourceTime(result.assessedAt):'');
            panel.append(result.strip);
            if(session().session.usage_access?.nodes?.some(entry=>entry.node_id===node && entry.mine)){
              const link=element('a','查看本周用量明细');
              link.href='/internal/usage/ui#records?node='+encodeURIComponent(node)+'&period=week';
              panel.append(link);
            }
            return;
          }
          const {hardware}=await readHardware(node);
          if(!valid())return;
          if(hardware.node_id!==node)throw Error();
          const fresh=hardware.status==='ONLINE' && hardware.telemetry_status==='CURRENT' &&
            hardware.observed_at && hardware.gpus?.length;
          status.textContent=node+' · '+(fresh?'采样于 '+sourceTime(hardware.observed_at):
            hardware.status==='OFFLINE'?'节点离线':'暂无最新采样');
          if(!fresh)return;
          const labels=element('div',undefined,'chat-reading-row muted');
          for(const label of ['设备状态','利用率','显存'])labels.append(element('span',label));
          panel.append(labels);
          for(const gpu of hardware.gpus){
            const state=({idle:'空闲',busy:'使用中'})[gpu.state] || '未知';
            const line=element('div',undefined,'chat-reading-row');
            const utilization=gpu.utilization_percent==null?'—':gpu.utilization_percent+'%';
            const memory=gpu.memory_used_mib==null || !gpu.memory_total_mib?'—':
              (gpu.memory_used_mib/1024).toFixed(1)+' / '+(gpu.memory_total_mib/1024).toFixed(1)+' GB';
            line.append(element('span','GPU '+gpu.index+' · '+state),element('span',utilization),element('span',memory));
            panel.append(line);
          }
          const watch=idleAlert?.(hardware,valid);
          if(watch)panel.append(watch);
        }catch{
          if(valid())status.textContent=node+' · 暂时无法读取，请重试。';
        }finally{
          if(closeReading===reset){
            if(!allowed())reset();
            else {button.disabled=false;panel.scrollIntoView?.({block:'nearest'});}
          }
        }
      });
      actions.append(button);
    }
    return panel;
  }
  function appendSlotLinks(actions,item) {
    if(!findSlots || item.state!=='completed' || item.purpose==='chat' || item.source_access==='restricted')return;
    const epoch=session().epoch, nodes=new Map();
    const allowed=node=>{
      const user=session().session;
      return user?.reservation_history_available && user.nodes?.includes(node) &&
        user.reservation_booking?.create_nodes?.includes(node);
    };
    for(const source of item.evidence || []){
      if(source.task && source.task.state!=='available')continue;
      if(source.tool==='vega.hardware.general'){
        const node=source.facts?.node_id;
        if(node && allowed(node) && !nodes.has(node))nodes.set(node,null);
        continue;
      }
      const facts=source.facts;
      const assessment=source.tool==='nova.reservations.availability'?facts:
        source.tool==='nova.reservations.create_preview' && facts?.proposal?.operation==='create'?facts.proposal.assessment:null;
      const node=assessment?.resource?.node_id, query=assessment?.query;
      if(!node || !allowed(node) || !query?.gpu_uuid || query.gpu_uuid!==assessment.resource.gpu_uuid)continue;
      if(assessment.code!=='CONFLICT' && !(assessment.code==='AVAILABLE' && source.tool==='nova.reservations.availability'))continue;
      const from=Date.parse(query.start_at),minutes=(Date.parse(query.end_at)-from)/60000;
      if(!Number.isInteger(minutes) || minutes<=0 || minutes*60>session().session.reservation_booking.max_duration_seconds)continue;
      nodes.set(node,{from,minutes});
    }
    for(const [node,hint] of nodes){
      const label=hint?'找 '+node+' · '+hint.minutes+' 分钟空档':'找 '+node+' 空档';
      const button=element('button',label,'quiet chat-copy');
      button.type='button';
      button.addEventListener('click',()=>{
        if(!current(epoch) || !visible || held() || !button.isConnected || sourceRestricted ||
           !allowed(node) || conversation?.id!==item.conversation_id)return;
        findSlots(node,hint);
      });
      actions.append(button);
    }
  }
  function appendSources(node, item) {
    if (!item.evidence?.length || item.purpose === 'chat' || item.source_access === 'restricted') return;
    const sources = element('details', undefined, 'model-sources');
    sources.append(element('summary', '读取来源 · ' + (item.evidence?.length || 0)));
    const plans=new Map();
    for(const source of item.evidence || [])if(source.task){const rows=plans.get(source.task.plan_id)||[];rows.push(source);plans.set(source.task.plan_id,rows);}
    const taskStates={available:'已完成',access_denied:'无权读取',unavailable:'暂不可用',not_enabled:'未开放',deadline:'已超时',budget:'达到预算',dependency:'条件未满足，已跳过',input_unavailable:'所需参数不可用，已跳过',cancelled:'已取消'};
    for(const rows of plans.values()){
      const section=element('section'),list=element('ol');section.append(element('h4','组合查询 · '+rows.length+' 步'));
      const workflow=rows[0].task.workflow;
      if(workflow)section.append(element('p','查询扩展：'+workflow.name+' · 版本 '+workflow.version,'muted small'));
      for(const source of rows){
        const parents=source.task.depends_on.map(id=>rows.findIndex(row=>row.task.task_id===id)+1).filter(value=>value>0);
        const item=element('li',(sourceTitles[source.tool]||'已授权查询')+' · '+(taskStates[source.task.state]||'状态未知')+(parents.length?' · 依赖第 '+parents.join('、')+' 步':''));
        if(source.task.run_when==='any_unavailable')item.append(element('p','备用查询：仅在依赖的查询暂不可用时执行。','muted small'));
        for(const [name,reference] of Object.entries(source.task.references || {})){
          const index=rows.findIndex(row=>row.task.task_id===reference.task_id)+1;
          if(index>0 && Array.isArray(reference.path))item.append(element('p',name+' 参数来自第 '+index+' 步：'+reference.path.map(part=>typeof part==='number'?'['+part+']':part).join(' → '),'muted small'));
        }
        list.append(item);
      }
      section.append(list);sources.append(section);
    }
    if (!item.evidence?.length) sources.append(element('p', '这次回答未保存工具来源；可能未调用查询工具。', 'muted small'));
    for (const source of item.evidence || []) {
      const entry = element('section', undefined, 'model-source');
      entry.append(element('h4', sourceTitles[source.tool] || '已授权查询'), element('p', '读取于 ' + sourceTime(source.read_at) + '；以下为当时结果。', 'muted small'));
      if (!source.facts) entry.append(element('p', '该项未能读取，不能据此判断当前状态。', 'muted small'));
      else renderCapturedFact(entry, source);
      sources.append(entry);
    }
    node.append(sources);
  }
  function appendReportOwners(node,report,hours) {
    const users=element('table'),head=element('tr');
    for(const title of ['用户','已记录用量','核实短空档','会话占用'])head.append(element('th',title));users.append(head);
    for(const user of (report.users || []).slice(0,128)){const row=element('tr');for(const value of [user.display_name || 'Unknown',hours(user.recorded_microseconds),hours(user.retained_gap_microseconds),hours(user.session_microseconds)])row.append(element('td',value));users.append(row);}
    node.append(users,element('p','用户显示名为读取时的标签。','muted small'));
  }
  function renderCapturedFact(node, source) {
    const facts = source.facts;
    if(source.tool==='nova.quota.mine') {
      const hours=value=>{
        if(!value || !(Number(value.denominator)>0))return '未知';
        const result=Number(value.numerator)/Number(value.denominator)/3600;
        return Number.isFinite(result)?result.toFixed(3)+' GPU 小时':'未知';
      };
      node.append(element('p',facts.node_id+' · '+(facts.state==='not_selected'?'未选择策略':facts.mode==='enforced'?'正式策略':'试运行策略')+(facts.source_version?' · 版本 '+facts.source_version:'')));
      if(facts.period)node.append(element('p',sourceTime(facts.period.start_at)+' – '+sourceTime(facts.period.end_at),'muted small'));
      if(facts.state==='not_selected')node.append(element('p','此节点当时尚未选择策略，额度未核对。'));
      else {
        node.append(element('p',facts.limit?.kind==='unlimited'?'当前策略不限额':facts.limit?.kind==='limited'?'当前周期额度：'+(facts.limit.gpu_seconds/3600).toFixed(3)+' GPU 小时':'当前周期额度尚未核对。'));
        node.append(element('p','已记录用量：'+hours(facts.recorded_weighted_gpu_seconds)));
        if(facts.recorded_balance){
          node.append(element('p','剩余额度上界：'+hours(facts.recorded_balance.remaining_upper_bound_gpu_seconds)));
          if(facts.recorded_balance.verified_short_gaps_included)node.append(element('p','核实短空档已计入此边界。','muted small'));
        }
      }
      node.append(element('p','这是当时的本人额度核对，剩余上界不代表完整余额或可预约授权。','muted small'));
    } else if(source.tool==='nova.reminders.mine') {
      node.append(element('h4','Nova · 本人的提醒'));
      for(const row of (facts.reminders || []).slice(0,20)){
        const time=row.repeat?new Date(row.due_at).toLocaleString('zh-CN',{timeZone:row.repeat.rule.timezone}):sourceTime(row.due_at);
        node.append(element('p',time+' · '+({scheduled:'待提醒',cancelled:'已取消',expired:'已过期',dispatching:({delivered:'已发送',failed:'发送失败',uncertain:'投递结果待确认'}[row.delivery] || '正在投递')}[row.state] || '状态待确认')+' · '+row.text,'reminder-body'));
        if(row.repeat)node.append(element('p',window.ARISReminderRuleText(row.repeat),'muted small'));
      }
      if(!facts.reminders?.length)node.append(element('p','当时没有匹配的本人提醒。','muted small'));
    } else if(source.tool==='nova.reminders.replace_preview') {
      for(const [label,reminder] of [['原提醒',facts.reminder],['更新为',facts.parameters.replacement]]){
        const zone=reminder.repeat?.rule?.timezone || reminder.repeat?.timezone;
        const time=zone?new Date(reminder.due_at).toLocaleString('zh-CN',{timeZone:zone}):sourceTime(reminder.due_at);
        node.append(element('p',label+'：'+time+' · '+reminder.text,'reminder-body'));
        node.append(element('p',reminder.repeat?window.ARISReminderRuleText(reminder.repeat):'仅此一次，不重复。','muted small'));
      }
      node.append(element('p','只读取了修改预览，没有保存变更。','muted small'));
    } else if(['nova.reminders.create_preview','nova.reminders.cancel_preview'].includes(source.tool)) {
      const reminder=facts.reminder || facts.parameters,zone=reminder.repeat?.rule?.timezone || reminder.repeat?.timezone;
      const time=zone?new Date(reminder.due_at).toLocaleString('zh-CN',{timeZone:zone}):sourceTime(reminder.due_at);
      node.append(element('p',time+' · '+reminder.text,'reminder-body'),element('p','只读取了提醒预览，没有保存或取消提醒。','muted small'));
      if(reminder.repeat)node.append(element('p',window.ARISReminderRuleText(reminder.repeat),'muted small'));
    } else if (source.tool === 'vega.hardware.general') {
      node.append(element('p', facts.node_id + ' · ' + ({ONLINE:'当时在线',STALE:'当时状态陈旧',OFFLINE:'当时离线'}[facts.status] || '当时状态未知') + (facts.observed_at ? ' · 采样 ' + sourceTime(facts.observed_at) : ' · 无采样')));
      const wrap = element('div', undefined, 'model-answer-text'), table = element('table'), head = element('tr');
      for (const name of ['GPU','利用率','显存','温度']) head.append(element('th',name));
      table.append(head);
      for (const gpu of (facts.gpus || []).slice(0,16)) {
        const tr = element('tr'), available = facts.status === 'ONLINE' && facts.telemetry_status === 'CURRENT';
        const memory = available && gpu.memory_used_mib !== null && gpu.memory_total_mib !== null ? (gpu.memory_used_mib/1024).toFixed(1) + ' / ' + (gpu.memory_total_mib/1024).toFixed(1) + ' GB' : '未知';
        for (const text of ['GPU ' + gpu.index + ' · ' + gpu.name,available && gpu.utilization_percent !== null ? gpu.utilization_percent + '%' : '未知',memory,available && gpu.temperature_c !== null ? gpu.temperature_c + ' °C' : '未知']) tr.append(element('td',text));
        table.append(tr);
      }
      wrap.append(table); node.append(wrap);
    } else if (source.tool === 'lyra.usage.mine') {
      node.append(element('p', facts.node_id + ' · ' + (facts.period === 'today' ? '今天' : '本周') + ' · 已记录 ' + (facts.recorded_microseconds/3600000000).toFixed(3) + ' GPU 小时'));
      node.append(element('p','这是已记录部分，不代表完整用量或当前预约资格。','muted small'));
      if(['today','week'].includes(facts.period) && session().session?.usage_access?.nodes?.some(row=>row.node_id===facts.node_id && row.mine)){
        const link=element('a',facts.period==='week'?'查看本周最新明细':'查看今天最新明细');
        link.href='/internal/usage/ui#records?node='+encodeURIComponent(facts.node_id)+'&period='+facts.period;
        node.append(link);
      }
    } else if (source.tool === 'lyra.reports.monthly.mine') {
      const hours=value=>value==null?'未知':(value/3600000000).toFixed(3)+' GPU 小时';
      node.append(element('p',facts.node_id+' · '+facts.month.slice(0,7)+' · 本人每日汇总 · '+facts.timezone));
      node.append(element('p','已保存用量 '+hours(facts.recorded_microseconds)+' · '+facts.saved_days+' / '+facts.days.length+' 天有汇总'));
      if(facts.session_microseconds!==null)node.append(element('p','核实短空档 '+hours(facts.retained_gap_microseconds)+' · 会话占用 '+hours(facts.session_microseconds)));
      node.append(element('p','没有保存结果及尚未结束的日期不计为零；这是读取时的保存结果，不代表当前完整用量或预约资格。','muted small'));
      const link=element('a','按月查看每日用量');link.href='/internal/usage/ui#monthly?node='+encodeURIComponent(facts.node_id)+'&month='+encodeURIComponent(facts.month.slice(0,7));node.append(link);
    } else if (['lyra.reports.daily.mine','lyra.reports.daily.node'].includes(source.tool)) {
      const nodeReport=source.tool==='lyra.reports.daily.node',report=facts.report,hours=value=>value==null?'未知':(value/3600000000).toFixed(3)+' GPU 小时';
      node.append(element('p',facts.node_id+' · '+facts.day+' · '+(nodeReport?'节点':'本人')+'已保存日报'+(facts.timezone?' · '+facts.timezone:'')));
      if(facts.state!=='saved' || !report){node.append(element('p','该日没有已保存的'+(nodeReport?'节点':'本人')+'日汇总；这不表示用量为零。','muted small'));return;}
      node.append(element('p','已记录 '+hours(report.recorded_microseconds)+' · 核实短空档 '+hours(report.retained_gap_microseconds)+' · 会话占用 '+hours(report.session_microseconds)));
      node.append(element('p',({complete:'完整覆盖',partial:'部分覆盖',unknown:'覆盖未知'}[report.coverage] || '覆盖未知')+' · 完整用量 '+hours(report.total_usage_microseconds),'muted small'));
      const dayTime=value=>new Intl.DateTimeFormat('zh-CN',{timeZone:facts.timezone,dateStyle:'short',timeStyle:'medium',hour12:false}).format(new Date(value));
      node.append(element('p','日界 '+dayTime(report.start_at)+' – '+dayTime(report.end_at)+' · '+facts.timezone,'muted small'));
      node.append(element('p',(facts.source==='saved_weekly_report'?(facts.version?.source==='published'?'已发布周报修订中的日汇总':'原保存周报中的日汇总'):'周报生成前的已保存日汇总')+'；这是保存的统计，不代表当前预约资格。','muted small'));
      if(nodeReport)appendReportOwners(node,report,hours);
      const savedLink=window.arisReportLink(session().session?.usage_access,facts,nodeReport?'node':'mine') ||
        (!nodeReport && window.arisRecentDayLink(session().session?.usage_access,facts,session().session?.actor.timezone));
      if(savedLink)node.append(savedLink);
      else if(!nodeReport){const link=element('a','查看当日 GPU 用量');link.href='/internal/usage/ui#monthly?node='+encodeURIComponent(facts.node_id)+'&month='+encodeURIComponent(facts.day.slice(0,7))+'&day='+encodeURIComponent(facts.day);node.append(link);}
    } else if (source.tool === 'lyra.reports.weekly.combined.mine') {
      const hours=value=>value==null?'未知':(value/3600000000).toFixed(3)+' GPU 小时';
      node.append(element('p',(facts.node_ids || []).join(' + ')+' · '+facts.week+' 当周 · 本人跨节点已保存周报'));
      if(facts.state==='not_saved'){node.append(element('p','所选节点该周没有适用的本人保存周报；这不表示用量为零。','muted small'));return;}
      node.append(element('p',(facts.state==='partially_saved'?'本人已保存部分合计 ':'本人已记录合计 ')+hours(facts.recorded_microseconds)+' · 完整用量 '+hours(facts.total_usage_microseconds)));
      node.append(element('p',(facts.gap_scope==='saved_subset'?'核实短空档（部分节点） ':'核实短空档 ')+hours(facts.retained_gap_microseconds)+' · 会话占用 '+hours(facts.session_microseconds)));
      const table=element('table'),head=element('tr');for(const title of ['节点','覆盖','本人已记录用量','会话占用'])head.append(element('th',title));table.append(head);
      for(const item of (facts.nodes || []).slice(0,8)){const report=item.report,row=element('tr');for(const value of [item.node_id,report?({complete:'完整覆盖',partial:'部分覆盖',unknown:'覆盖未知'}[report.coverage] || '未知'):'未保存',hours(report?.recorded_microseconds),hours(report?.session_microseconds)])row.append(element('td',value));table.append(row);}node.append(table);
      const details=element('details'),title=element('summary','各节点保存版本');details.append(title);
      for(const item of (facts.nodes || []).slice(0,8))if(item.report)details.append(element('p',item.node_id+' · '+(item.report.version?.source==='published'?'已发布修订':'原始保存版本')+' · 保存于 '+sourceTime(item.report.saved_at),'muted small'));
      node.append(details,element('p',(facts.timezone || '')+' · 仅本人已保存部分，缺报不计作零，不代表完整实际用量或当前预约资格。','muted small'));
    } else if (source.tool === 'lyra.reports.weekly.combined.node') {
      const report=facts.report,hours=value=>value==null?'未知':(value/3600000000).toFixed(3)+' GPU 小时';
      node.append(element('p',(facts.node_ids || []).join(' + ')+' · '+facts.week+' 当周 · 跨节点已保存周报'));
      if(facts.state==='not_saved' || !report){node.append(element('p','所选节点该周还没有已保存的周报；这不表示用量为零。','muted small'));return;}
      node.append(element('p',(facts.state==='partially_saved'?'已保存部分合计 ':'已记录合计 ')+hours(report.verified_usage_microseconds)+' · 完整用量 '+hours(report.total_usage_microseconds)));
      node.append(element('p',(facts.gap_scope==='saved_subset'?'核实短空档（部分节点） ':'核实短空档 ')+hours(report.verified_retained_gap_microseconds)+' · 会话占用 '+hours(facts.session_microseconds)));
      node.append(element('p',({complete:'完整覆盖',partial:'部分覆盖',unknown:'覆盖未知'}[report.coverage] || '覆盖未知')+' · '+report.timezone+'；缺报节点不计作零，部分覆盖不代表完整实际用量。','muted small'));
      const table=element('table'),head=element('tr');for(const title of ['节点','覆盖','已记录用量','核实短空档'])head.append(element('th',title));table.append(head);
      for(const item of (report.nodes || []).slice(0,8)){const row=element('tr');for(const value of [item.node_id,({complete:'完整覆盖',partial:'部分覆盖',unknown:'覆盖未知',missing:'未保存'}[item.coverage] || '未知'),hours(item.verified_usage_microseconds),hours(item.verified_retained_gap_microseconds)])row.append(element('td',value));table.append(row);}node.append(table);
      node.append(element('p','来源保留读取时各节点的保存版本，不代表当前用量或预约资格。','muted small'));
    } else if (['lyra.reports.weekly.mine','lyra.reports.weekly.node'].includes(source.tool)) {
      const report=facts.report, nodeReport=source.tool==='lyra.reports.weekly.node', hours=value=>value==null?'未知':(value/3600000000).toFixed(3)+' GPU 小时';
      node.append(element('p',facts.node_id+' · '+facts.week+' 当周 · '+(nodeReport?'节点':'本人')+'已保存周报'));
      if(facts.state!=='saved' || !report){node.append(element('p','该周没有已保存的'+(nodeReport?'节点':'本人')+'周报；这不表示用量为零。','muted small'));return;}
      node.append(element('p','已记录 '+hours(report.recorded_microseconds)+' · 核实短空档 '+hours(report.retained_gap_microseconds)+' · 会话占用 '+hours(report.session_microseconds)));
      node.append(element('p',({complete:'完整覆盖',partial:'部分覆盖',unknown:'覆盖未知'}[report.coverage] || '覆盖未知')+' · 完整用量 '+hours(report.total_usage_microseconds)+' · '+report.timezone,'muted small'));
      const table=element('table'),head=element('tr');for(const title of ['日期','已记录用量','会话占用'])head.append(element('th',title));table.append(head);
      for(const day of (report.days || []).slice(0,7)){const row=element('tr');for(const value of [day.day,day.available?hours(day.recorded_microseconds):'未保存',day.available?hours(day.session_microseconds):'未知'])row.append(element('td',value));table.append(row);}
      node.append(table,element('p','保存于 '+sourceTime(report.saved_at)+' · '+(report.version?.source==='published'?'已发布修订':'原始保存版本')+'；这是保存的统计，不代表当前预约资格。','muted small'));
      if(nodeReport)appendReportOwners(node,report,hours);
      const savedLink=window.arisReportLink(session().session?.usage_access,facts,nodeReport?'node':'mine');
      if(savedLink)node.append(savedLink);
    } else if (source.tool === 'nova.reservations.mine') {
      const labels = new Map((facts.labels || []).map(label => [label.gpu_uuid,label])), list = element('ul');
      for (const row of facts.page.reservations.slice(0,10)) {
        const label = labels.get(row.gpu_uuid);
        list.append(element('li',(label ? label.node_id + ' · GPU ' + label.index : '本人的预约') + ' · ' + sourceTime(row.start_at) + ' – ' + sourceTime(row.end_at)));
      }
      node.append(list, element('p',facts.page.reservations.length ? '以上为当时读取的预约；后续变更请查看我的预约。' : '当时没有匹配的预约。','muted small'));
    } else if (source.tool==='nova.reservations.availability') {
      const when=facts.query;
      if(when)node.append(element('p',(facts.resource?.node_id || '预约设备')+' · '+sourceTime(when.start_at)+' – '+sourceTime(when.end_at)));
      const result={AVAILABLE:'当时可预约',CONFLICT:'当时有预约或维护冲突',STALE_DATA:'当时设备信息已过期',POLICY_REJECTED:'当时不符合预约规则'}[facts.code];
      node.append(element('p',(result || '当时无法确认')+'。当前状态以重新核对为准。','muted small'));
    } else if (['nova.reservations.create_preview','nova.reservations.extend_preview'].includes(source.tool)) {
      const proposal=facts.proposal, query=proposal.assessment.query, label=facts.resource_label;
      node.append(element('p',(label ? label.node_id+' · GPU '+label.index : '预约设备')+' · '+sourceTime(proposal.reservation?.start_at || query.start_at)+' – '+sourceTime(query.end_at)));
      if (proposal.operation === 'create' && proposal.parameters.purpose) node.append(element('p','用途：'+proposal.parameters.purpose));
      node.append(element('p',proposal.assessment.code === 'AVAILABLE' ? '时段预检通过；确认保存时仍会核对额度、并发和维护。' : '时段预检未通过：'+proposal.assessment.reason,'muted small'));
      node.append(element('p','只读取了预览，没有创建或延长预约。','muted small'));
    } else if (source.tool === 'nova.reservations.change_preview') {
      const proposal = facts.proposal, label = facts.resource_label;
      node.append(element('p',(label ? label.node_id + ' · GPU ' + label.index : '本人的预约') + ' · ' + sourceTime(proposal.reservation.start_at) + ' – ' + sourceTime(proposal.reservation.end_at)));
      if(proposal.operation==='shorten')node.append(element('p','新结束时间 '+sourceTime(proposal.parameters.new_end_at)));
      node.append(element('p','只读取了操作预览，没有执行预约变更。','muted small'));
    } else node.append(element('p','已读取当时的预约查询结果。实际预约仍需在确认界面核对。','muted small'));
  }
  function appendSuggestions(node, item) {
    if(item.source_access==='restricted')return;
    for(const suggestion of item.reminder_suggestions || []) {
      if(Date.now()>=new Date(suggestion.expires_at).getTime()){node.append(element('p','该提醒建议已过期，可以重新询问。','muted small'));continue;}
      const repeat=item.evidence?.find(source=>source.id===suggestion.evidence_id)?.facts?.reminder?.repeat;
      const button=element('button',suggestion.operation==='replace'?'核对修改提醒':suggestion.operation==='create'?'核对新建提醒':repeat?'核对停止重复':'核对取消提醒','quiet');button.type='button';button.dataset.modelProposal=suggestion.evidence_id;
      button.addEventListener('click',()=>openReminderSuggestion(item.id,suggestion.evidence_id));node.append(button);
    }
    for (const suggestion of item.reservation_suggestions || []) {
      if (Date.now() >= new Date(suggestion.expires_at).getTime()) { node.append(element('p','该预约建议已过期，可以重新询问。','muted small')); continue; }
      const button = element('button', ({cancel:'核对取消预约',release:'核对释放预约',shorten:'核对缩短预约',create:'核对新建预约',extend:'核对延长预约'}[suggestion.operation] || '核对预约'), 'quiet');
      button.type = 'button'; button.dataset.modelProposal = suggestion.evidence_id;
      button.addEventListener('click', () => openSuggestion(item.id, suggestion.evidence_id)); node.append(button);
    }
  }
  async function openSuggestion(runId, evidenceId) {
    if (busy || active(run)) return;
    if (held()) { message('请先完成或取消当前的确认。', true); return; }
    const epoch = session().epoch; busy = true; controls(); message('正在核对预约…',false,true);
    try {
      const value = await call({action:'reservation_suggestion',run_id:runId,evidence_id:evidenceId});
      if (!current(epoch)) return;
      if (held()) throw new Error('请先完成或取消当前的确认。');
      reviewReservation(value.proposal); message('请在确认窗口核对；确认前不会更改预约。');
    } catch(error) { if(current(epoch)) message(error.status === 409 ? '这条建议已过期或预约已改变，请重新询问。' : error.message,true); }
    finally { if(current(epoch)) { busy = false; controls(); } }
  }
  async function openReminderSuggestion(runId,evidenceId) {
    if(busy || active(run))return;
    if(held()){message('请先完成或取消当前的确认。',true);return;}
    const epoch=session().epoch;busy=true;controls();message('正在核对提醒…',false,true);
    try {
      const value=await call({action:'reminder_suggestion',run_id:runId,evidence_id:evidenceId});
      if(!current(epoch))return;
      if(held() || typeof reviewReminder!=='function')throw Error('请先完成当前确认，再核对这条提醒。');
      reviewReminder(value.proposal);message('请核对提醒内容和时间；确认前不会保存变更。');
    }catch(error){if(current(epoch))message(error.status===409?'这条建议已过期或提醒已改变，请重新询问。':error.message,true);}
    finally{if(current(epoch)){busy=false;controls();}}
  }
  function acceptTurn(value) {
    run = value; branchDraft = null;
    sourceRestricted=value.source_access==='restricted';
    if(sourceRestricted){turns=[];canContinue=false;drafts.delete(value.conversation_id);question.value='';}
    if (!value.conversation_id) return;
    conversation = conversation?.id === value.conversation_id ? {...conversation, version:Math.max(conversation.version,value.turn_index)} : {id:value.conversation_id,connection_id:value.connection_id,title:[...value.prompt].slice(0,96).join(''),version:value.turn_index,updated_at:value.created_at};
    turns = [...turns.filter(item => item.id !== value.id), value].sort((a,b) => a.turn_index-b.turn_index);
    keepConversation(conversation);
    rememberThread(conversation.id);
    $('models-connection').value = value.connection_id;
    $('models-purpose').value = value.purpose;
    renderConversationList(); renderThread();
  }
  const restrictedPage=value=>value.source_access==='restricted' || value.runs.some(item=>item.source_access==='restricted');
  // A cursor page carries the current conversation version but omits newer turns.
  // Never use that version for a follow-up until the new messages are visible.
  function reconcileLatest(latest,earlier){
    if(restrictedPage(latest) || sourceRestricted || !conversation || !turns.length ||
       latest.conversation.id!==conversation.id || latest.conversation.connection_id!==conversation.connection_id ||
       latest.conversation.version<conversation.version || !latest.before_turn ||
       latest.runs[0]?.turn_index!==latest.before_turn ||
       latest.runs.at(-1)?.turn_index!==latest.conversation.version ||
       turns.at(-1).turn_index!==conversation.version)return latest;
    if(earlier && (restrictedPage(earlier) || earlier.conversation.id!==conversation.id ||
       earlier.conversation.connection_id!==conversation.connection_id ||
       earlier.runs.at(-1)?.turn_index!==turns[0].turn_index-1))return latest;
    // A refresh returns only the newest page. Keep the contiguous history
    // already on screen, replacing every overlapping turn with fresh data.
    const history=earlier ? [...earlier.runs,...turns] : turns;
    const start=history[0].turn_index, offset=latest.before_turn-start;
    if(offset<=0 || offset>history.length)return latest;
    const matches=(item,index)=>item.conversation_id===conversation.id &&
      item.connection_id===conversation.connection_id && item.turn_index===start+index;
    if(!history.every(matches) || !latest.runs.every((item,i)=>matches(item,offset+i) &&
       (offset+i>=history.length || history[offset+i].id===item.id)))return latest;
    const prefix=history.slice(0,offset);
    if(prefix.some(active))return latest;
    return {...latest,runs:[...prefix,...latest.runs],before_turn:earlier?earlier.before_turn:olderTurn};
  }
  async function loadConversation(id, older = false, valid=()=>true, controller, restored=null) {
    const epoch = session().epoch;
    let value = restored || await call({action:'conversation',conversation_id:id,...(older ? {before_turn:olderTurn} : {})},controller);
    if (!current(epoch) || !valid()) return;
    const changed=id===conversation?.id && value.conversation.version!==conversation.version && !restrictedPage(value);
    if(changed && older){
      const latest=await call({action:'conversation',conversation_id:id},controller);
      if (!current(epoch) || !valid()) return;
      value=reconcileLatest(latest,value);
      older=false;
    }else if(!older && id===conversation?.id){
      value=reconcileLatest(value);
    }
    const viewport=$('chat-scroll'),distance=viewport.scrollHeight-viewport.scrollTop;
    // Reuse the mounted answers only within the same unrestricted conversation.
    // A changed version or permission must rebuild controls and source disclosures.
    const restricted=restrictedPage(value);
    const prepend=older && !restricted && !sourceRestricted && canContinue===value.can_continue &&
      id===conversation?.id && id===value.conversation.id && conversation.version===value.conversation.version &&
      conversation.connection_id===value.conversation.connection_id && $('models-messages').children.length===turns.length
      ?value.runs:null;
    const keepDraft=older || conversation?.id===id;
    if(!older)rememberPlace();
    if(!keepDraft)rememberDraft();
    conversation = value.conversation; branchDraft = null; sourceRestricted=restricted; canContinue = value.can_continue;
    $('models-purpose').value = value.purpose;
    turns = older && !sourceRestricted ? [...value.runs, ...turns] : value.runs;
    olderTurn = value.before_turn; run = turns.at(-1) || null; pendingAsk = null;
    if(sourceRestricted){drafts.delete(id);question.value='';}
    else if(!keepDraft)question.value=drafts.get(id)?.text || '';
    drafts.delete(id);
    rememberThread(conversation.id);
    $('models-connection').value = conversation.connection_id;
    if(run && !sourceRestricted)keepConversation(conversation);
    $('models-answer').hidden = true; renderConversationList(); renderThread({prepend});
    if (run) renderRun({loaded:true});
    controls(); schedule();
    if(older)viewport.scrollTop=viewport.scrollHeight-distance;
    else restorePlace(id);
    void conversationUsage.refreshVisible();
    return changed && !sourceRestricted;
  }
  async function openHistoryResult(id){
    const origin=document.activeElement,term=searchedPrompts && searchQuery,token=searchVersion;
    const item=term && conversations.find(row=>row.id===id);
    if(selecting || id!==conversation?.id)await chooseConversation(id);
    if(token!==searchVersion || !visible || pane!=='chat' || conversation?.id!==id || sourceRestricted || selecting || busy)return;
    if($('chat-search').dataset.open==='true' && window.matchMedia?.('(max-width: 900px)').matches){
      searchPanel(false);
      $('chat-search-toggle').focus({preventScroll:true});
    }
    const desktop=!window.matchMedia?.('(pointer: coarse), (max-width: 900px)').matches;
    const focusHere=desktop && (document.activeElement===origin || document.activeElement===document.body);
    if(!item || item.title.toLowerCase().includes(term.toLowerCase())){
      if(focusHere && canContinue && !active(run) && !question.disabled)question.focus({preventScroll:true});
      return;
    }
    ++findVersion;
    searchThread=id;findBar.hidden=false;findToggle.setAttribute('aria-expanded','true');
    findInput.value=term;questionIndex();findMessages(true);
    const prompt=hits.findLastIndex(field=>field.dataset.messageKey.endsWith('-q'));
    if(prompt>=0 && prompt!==hit)selectHit(prompt,true);
    if(focusHere)findInput.focus({preventScroll:true});
  }
  async function chooseConversation(id, older = false, legacy = false) {
    if (older && (pendingAsk || !olderTurn || conversation?.id!==id || sourceRestricted))return;
    if ((busy && !selecting) || active(run) || (selecting && (older || (legacy?selecting.legacy:selecting.id)===id)))return;
    closeRename();
    if(!id){newChat();return;}
    if(!legacy && !older && conversation?.id===id){stopSelecting();return;}
    selecting?.controller.abort();
    // An older page is a cancellable read too. A late page must not replace
    // another selection or a draft, even after that selection has finished.
    const epoch=session().epoch, choice={...(older?{older:true}:legacy?{legacy:id}:{id}),controller:new AbortController()};
    selecting=choice;
    const loadVersion=version;
    const valid=()=>current(epoch) && selecting===choice && version===loadVersion;
    busy=true;controls();message(older?'正在读取更早的消息…':'正在读取对话…',false,true);
    try{
      if(legacy){
        await loadSingleQuestion(id,valid,choice.controller);
        return valid();
      }
      const updated=await loadConversation(id,older,valid,choice.controller);
      if(valid() && !active(run))message(updated?'对话有更新，已同步最新消息。':'');
      return valid();
    }catch(error){
      if(valid())message(error.message,true);
    }finally{
      if(valid()){
        selecting=null;busy=false;
        $('models-conversation').value=conversation?.id || '';
        controls();
      }
    }
  }
  function renderHistory() {
    $('models-history-list').replaceChildren();
    $('models-history').hidden = !recent.length;
    for (const item of recent) {
      const button = element('button', item.prompt_excerpt, 'quiet model-history-item');
      button.type = 'button'; button.dataset.run=item.id;
      button.addEventListener('click', () => chooseConversation(item.id,false,true));
      $('models-history-list').append(button);
    }
  }
  async function refreshUsage() { if(pane==='usage')await usage.refresh(); }
  let restoring=null;
  function stopRestoring(){
    restoring?.abort();restoring=null;
  }
  // On a full reload only the current owner's explicit history selection is known.
  // Stage its read alongside connections. Never display it before resolving active work.
  function restoreSelection(preferNew){
    stopRestoring();
    if(preferNew || conversation || run || branchDraft || pendingAsk || question.value.trim())return null;
    const id=historyThread();
    if(!id)return null;
    const controller=restoring=new AbortController();
    const result=call({action:'conversation',conversation_id:id},controller);
    result.catch(()=>{}); // The active run can supersede this read before it settles.
    return {id,controller,result};
  }
  async function open({preferNew=false,allowDraft=false}={}) {
    stopPaging();stopSelecting();
    const epoch = session().epoch, token = ++version;
    clearTimer();busy = true;
    initialDraft=preferNew && allowDraft && !connections.length && !conversation && !run && !pendingAsk && !branchDraft && !newDrafts.length && !question.value;
    if(initialDraft){
      $('chat-start').hidden=false;
      $('chat-greeting').textContent='想了解什么？';
      $('chat-examples').hidden=true;
      $('chat-connect').hidden=true;
    }
    controls();
    message('正在读取模型连接…', false, true);
    const overview=call({ action: 'connections' });
    const restore=restoreSelection(preferNew);
    try {
      const value = await overview;
      if (!current(epoch) || token !== version) return;
      const composing=!conversation && !run && !branchDraft && Boolean(question.value.trim());
      const original=composing && connections.find(item=>item.id===$('models-connection').value);
      const fromStartup=initialDraft;
      initialDraft=false;
      if(composing && value.active_run){
        rememberDraft();
        question.value='';
      }
      renderConnections(value);
      const needsModel=composing && !fromStartup && !value.active_run && (!original || !sameConnection(original));
      if(needsModel)requireModelChoice();
      const resume=!preferNew && !branchDraft && !composing && !run && !conversation ? historyThread() : undefined;
      const selected = value.active_run?.conversation_id || conversation?.id ||
        (resume!==undefined ? resume : !preferNew && !branchDraft && !composing ? conversations[0]?.id : null);
      const useRestore=restore && restore.id===selected && selected===resume && !value.active_run;
      if(!useRestore)stopRestoring();
      if(selected){
        try{
          let detail=null;
          if(useRestore){
            detail=await restore.result;
            if(!current(epoch) || token!==version)return;
            const listed=value.conversations.find(item=>item.id===selected);
            const received=detail.conversation;
            if(received.id!==selected || (listed && (listed.version!==received.version ||
                listed.connection_id!==received.connection_id || listed.updated_at!==received.updated_at ||
                Boolean(listed.ending)!==Boolean(received.ending))))detail=null;
          }
          await loadConversation(selected,false,()=>token===version,undefined,detail);
        }
        catch(error){
          if(!current(epoch) || token!==version)return;
          if(selected!==resume || value.active_run || ![403,404].includes(error.status))throw error;
          rememberThread(null);
          renderThread();message('上次查看的对话已不可用，请选择其他对话。',true);
          return;
        }
      }
      else if (active(run)) {renderRun();schedule();}
      else if (resume!==null && !preferNew && !run && !branchDraft && !composing && recent.length) await loadSingleQuestion(recent[0].id,()=>token===version);
      else renderThread();
      if(pane==='usage'){void refreshUsage();void dailyBudget.refreshVisible();}
      if (current(epoch) && token === version) message(needsModel?'请为草稿重新选择模型。':progressBanner(), needsModel, active(run));
    } finally {
      if(restore && restoring===restore.controller)stopRestoring();
      if (current(epoch) && token === version) { initialDraft=false; busy = false; controls(); }
    }
  }
  function renderRun({loaded=false}={}) {
    if (!run) return;
    $('models-fixed-links').hidden = active(run) || run.state === 'completed';
    const errors = { MODEL_OAUTH_REQUIRED: 'ChatGPT 授权已失效，请在个人连接中重新授权。', authentication: '模型认证失败，请管理员检查连接密钥。', rate_limit: '提供方暂时限制了调用，请稍后重试。',
      invalid_request: '提供方不支持当前模型名称或协议参数，请检查模型连接。',
      timeout: '回答超时，已停止等待。', process_restarted: '服务重启中断了这次回答，可以重新提问。',
      output_limit: '回答超过大小限制，请缩小问题范围。', cancelled: '已停止回答。' };
    Object.assign(errors,dailyErrors);
    $('models-answer').hidden = Boolean(run.conversation_id) || active(run) || !run.answer;
    if (run.conversation_id && !loaded) acceptTurn(run);
    const standalone=$('models-answer-text');
    if($('models-answer').hidden)standalone.textContent='';
    else {
      if (run.answer_html !== undefined) standalone.innerHTML = run.answer_html;
      else standalone.textContent = run.answer || '';
      codeTools(standalone,run);
    }
    if (active(run)) message(progressBanner(), false, true);
    else if (run.state === 'completed') message('');
    else if (run.state === 'cancelled') message('已停止回答。');
    else message(errors[run.error_code] || '暂时无法完成这次回答，请检查连接后重试。', true);
    controls();
  }
  function schedule(delay=1500) {
    clearTimer();
    if(visible && active(run))timer=setTimeout(poll,delay);
  }
  async function poll() {
    timer=null;
    if(!visible || !active(run))return;
    const epoch=session().epoch, id=run.id, generation=++pollVersion;
    const fresh=()=>current(epoch) && visible && generation===pollVersion && run?.id===id;
    let value;
    try {
      value=await call({action:'run',run_id:id});
    }catch(error){
      if(!fresh() || !active(run))return;
      const retryable=!error.status || error.status>=500 || error.status===408;
      if(retryable && ++pollFailures<=2){
        message('连接暂时中断，正在重新读取回答…',false,true);
        timer=setTimeout(poll,1500*pollFailures);
      }else{
        message('暂时读不到回答，可在这里再查进度。问题不会重复发送。',true);
        offerResume('run');
      }
      return;
    }
    if(!fresh() || !active(run))return;
    // A pending status read should not replace an identical thread and
    // collapse sources the user is currently reading.
    if(active(value) && JSON.stringify(value)===JSON.stringify(run)){
      message(progressBanner(),false,true);schedule();return;
    }
    const follow=nearBottom();
    run=value;renderRun();
    followAnswer(follow);
    if(active(run)){schedule();return;}
    if(!run.conversation_id)recent=[{id:run.id,prompt_excerpt:run.prompt.slice(0,160),state:run.state},...recent.filter(item=>item.id!==run.id)].slice(0,20);
    renderHistory();
    try {await refreshDialogue();}
    catch {if(fresh() && run.state==='completed')message('回答已收到，对话详情暂时无法刷新。');}
    if(fresh() && pane==='usage'){void refreshUsage();void dailyBudget.refreshVisible();}
  }
  async function loadSingleQuestion(id,valid,controller) {
    const epoch=session().epoch;
    let value;
    try{value=await call({action:'run',run_id:id},controller);}
    catch(error){
      if(current(epoch) && valid())throw error;
      return;
    }
    if(!current(epoch) || !valid())return;
    rememberPlace();rememberDraft();rememberThread(null);clearTimer();
    conversation=null;branchDraft=null;turns=[];olderTurn=null;pendingAsk=null;run=value;
    sourceRestricted=value.source_access==='restricted';canContinue=!sourceRestricted;
    $('models-purpose').value=value.purpose;
    renderConversationList();renderThread();question.value=sourceRestricted?'':value.prompt;
    renderRun();schedule();
  }
  $('models-question-form').addEventListener('submit', async event => {
    event.preventDefault(); if (busy || active(run) || !canContinue || sourceRestricted) return;
    const epoch = session().epoch, prompt = $('models-question').value.trim(), id = $('models-connection').value;
    if (branchDraft?.changeModel && !modelChangeConfirmed()) { message('请选择模型，并确认将分支之前的问答文字发送给该模型。', true); return; }
    if (!prompt || !id || promptLength(prompt)>promptLimit || !connections.some(item=>item.enabled && item.id===id)) return;
    closeRename();
    // The combined options are UI choices only. Keep the original wire protocol and consent.
    const pair=$('models-purpose').value;
    const explanation=jointMode();
    if(explanation && (conversation || branchDraft))return;
    const purpose=explanation?'resources':pair;
    if(!['resources','chat','vega','lyra','nova'].includes(purpose)){message('请选择对话用途。',true);return;}
    const roleSettings=explanation ? (pair==='vega,nova'?{}:{roles:explanationSequences[pair]}) : null;
    let limits;
    try { limits = conversation ? null : branchDraft?.changeModel && pendingAsk ? pendingAsk.dialogue_limits || null : requestedLimits(); }
    catch(error) { message(error.message,true); return; }
    const source = !branchDraft ? {} : {...(branchDraft.recover_run_id ? {recover_run_id:branchDraft.recover_run_id} : {parent_conversation_id:branchDraft.conversation_id,parent_turn:branchDraft.turn}),...(branchDraft.changeModel ? {confirm_model_change:true,expected_connection_version:branchDraft.confirmedTarget.version} : {})};
    if (!pendingAsk || pendingAsk.prompt !== prompt || pendingAsk.connection_id !== id || pendingAsk.purpose !== purpose || JSON.stringify(pendingAsk.role_dialogue || null) !== JSON.stringify(roleSettings) || JSON.stringify(pendingAsk.dialogue_limits || null) !== JSON.stringify(limits)) pendingAsk = { connection_id: id, client_request_id: crypto.randomUUID(), prompt, purpose, ...(explanation ? {role_dialogue:roleSettings} : {}), ...(conversation ? {conversation_id:conversation.id,expected_version:conversation.version} : {...(limits ? {dialogue_limits:limits} : {}),...source}) };
    // Show the user's text immediately, without counting it as a saved turn.
    const raw=question.value,home=$('chat-start'),wasHome=!home.hidden;
    const previousAnswer=$('models-answer'),wasAnswer=!previousAnswer.hidden;
    const returnFocus=[question,$('models-send')].includes(document.activeElement);
    busy=true;question.value='';controls();message('');
    home.hidden=previousAnswer.hidden=true;
    outgoing.textContent=prompt;sending.hidden=false;scrollEnd();
    try {
      const value = await call({ action: 'ask', request: pendingAsk });
      if (!current(epoch)) return;
      const follow=nearBottom();
      clearOutgoing();pendingAsk=null;
      resetLimits();run=value;$('chat-options').open=false;renderRun();
      followAnswer(follow);
      schedule();
      if(!active(run)){
        try{await refreshDialogue();}
        catch{if(current(epoch) && run?.state==='completed')message('回答已收到，对话详情暂时无法刷新。');}
      }
    } catch (error) {
      if (current(epoch)) {
        if(!sending.hidden){
          clearOutgoing();home.hidden=!wasHome;previousAnswer.hidden=!wasAnswer;
          question.value=raw;
        }
        if (error.status===409 && error.code==='MODEL_CONVERSATION_CHANGED' && conversation &&
            pendingAsk?.conversation_id===conversation.id){
          const shown=conversation;
          pendingAsk=null;
          try{
            await refreshDialogue();
            if(current(epoch) && conversation?.id===shown.id && !sourceRestricted && !active(run)){
              message('对话已变化，本次问题未发送。请核对最新对话后再继续。',true);
            }
          }catch{
            if(current(epoch) && conversation?.id===shown.id)message('对话已变化，本次问题未发送。请刷新对话后重试。',true);
          }
          return;
        }
        if (error.code === 'MODEL_CONVERSATION_ENDED') { pendingAsk = null; await refreshDialogue(); }
        if (error.code === 'MODEL_CONNECTION_CHANGED' && branchDraft?.changeModel) { pendingAsk = null; branchDraft.confirmedTarget = null; $('models-model-change-confirm').checked = false; }
        if (error.code === 'MODEL_CONVERSATION_CHANGED' && branchDraft?.recover_run_id) { pendingAsk = null; branchDraft.confirmedTarget = null; $('models-model-change-confirm').checked = false; message('原对话已变化，请回到原对话重新选择失败问题。未发送的问题仍保留。', true); return; }
        message(error.code === 'MODEL_CONVERSATION_ENDED' ? '该对话已结束；未发送的问题仍保留，请复制到新对话。' : error.code === 'MODEL_CONNECTION_CHANGED' ? '所选模型连接已更新，请刷新连接并重新核对后发送。问题已保留。' : error.message, true);
      }
    }
    finally {
      if(current(epoch)){
        busy=false;controls();
        if(returnFocus && visible && pane==='chat' && !question.disabled && document.activeElement===document.body)
          question.focus({preventScroll:true});
      }
    }
  });
  $('models-cancel').addEventListener('click', async () => {
    if (!active(run) || busy) return;
    const epoch = session().epoch; busy = true; controls();
    clearTimer();
    try {
      const value=await call({action:'cancel',run_id:run.id});
      if(current(epoch)){
        clearTimer();run=value;renderRun();
        if(active(run))schedule();
        else {await refreshDialogue();await refreshUsage();}
      }
    }
    catch (error) { if (current(epoch)) {message(error.message, true);if(active(run))schedule();} }
    finally { if (current(epoch)) { busy = false; controls(); } }
  });
  $('models-refresh').addEventListener('click',start);
  $('models-fixed-reservations').addEventListener('click', () => { if (!held()) openReservations(); });
  $('models-new-chat').addEventListener('click', newChat);
  $('models-end').addEventListener('click', () => {
    if (busy || active(run) || !conversation || conversation.ending || held()) return;
    closeRename(); endingDraft = {conversation_id:conversation.id,expected_version:conversation.version};
    $('models-end-title').textContent = '结束“'+conversation.title+'”？'; $('models-end-dialog').showModal();
  });
  $('models-end-cancel').addEventListener('click', closeEnding);
  $('models-end-dialog').addEventListener('cancel', event => { event.preventDefault(); if (!busy) closeEnding(); });
  $('models-end-confirm').addEventListener('click', async () => {
    if (!endingDraft || busy || active(run)) return;
    const epoch = session().epoch, draft = {...endingDraft}; busy = true; controls();
    $('models-end-status').textContent = '正在结束对话…';
    try {
      const value = await call({action:'close_conversation',request:draft});
      if (!current(epoch) || conversation?.id !== draft.conversation_id) return;
      conversation = value; canContinue = false; keepConversation(value); closeEnding();
      renderConversationList(); renderThread(); message('对话已结束，历史已保留。');
    } catch(error) {
      if (current(epoch)) { closeEnding(); message(error.status === 409 ? '对话已有变化，请刷新后再结束。' : error.message,true); }
    } finally { if (current(epoch)) { busy = false; controls(); } }
  });
  function navigateHistory(event){
    if(event.isComposing || event.keyCode===229 || event.defaultPrevented ||
       event.altKey || event.ctrlKey || event.metaKey || event.shiftKey ||
       window.matchMedia?.('(max-width: 900px)').matches)return;
    const input=$('models-search'),fromInput=event.target===input;
    if(!fromInput && event.key==='Escape'){event.preventDefault();input.focus();return;}
    if(!historyReady || !['ArrowDown','ArrowUp'].includes(event.key))return;
    const threads=new Set(conversations.map(item=>item.id));
    const results=[...$('chat-recent').children].filter(row=>!row.disabled && threads.has(row.dataset.thread));
    if(!results.length)return;
    const index=results.indexOf(event.target);
    const target=event.key==='ArrowDown'?results[index+1]:fromInput?results.at(-1):results[index-1] || input;
    if(target){event.preventDefault();target.focus();}
  }
  $('models-search').addEventListener('keydown',navigateHistory);
  $('chat-recent').addEventListener('keydown',navigateHistory);
  $('models-search').addEventListener('input',queueSearch);
  searchPrompts.addEventListener('change',()=>{
    updateFilterButtons();
    if($('models-search').value.trim() || searchQuery)return findConversations();
  });
  $('models-history-purpose').addEventListener('change',findConversations);
  dateFilter.addEventListener('change',()=>{
    dayFilter.hidden=dateFilter.value!=='day';
    if(!dayFilter.hidden){
      dayFilter.max=window.arisCalendarRange(chatZone(),'week')[1];
      if(!dayFilter.value)dayFilter.value=dayFilter.max;
      dayFilter.focus();
    }
    return findConversations();
  });
  dayFilter.addEventListener('change',findConversations);
  $('models-search-form').addEventListener('submit', event => { event.preventDefault(); findConversations(); });
  $('models-search-clear').addEventListener('click', () => { if (!busy && !active(run)) { searchPrompts.checked=false; $('models-search').value = ''; $('models-history-purpose').value = ''; dateFilter.value=dayFilter.value=''; filterPanel(false); findConversations(); } });
  $('models-rename').addEventListener('click', () => {
    if (busy || active(run) || !conversation || held()) return;
    if(renameDraft)return;
    closeFind();
    renameDraft = {conversation_id:conversation.id,expected_version:conversation.version,expected_title:conversation.title};
    const input=$('models-title-input');
    input.value=conversation.title;
    $('models-rename-form').hidden=false;
    input.focus({preventScroll:true});
    input.select?.();
  });
  function cancelRename(){
    if(busy || !renameDraft)return;
    closeRename();$('models-rename').focus({preventScroll:true});
  }
  $('models-rename-cancel').addEventListener('click',cancelRename);
  $('models-rename-form').addEventListener('keydown',event=>{
    if(event.key==='Escape' && !event.isComposing && event.keyCode!==229){
      event.preventDefault();cancelRename();
    }
  });
  $('models-rename-form').addEventListener('submit', async event => {
    event.preventDefault(); if (busy || active(run) || !renameDraft || held() || conversation?.id!==renameDraft.conversation_id) return;
    const epoch = session().epoch, draft = {...renameDraft,title:$('models-title-input').value.trim()};
    if(!draft.title){$('models-title-input').focus();return;}
    if(draft.title===draft.expected_title){cancelRename();return;}
    busy = true; controls(); message('正在保存标题…',false,true);
    try {
      const value = await call({action:'rename_conversation',request:draft});
      if (!current(epoch) || conversation?.id !== draft.conversation_id) return;
      conversation = value; keepConversation(value); closeRename(); renderConversationList(); renderThread(); message('对话标题已更新。');
    } catch(error) { if (current(epoch)) message(error.status === 409 ? '对话已有变化，请刷新后再重命名。' : error.message,true); }
    finally { if (current(epoch)) { busy = false; controls(); } }
  });
  $('models-connection').addEventListener('change', () => {
    if (!branchDraft?.changeModel) { controls();return; }
    if (pendingAsk) { $('models-connection').value = pendingAsk.connection_id; return; }
    $('models-model-change-confirm').checked = false; branchDraft.confirmedTarget = null; renderThread(); controls();
  });
  $('models-model-change-confirm').addEventListener('change', () => {
    if (branchDraft?.changeModel) {
      const target = connections.find(value => value.id === $('models-connection').value);
      branchDraft.confirmedTarget = $('models-model-change-confirm').checked && target ? {id:target.id,version:target.version,label:target.label,model:target.model} : null;
    }
    controls();
  });
  $('models-purpose').addEventListener('change',()=>{
    if(busy || active(run) || conversation || branchDraft)return;
    const limit=$('models-max-turns');
    if(jointMode()){
      if(explanationTurns===null)explanationTurns=limit.value;
      limit.value='1';
    }else if(explanationTurns!==null){
      limit.value=explanationTurns;
      explanationTurns=null;
    }
    pendingAsk=null;renderThread();controls();
  });
  $('models-conversation').addEventListener('change', () => openHistoryResult($('models-conversation').value));
  $('models-older-turns').addEventListener('click', () => chooseConversation(conversation.id, true));
  moreButton.addEventListener('click',async()=>{
    if(pageRead || busy || active(run) || !historyReady || !conversationCursor)return;
    const epoch=session().epoch,cursor=conversationCursor,token=searchVersion;
    const controller=pageRead=new AbortController();
    const fresh=()=>current(epoch) && pageRead===controller && token===searchVersion && cursor===conversationCursor;
    pageStatus('正在加载…');
    let failed=false;
    try{
      const value=await call({action:'conversations',search:searchQuery,...(searchedPrompts?{include_prompts:true}:{}),...(purposeQuery?{purpose:purposeQuery}:{}),...periodQuery?.range,...cursor},controller);
      if(!fresh())return;
      conversations=[...conversations,...value.items.filter(item=>!conversations.some(old=>old.id===item.id))];
      moreChats=Boolean(value.before);
      conversationCursor=moreChats?{before:value.before,before_id:value.before_id}:null;
      renderConversationList();
    }catch{
      failed=fresh();
    }finally{
      if(pageRead===controller){
        pageRead=null;
        pageStatus(failed?'加载失败，重试':'更多对话');
      }
    }
  });
  $('models-new').addEventListener('click', () => { $('models-edit').value = ''; configureConnection(); });
  $('models-edit').addEventListener('change', () => configureConnection(connections.find(item => item.id === $('models-edit').value)));
  $('models-protocol').addEventListener('change', () => {
    if (['', 'https://api.openai.com/v1', 'https://api.anthropic.com/v1'].includes($('models-url').value)) $('models-url').value = $('models-protocol').value === 'anthropic_messages' ? 'https://api.anthropic.com/v1' : 'https://api.openai.com/v1';
  });
  $('models-pricing-enabled').addEventListener('change', pricingControls);
  $('models-config-form').addEventListener('submit', event => {
    event.preventDefault(); if (saving) return;
    let pricing = null;
    if ($('models-pricing-enabled').checked) {
      const input = $('models-input-price').value, output = $('models-output-price').value;
      if (![input,output].every(value => /^\d+(?:\.\d{1,6})?$/.test(value) && Number(value) <= 1000000)) { message('请填写输入和输出单价（0 至 1,000,000，最多 6 位小数）。',true); return; }
      pricing = {input_usd_per_million:input,output_usd_per_million:output};
    }
    proposed = { connection_id: editId, expected_version: editVersion, label: $('models-label').value.trim(),
      configuration: { ...(connections.find(item => item.id === editId)?.configuration || {}), protocol: $('models-protocol').value, base_url: $('models-url').value.trim(), model: $('models-model').value.trim(), chat_token_parameter: $('models-chat-limit').value, chat_instructions_role: $('models-chat-role').value, anthropic_version: $('models-anthropic-version').value },
      shared: $('models-shared').checked, enabled: $('models-enabled').checked };
    if ($('models-key').value) proposed.credential = $('models-key').value;
    if (pricing) proposed.pricing = pricing;
    else if (connections.find(item => item.id === editId)?.pricing) proposed.clear_pricing = true;
    const rows = [['连接名称', proposed.label], ['API Base URL', proposed.configuration.base_url], ['模型', proposed.configuration.model],
      ['共享给工作区', proposed.shared ? '是' : '否'], ['连接状态', proposed.enabled ? '启用' : '停用'], ['API key', proposed.credential ? '更新密钥' : '保留原密钥']];
    if (pricing) rows.push(['未来费用估算 · USD / 百万 Token','输入 '+pricing.input_usd_per_million+' / 输出 '+pricing.output_usd_per_million]);
    else if (proposed.clear_pricing) rows.push(['未来费用估算','移除费率；旧调用的估算保留']);
    $('models-confirm-content').replaceChildren(...rows.flatMap(([label, value]) => [element('dt', label), element('dd', value)]));
    $('models-confirm-status').textContent = ''; $('models-confirm').showModal();
  });
  function cancelConfirm() { if (!saving) { proposed = null; $('models-confirm').close(); } }
  $('models-confirm-close').addEventListener('click', cancelConfirm);
  $('models-confirm-cancel').addEventListener('click', cancelConfirm);
  $('models-confirm').addEventListener('cancel', event => { if (saving) event.preventDefault(); else proposed = null; });
  $('models-confirm-save').addEventListener('click', async () => {
    if (!proposed || saving) return;
    const epoch = session().epoch, body = proposed; proposed = null; saving = true;
    $('models-key').value = ''; $('models-confirm-status').textContent = 'Saving…'; controls();
    try {
      const value = await call({ action: 'save_connection', request: body });
      if (!current(epoch)) return;
      configureConnection(value); $('models-confirm').close(); await open();
      if (current(epoch)) message('模型连接已保存。');
    } catch (error) { if (current(epoch)) { $('models-confirm').close(); message(error.name === 'AbortError' ? '保存结果尚未确认，请刷新连接后查看。' : error.message, true); } }
    finally { delete body.credential; if (current(epoch)) { saving = false; controls(); } }
  });
  async function start(options){
    const epoch=session().epoch;
    try { await open(options); }
    catch(error){
      if(current(epoch)){
        message('暂时无法打开对话，请重试。',true);
        offerResume('open');
      }
    }
  }
  function syncRoute(){
    if(visible && !sourceRestricted && (conversation || !busy))rememberThread(conversation?.id ?? null);
  }
  return { clear, open, start, controls, suggestDevice, syncRoute, present() { visible = true; latestVisibility(); if(active(run))schedule(); chatgpt.present(); }, leave() { closeReading?.();stopPaging();stopSelecting();visible = false; if(active(run))clearTimer(); conversationUsage.pause(); dailyBudget.pause(); chatgpt.leave(); } };
};
