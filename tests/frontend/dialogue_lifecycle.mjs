import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {randomUUID} from 'node:crypto';

class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.dataset={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.classList={toggle(){}};}
  append(...nodes){this.children.push(...nodes);}
  replaceChildren(...nodes){this.children=nodes;}
  addEventListener(name,callback){this.listeners[name]=callback;}
  setAttribute(){}
  focus(){}
  scrollIntoView(){this.visited=true;}
  showModal(){this.open=true;}
  close(){this.open=false;}
}
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
const walk=node=>node.children.flatMap(child=>child instanceof Element?[child,...walk(child)]:[]);
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={getElementById:()=>null,createElement:tag=>new Element(tag),createTextNode:text=>({textContent:text}),querySelectorAll:()=>[]};
  const Option=function(text,value){const node=new Element('option');node.textContent=text;node.value=value;return node;};
  const timers=new Map();let tid=0;
  const tick=async delay=>{
    const entry=[...timers].find(([,item])=>item.delay===delay);
    assert(entry,'expected timer '+delay);
    timers.delete(entry[0]);await entry[1].fn();await settle();
  };
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,Option,
    setTimeout(fn,delay){timers.set(++tid,{fn,delay});return tid;},clearTimeout(id){timers.delete(id);},crypto:{randomUUID}});
  const copied=[];
  window.navigator={clipboard:{writeText:async text=>{copied.push(text);throw new Error('fixture refusal');}}};
  let usageLoads=0;window.ARISModelUsage=()=>({clear(){},configure(){},refresh:async()=>{usageLoads++;}});
  window.ARISChatGPT=()=>({clear(){},render(){},present(){},leave(){}});
  const session={epoch:1,session:{actor:{user_id:'owner',timezone:'UTC'}}},calls=[];
  let summary={id:'conversation',title:'Saved dialogue',connection_id:'model',version:1,updated_at:new Date().toISOString()},canContinue=true;
  const run={id:'answer',conversation_id:summary.id,connection_id:'model',turn_index:1,prompt:'Old question',answer:'Kept answer',state:'completed',purpose:'chat',created_at:summary.updated_at};
  const modelConnections=[{id:'model',label:'Fixture',model:'test',version:1,enabled:true,owned:true,editable:false},{id:'other',label:'Other model',model:'alternate',version:3,enabled:true,owned:true,editable:false}];
  let delayedClose=null,expireOnAsk=false,failOnAsk=false,unknownAsk=false,askCount=0,delaySearch=null,explanationResult=null;
  let restricted=false, offline=false, runErrors=0, deferredRun=null;
  const request=async(path,body)=>{
    calls.push(body);
    if(offline)throw Error('offline');
    if(body.action==='run'){
      assert.equal(body.run_id,run.id);
      if(deferredRun)return new Promise(resolve=>{deferredRun=resolve;});
      if(runErrors-->0)throw Object.assign(Error('offline'),{status:503});
      run.state='completed';return structuredClone(run);
    }
    if(body.action==='cancel'){run.state='cancelled';return structuredClone(run);}
    if(body.action==='conversations')return delaySearch?new Promise(resolve=>{delaySearch=resolve;}):{items:body.purpose==='lyra'?[]:[{...structuredClone(summary),id:'filtered-chat'}],before:body.purpose==='vega'&&!body.before?'2026-12-01T00:00:00Z':null,before_id:body.purpose==='vega'&&!body.before?'cursor-id':null};
    if(body.action==='connections')return {connections:structuredClone(modelConnections),conversations:[summary],conversations_more:false,recent_runs:[],active_run:null,can_manage_shared:false};
    if(body.action==='conversation')return {conversation:structuredClone(summary),runs:[structuredClone(run)],before_turn:null,can_continue:canContinue,purpose:run.purpose,source_access:restricted?'restricted':undefined};
    if(body.action==='close_conversation'){
      if(delayedClose)return new Promise(resolve=>{delayedClose=resolve;});
      canContinue=false;summary={...summary,ending:{reason:'owner_ended',at:new Date().toISOString()}};return structuredClone(summary);
    }
    if(body.action==='ask'){
      if(unknownAsk)throw Object.assign(Error('Fixture connection interrupted'),{status:503});
      if(body.request.confirm_model_change && modelConnections.find(item=>item.id===body.request.connection_id)?.version!==body.request.expected_connection_version) throw Object.assign(Error('Selected connection changed'),{status:409,code:'MODEL_CONNECTION_CHANGED'});
      if(expireOnAsk){canContinue=false;summary={...summary,ending:{reason:'expired',at:new Date().toISOString()}};throw Object.assign(Error('ended'),{code:'MODEL_CONVERSATION_ENDED',status:409});}
      const limits=body.request.dialogue_limits,reason=limits?.max_tokens?'token_limit':Number(limits?.max_cost_usd || 0)?'cost_limit':limits?.max_turns===1?'turn_limit':null;
      summary={...summary,id:'limited',connection_id:body.request.connection_id,version:body.request.expected_version ? body.request.expected_version+1 : 1,limits,ending:reason?{reason}:undefined};canContinue=!reason;
      Object.assign(run,{id:'limited-answer-'+(++askCount),conversation_id:'limited',connection_id:body.request.connection_id,turn_index:summary.version,prompt:body.request.prompt,purpose:body.request.purpose,state:failOnAsk?'failed':'completed',answer:failOnAsk?'':'Kept answer',error_code:failOnAsk?'timeout':null});
      if(body.request.role_dialogue && explanationResult)Object.assign(run,structuredClone(explanationResult));else{delete run.role_dialogue;delete run.role_explanations;}
      return structuredClone(run);
    }
    throw Error('Unexpected action '+body.action);
  };
  const surface=window.ARISModels({$,request,session:()=>session});
  $('models-purpose').value='chat';
  surface.present();
  offline=true;await surface.start();assert(!$('models-resume').hidden);
  offline=false;run.state='running';runErrors=3;
  $('models-resume').listeners.click();await settle();
  await tick(1500);await tick(1500);await tick(3000);
  assert(!$('models-resume').hidden && $('models-refresh').disabled);
  assert.equal(timers.size,0,'no endless polling');
  $('models-resume').listeners.click();await tick(0);
  assert.equal(run.state,'completed');assert($('models-resume').hidden);assert.equal(timers.size,0);
  assert.equal(calls.filter(c=>c.action==='ask').length,0);
  run.state='running';await surface.open();deferredRun=true;
  const viewport=$('chat-scroll'),latest=$('chat-latest');
  Object.assign(viewport,{scrollTop:30,scrollHeight:2000,clientHeight:600});
  viewport.listeners.scroll();assert(!latest.hidden);
  latest.listeners.click();assert(latest.hidden);assert.equal(viewport.scrollTop,2000);
  assert(!$('models-question').disabled && $('models-send').disabled);
  $('models-question').value='Draft while running';
  const beforeDraft=calls.length;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.length,beforeDraft,'drafting cannot send a second request');
  const messageRow=$('models-messages').children[0];
  const sameRunCheck=tick(1500);await settle();deferredRun({...run});await sameRunCheck;deferredRun=true;
  assert.equal($('models-messages').children[0],messageRow,'unchanged poll preserves message elements');
  const late=tick(1500);await settle();await $('models-cancel').listeners.click();
  assert.equal($('models-question').value,'Draft while running');
  deferredRun({...run,state:'running'});await late;deferredRun=null;
  assert.equal(timers.size,0);assert($('models-cancel').hidden,'late status cannot resurrect cancellation');
  run.state='running';await surface.open();viewport.scrollTop=0;
  await tick(1500);
  assert.equal($('models-question').value,'Draft while running');
  assert.equal(viewport.scrollTop,0);assert(!latest.hidden,'a completed reply does not move someone reading history');
  assert(!$('models-send').disabled);
  const reuse=walk($('models-messages')).find(node=>node.textContent==='再次编辑');
  reuse.isConnected=true;
  const beforeReuse=calls.length;
  $('chat-find-toggle').listeners.click();
  const find=$('chat-find-input');
  find.value='E';find.listeners.input({});
  assert.equal($('chat-find-count').textContent,'2 / 2');
  $('chat-find-previous').listeners.click();
  assert.equal($('chat-find-count').textContent,'1 / 2');
  assert(walk($('models-messages')).find(n=>n.textContent===run.prompt).visited);
  find.value='[';find.listeners.input({});
  assert.equal($('chat-find-count').textContent,'未找到');
  $('chat-find').listeners.keydown({key:'Escape',preventDefault(){}});
  assert($('chat-find').hidden);assert.equal(find.value,'');
  $('chat-find-toggle').listeners.click();find.value='Old';find.listeners.input({});
  reuse.listeners.click();assert.equal($('models-question').value,'Draft while running');
  $('models-question').value='';$('models-question').listeners.input();assert($('models-message').hidden);reuse.listeners.click();
  assert.equal($('models-question').value,run.prompt);assert.equal(beforeReuse,calls.length);
  assert(walk($('models-messages')).some(n=>n.tagName==='details' && !n.open && n.children[0].textContent==='分支对话'));
  const copy=walk($('models-messages')).find(node=>node.textContent==='复制回答');
  copy.isConnected=true;await copy.listeners.click();
  assert.deepEqual(copied,['Kept answer']);assert.match(copy.textContent,/手动/);
  $('models-question').value='Unsaved follow up';
  $('models-new-chat').listeners.click();assert($('chat-find').hidden);assert.equal(find.value,'');
  assert.equal($('models-question').value,'');
  $('chat-recent').children[0].listeners.click();await settle();
  assert.equal($('models-question').value,'Unsaved follow up');
  $('models-question').value='';
  assert.equal(usageLoads,0);assert.equal($('chat-recent').children[0].textContent,summary.title);
  $('assistant-usage').listeners.click();await settle();assert.equal(usageLoads,1);
  assert($('assistant-chat-pane').hidden);$('assistant-chat').listeners.click();assert(!$('assistant-chat-pane').hidden);
  let submitted=0;
  $('models-question-form').requestSubmit=()=>{submitted++;};
  $('models-question').value='问';
  const enter=extra=>$('models-question').listeners.keydown({key:'Enter',preventDefault(){},...extra});
  enter({isComposing:true});enter({shiftKey:true});enter({keyCode:229});assert.equal(submitted,0);
  enter({});assert.equal(submitted,1);$('models-question').value='';
  assert.equal($('models-dialogue-settings').hidden,true);
  $('models-end').listeners.click();assert($('models-end-dialog').open);
  const before=calls.length;$('models-end-cancel').listeners.click();assert.equal(calls.length,before,'Cancelling an immediate local preview does not send a request');
  $('models-end').listeners.click();await $('models-end-confirm').listeners.click();
  assert.equal(calls.at(-1).action,'close_conversation');assert.equal(calls.at(-1).request.expected_version,1);
  assert($('models-question').disabled);assert($('models-end').hidden);assert(!$('models-end-dialog').open);
  assert(walk($('models-messages')).some(node=>node.textContent==='Kept answer'));
  assert(!walk($('models-messages')).some(node=>node.textContent==='再次编辑'));
  assert(walk($('models-messages')).some(node=>node.textContent==='从这里新建对话'),'Ended history can still start a branch');
  const switchModel=walk($('models-messages')).find(node=>node.textContent==='换模型继续');assert(switchModel);
  const beforeSwitch=calls.length;switchModel.listeners.click();assert.equal(calls.length,beforeSwitch);assert.equal($('models-connection').value,'');
  assert(!$('models-model-change').hidden);assert($('models-send').disabled);$('models-question').value='Selected model branch';
  $('models-connection').value='other';$('models-connection').listeners.change();await $('models-question-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,beforeSwitch);
  $('models-model-change-confirm').checked=true;$('models-model-change-confirm').listeners.change();assert(!$('models-send').disabled);
  $('models-connection').value='model';$('models-connection').listeners.change();assert(!$('models-model-change-confirm').checked);assert($('models-send').disabled);
  $('models-connection').value='other';$('models-connection').listeners.change();$('models-model-change-confirm').checked=true;$('models-model-change-confirm').listeners.change();
  modelConnections[1].version=4;await surface.open();assert(!$('models-model-change-confirm').checked);assert.equal($('models-question').value,'Selected model branch');
  $('models-model-change-confirm').checked=true;$('models-model-change-confirm').listeners.change();unknownAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const uncertainSwitch=calls.findLast(call=>call.action==='ask').request;assert.equal(uncertainSwitch.expected_connection_version,4);
  modelConnections[1].version=5;await surface.open();assert($('models-model-change-confirm').checked);assert($('models-connection').disabled);assert($('models-question').disabled);
  unknownAsk=false;await $('models-question-form').listeners.submit({preventDefault(){}});
  const knownRejectedSwitch=calls.findLast(call=>call.action==='ask').request;assert.equal(knownRejectedSwitch.client_request_id,uncertainSwitch.client_request_id);assert.equal(knownRejectedSwitch.expected_connection_version,4);
  assert(!$('models-model-change-confirm').checked);assert.equal($('models-question').value,'Selected model branch');assert.match($('models-message').textContent,/连接已更新/);
  await surface.open();$('models-model-change-confirm').checked=true;$('models-model-change-confirm').listeners.change();
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const switched=calls.findLast(call=>call.action==='ask').request;assert.notEqual(switched.client_request_id,uncertainSwitch.client_request_id);
  assert.equal(switched.connection_id,'other');assert.equal(switched.confirm_model_change,true);assert.equal(switched.expected_connection_version,5);
  assert.equal(switched.parent_conversation_id,'conversation');assert.equal(switched.parent_turn,1);assert.equal(switched.purpose,'chat');
  $('models-new-chat').listeners.click();assert(!$('models-model-change-confirm').checked);assert($('models-model-change').hidden);switchModel.listeners.click();assert($('models-model-change').hidden,'A stale switch button cannot prepare a branch in another view');
  $('models-connection').value='model';$('models-question').value='One final question';$('models-max-turns').value='1';
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const sent=calls.findLast(call=>call.action==='ask');assert.equal(sent.request.dialogue_limits.max_turns,1);
  assert(!('conversation_id' in sent.request));assert.match($('models-conversation-note').textContent,/问题上限/);assert($('models-send').disabled);
  $('models-new-chat').listeners.click();assert.equal($('models-max-turns').value,'');assert.equal($('models-accept-until').value,'');
  $('models-connection').value='model';$('models-question').value='Token threshold question';$('models-max-tokens').value='-1';
  const beforeInvalid=calls.length;await $('models-question-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,beforeInvalid);
  $('models-max-tokens').value='1';await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.findLast(call=>call.action==='ask').request.dialogue_limits.max_tokens,1);
  assert.match($('models-conversation-note').textContent,/累计 Token 阈值/);assert($('models-send').disabled);
  $('models-new-chat').listeners.click();assert.equal($('models-max-cost').value,'');$('models-connection').value='model';$('models-question').value='Cost threshold question';$('models-max-cost').value='0.0000001';
  const beforeCost=calls.length;await $('models-question-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,beforeCost);
  $('models-max-cost').value='0.000001';await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.findLast(call=>call.action==='ask').request.dialogue_limits.max_cost_usd,'0.000001');
  assert.match($('models-conversation-note').textContent,/已记录费用阈值/);assert($('models-send').disabled);
  $('models-new-chat').listeners.click();assert.equal($('models-max-cost').value,'');assert.equal($('models-max-tokens').value,'');$('models-connection').value='model';$('models-question').value='Unlimited question';$('models-max-tokens').value='0';$('models-max-cost').value='0';
  await $('models-question-form').listeners.submit({preventDefault(){}});
  assert(!('dialogue_limits' in calls.findLast(call=>call.action==='ask').request),'An explicit zero preserves the original unlimited request contract');
  $('models-new-chat').listeners.click();$('models-connection').value='model';$('models-question').value='Retry this exact question';failOnAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const failedRequest=calls.findLast(call=>call.action==='ask').request;
  const retry=walk($('models-messages')).find(node=>node.textContent==='重新提问');assert(retry);
  $('models-question').value='Keep another unsent question';let beforeRetry=calls.length;retry.listeners.click();
  assert.equal(calls.length,beforeRetry);assert.equal($('models-question').value,'Keep another unsent question');
  $('models-new-chat').listeners.click();beforeRetry=calls.length;retry.listeners.click();
  assert.equal(calls.length,beforeRetry);assert.equal($('models-question').value,'','A removed retry button cannot fill another conversation');
  await surface.open();const currentRetry=walk($('models-messages')).find(node=>node.textContent==='重新提问');
  beforeRetry=calls.length;currentRetry.listeners.click();
  assert.equal($('models-question').value,'Keep another unsent question','restored drafts also block accidental retry');
  $('models-question').value='';currentRetry.listeners.click();assert.equal(calls.length,beforeRetry);assert.equal($('models-question').value,'Retry this exact question');
  assert.match($('models-message').textContent,/新的费用/);unknownAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const unknownRequest=calls.findLast(call=>call.action==='ask').request;beforeRetry=calls.length;currentRetry.listeners.click();
  assert.equal(calls.length,beforeRetry);assert.match($('models-message').textContent,/尚未确认/);assert.equal($('models-question').value,'Retry this exact question');
  unknownAsk=false;failOnAsk=false;await $('models-question-form').listeners.submit({preventDefault(){}});
  const retriedRequest=calls.findLast(call=>call.action==='ask').request;
  assert.notEqual(retriedRequest.client_request_id,failedRequest.client_request_id);assert.equal(retriedRequest.client_request_id,unknownRequest.client_request_id,'An uncertain send keeps its original deduplication identity');assert.equal(retriedRequest.expected_version,1);
  assert.equal(retriedRequest.conversation_id,'limited');assert.equal(retriedRequest.prompt,failedRequest.prompt);
  assert(!walk($('models-messages')).some(node=>node.textContent==='重新提问'));
  // A failed first question can explicitly choose a different model, without a completed answer.
  $('models-new-chat').listeners.click();$('models-connection').value='model';$('models-question').value='Recover with a chosen model';failOnAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const failureId=run.id,recoveryButton=walk($('models-messages')).find(node=>node.textContent==='换模型重新提问');assert(recoveryButton);
  $('models-question').value='Keep an unrelated draft';const beforeRecovery=calls.length;recoveryButton.listeners.click();
  assert.equal(calls.length,beforeRecovery);assert.equal($('models-question').value,'Keep an unrelated draft');
  $('models-question').value='';recoveryButton.listeners.click();assert.equal(calls.length,beforeRecovery);
  assert.equal($('models-question').value,'Recover with a chosen model');assert.equal($('models-connection').value,'');assert($('models-send').disabled);
  assert.match($('models-model-change-target').textContent,/失败前/);$('models-connection').value='other';$('models-connection').listeners.change();
  await $('models-question-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,beforeRecovery);
  $('models-model-change-confirm').checked=true;$('models-model-change-confirm').listeners.change();unknownAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const uncertainRecovery=calls.findLast(call=>call.action==='ask').request;
  assert.equal(uncertainRecovery.recover_run_id,failureId);assert.equal(uncertainRecovery.confirm_model_change,true);
  assert(!('parent_conversation_id' in uncertainRecovery));assert(!('conversation_id' in uncertainRecovery));
  assert($('models-connection').disabled);assert($('models-question').disabled);
  unknownAsk=false;failOnAsk=false;await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.findLast(call=>call.action==='ask').request.client_request_id,uncertainRecovery.client_request_id);
  assert.equal(calls.findLast(call=>call.action==='ask').request.expected_connection_version,5);
  $('models-new-chat').listeners.click();recoveryButton.listeners.click();assert.equal($('models-question').value,'');
  $('models-new-chat').listeners.click();$('models-connection').value='model';$('models-purpose').value='vega';$('models-purpose').listeners.change();
  assert.match($('models-conversation-note').textContent,/Vega/);$('models-question').value='A focused GPU question';
  await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.findLast(call=>call.action==='ask').request.purpose,'vega');assert.equal($('models-purpose').value,'vega');assert($('models-purpose').disabled);
  // Configuring estimates is an immediate local preview; cancelling never writes a price.
  $('models-new').listeners.click();$('models-label').value='Priced API';$('models-model').value='fixture';
  $('models-pricing-enabled').checked=true;$('models-pricing-enabled').listeners.change();
  assert(!$('models-input-price').disabled);$('models-input-price').value='';$('models-output-price').value='1';
  $('models-config-form').listeners.submit({preventDefault(){}});assert(!$('models-confirm').open);
  $('models-input-price').value='0';$('models-output-price').value='1.25';
  const beforePrice=calls.length;$('models-config-form').listeners.submit({preventDefault(){}});
  assert($('models-confirm').open);assert.equal(calls.length,beforePrice);
  assert(walk($('models-confirm-content')).some(node=>node.textContent==='输入 0 / 输出 1.25'));
  $('models-confirm-cancel').listeners.click();assert.equal(calls.length,beforePrice);
  // A server-side expiry keeps the unsent question while refreshing only its boundary.
  summary={...summary,id:'expiring',ending:undefined};canContinue=true;run.conversation_id='expiring';expireOnAsk=true;await surface.open();
  $('models-question').value='Keep this unsent draft';await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal($('models-question').value,'Keep this unsent draft');assert.match($('models-conversation-note').textContent,/截止时间/);
  $('models-question').value='Keep while filtering';const beforeFilterAsks=calls.filter(item=>item.action==='ask').length;
  $('models-history-purpose').value='vega';$('models-search').value='_%';$('models-search-form').listeners.submit({preventDefault(){}});await settle();
  assert.equal(calls.at(-1).purpose,'vega');assert.equal(calls.at(-1).search,'_%');assert.equal($('models-question').value,'Keep while filtering');assert.equal(calls.filter(item=>item.action==='ask').length,beforeFilterAsks);
  assert($('models-conversation').children.some(item=>item.textContent==='当前对话 · '+summary.title));assert.match($('models-search-note').textContent,/Vega/);
  await $('models-more-chats').listeners.click();assert.equal(calls.at(-1).purpose,'vega');assert.equal(calls.at(-1).before_id,'cursor-id');
  await surface.open();assert.match($('models-search-note').textContent,/Vega/,'workspace refresh preserves the selected purpose');$('models-question').value='Keep while filtering';
  $('models-history-purpose').value='lyra';$('models-search-form').listeners.submit({preventDefault(){}});await settle();assert.match($('models-search-note').textContent,/Lyra.*：0/);assert.equal($('models-conversation').value,summary.id);
  $('models-search-clear').listeners.click();await settle();assert(!('purpose' in calls.at(-1)));assert.equal($('models-history-purpose').value,'');assert.equal($('models-question').value,'Keep while filtering');
  $('models-search').value='未';$('models-search').listeners.input({isComposing:true});
  assert(![...timers.values()].some(item=>item.delay===300));
  delaySearch=true;$('models-search').value='old';$('models-search').listeners.input({});
  const lateSearch=tick(300);await settle();const finishOld=delaySearch;delaySearch=null;
  assert(!$('models-search').disabled,'typing must not block on the network');
  $('models-search').value='new';$('models-search').listeners.input({});await tick(300);
  finishOld({items:[],before:null});await lateSearch;
  assert.match($('models-search-note').textContent,/new/);
  $('models-history-purpose').value='lyra';await $('models-history-purpose').listeners.change();
  assert.match($('models-search-note').textContent,/Lyra.*：0/);
  delaySearch=true;$('models-history-purpose').value='chat';$('models-search-form').listeners.submit({preventDefault(){}});await settle();session.epoch++;surface.clear();delaySearch({items:[summary],before:null,before_id:null});delaySearch=null;await settle();assert.equal($('models-history-purpose').value,'');assert.equal($('models-conversation').children.length,1);assert.equal($('models-conversation').children[0].textContent,'新对话');
  // A close response arriving after sign-out cannot restore private history or success notices.
  const retainedRun=structuredClone(run),retainedSummary=structuredClone(summary);
  expireOnAsk=false;$('models-new-chat').listeners.click();$('models-purpose').value='resources';$('models-purpose').listeners.change();
  $('models-max-turns').value='7';const beforeExplanation=calls.length;
  $('models-explanation').checked=true;$('models-explanation').listeners.change();assert.equal(calls.length,beforeExplanation);assert.equal($('models-max-turns').value,'1');assert($('models-max-turns').disabled);assert.match($('models-conversation-note').textContent,/Vega.*Nova/);
  $('models-explanation').checked=false;$('models-explanation').listeners.change();assert.equal($('models-max-turns').value,'7','unchecking restores the previous unsaved question limit');
  $('models-explanation').checked=true;$('models-explanation').listeners.change();$('models-connection').value='model';$('models-question').value='Explain hardware and booking constraints';unknownAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});const uncertainExplanation=calls.findLast(call=>call.action==='ask').request;
  assert.deepEqual(JSON.parse(JSON.stringify(uncertainExplanation.role_dialogue)),{});assert.equal(uncertainExplanation.dialogue_limits.max_turns,1);
  explanationResult={state:'interrupted',answer:'',answer_html:'',error_code:'timeout',role_dialogue:{settings:{kind:'resource_explanation',max_invocations:6,timeout_seconds:180},responses:[{role:'vega',answer:'First step retained'}]},role_explanations:[{role:'vega',answer_html:'<p>First step retained</p>'}]};unknownAsk=false;
  explanationResult.role_usage=[{role:'vega',in_progress:0,totals:{attempts:2,completed:2,known_input_tokens:110,known_output_tokens:23,known_cost_usd:'0.000450000',missing_cost_reports:0}},{role:'nova',in_progress:0,totals:{attempts:0,completed:0,known_input_tokens:0,known_output_tokens:0,known_cost_usd:'0',missing_cost_reports:0}}];
  await $('models-question-form').listeners.submit({preventDefault(){}});assert.equal(calls.findLast(call=>call.action==='ask').request.client_request_id,uncertainExplanation.client_request_id,'unknown role requests preserve their original identity');
  assert($('models-explanation').checked);assert($('models-explanation').disabled);assert(walk($('models-messages')).some(node=>node.innerHTML==='<p>First step retained</p>'));assert(walk($('models-messages')).some(node=>node.textContent.includes('已完成 1 / 2')));
  const roleTexts=walk($('models-messages')).map(node=>node.textContent);assert(roleTexts.includes('角色调用用量'));assert(roleTexts.includes('0.000450000 USD'));assert(roleTexts.includes('未调用'));assert(roleTexts.includes('—'));assert(roleTexts.includes('各角色共享本次说明的原预算；缺报和未定价部分保持未知。'));
  assert(!walk($('models-messages')).some(node=>['从这里新建对话','换模型继续','换模型重新提问'].includes(node.textContent)),'finite explanations cannot silently become recurring or cross-role branches');
  $('models-new-chat').listeners.click();assert(!$('models-explanation').checked);assert.equal($('models-max-turns').value,'');
  $('models-explanation').checked=true;$('models-explanation').listeners.change();const pairReads=calls.length;
  $('models-explanation-pair').value='lyra,nova';$('models-explanation-pair').listeners.change();assert.equal(calls.length,pairReads);assert.match($('models-conversation-note').textContent,/Lyra.*本人已记录用量.*Nova/);assert(!$('models-explanation-pair-field').hidden);
  $('models-connection').value='model';$('models-question').value='Explain my use and quota';unknownAsk=true;await $('models-question-form').listeners.submit({preventDefault(){}});const usagePair=calls.findLast(call=>call.action==='ask').request;assert.deepEqual(JSON.parse(JSON.stringify(usagePair.role_dialogue.roles)),['lyra','nova']);
  $('models-explanation-pair').value='vega,lyra';$('models-explanation-pair').listeners.change();await $('models-question-form').listeners.submit({preventDefault(){}});const hardwarePair=calls.findLast(call=>call.action==='ask').request;assert.notEqual(hardwarePair.client_request_id,usagePair.client_request_id,'editing the accepted role pair cannot reuse an uncertain request identity');assert.deepEqual(JSON.parse(JSON.stringify(hardwarePair.role_dialogue.roles)),['vega','lyra']);
  explanationResult={state:'interrupted',answer:'',answer_html:'',error_code:'timeout',role_dialogue:{settings:{kind:'resource_explanation',max_invocations:6,timeout_seconds:180,roles:['vega','lyra']},responses:[{role:'vega',answer:'Hardware step retained'}]},role_explanations:[{role:'vega',answer_html:'<p>Hardware step retained</p>'}]};unknownAsk=false;
  explanationResult.role_usage=[{role:'vega',in_progress:0,totals:{attempts:1,completed:1,known_input_tokens:100,known_output_tokens:20,known_cost_usd:'0',missing_cost_reports:1}},{role:'lyra',in_progress:1,totals:{attempts:1,completed:0,known_input_tokens:0,known_output_tokens:0,missing_input_reports:1,missing_output_reports:1,known_cost_usd:'0',missing_cost_reports:1}}];
  await $('models-question-form').listeners.submit({preventDefault(){}});assert.equal(calls.findLast(call=>call.action==='ask').request.client_request_id,hardwarePair.client_request_id);assert.equal($('models-explanation-pair').value,'vega,lyra');assert($('models-explanation-pair').disabled);assert(walk($('models-messages')).some(node=>node.textContent.includes('Vega → Lyra')),'saved progress restores the accepted pair');
  const missingRoleTexts=walk($('models-messages')).map(node=>node.textContent);assert(missingRoleTexts.includes('0 USD · 总费用未知'));assert(missingRoleTexts.includes('结果未确认 · 1 次'));assert(missingRoleTexts.includes('0 · 1 次缺报'));
  $('models-new-chat').listeners.click();assert.equal($('models-explanation-pair').value,'vega,nova');assert($('models-explanation-pair-field').hidden);
  $('models-explanation').checked=true;$('models-explanation').listeners.change();
  const beforeTrio=calls.length;
  $('models-explanation-pair').value='vega,lyra,nova';$('models-explanation-pair').listeners.change();
  assert.equal(calls.length,beforeTrio,'selecting three roles must not start a model request');
  assert.match($('models-conversation-note').textContent,/Vega.*Lyra.*Nova.*最多 6 次/);
  assert.match($('models-conversation-note').textContent,/三步说明/);
  $('models-connection').value='model';$('models-question').value='Explain hardware, personal use and booking';unknownAsk=true;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  const trioAsk=calls.findLast(call=>call.action==='ask').request;
  assert.deepEqual(JSON.parse(JSON.stringify(trioAsk.role_dialogue)),{roles:['vega','lyra','nova']});
  assert.equal(trioAsk.dialogue_limits.max_turns,1);
  explanationResult={state:'interrupted',answer:'',answer_html:'',error_code:'MODEL_DIALOGUE_TOKEN_LIMIT',
    role_dialogue:{settings:{kind:'resource_explanation',max_invocations:6,timeout_seconds:180,roles:['vega','lyra','nova']},
      responses:[{role:'vega',answer:'Hardware retained'},{role:'lyra',answer:'Personal use retained'}]},
    role_explanations:[{role:'vega',answer_html:'<p>Hardware retained</p>'},{role:'lyra',answer_html:'<p>Personal use retained</p>'}],
    role_usage:['vega','lyra','nova'].map((role,index)=>({role,in_progress:0,totals:{attempts:index<2?1:0,completed:index<2?1:0,known_input_tokens:index<2?100:0,known_output_tokens:index<2?20:0,known_cost_usd:'0',missing_cost_reports:0}}))};
  unknownAsk=false;
  await $('models-question-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.findLast(call=>call.action==='ask').request.client_request_id,trioAsk.client_request_id);
  assert.equal($('models-explanation-pair').value,'vega,lyra,nova');assert($('models-explanation-pair').disabled);
  const trioNodes=walk($('models-messages'));
  assert(trioNodes.some(node=>node.textContent.includes('已完成 2 / 3 个角色')));
  assert(trioNodes.some(node=>node.innerHTML==='<p>Personal use retained</p>'));
  assert(trioNodes.some(node=>node.tagName==='td' && node.textContent==='Nova'),'all three role usage rows must remain visible');
  assert(trioNodes.some(node=>node.textContent==='各角色共享本次说明的原预算；缺报和未定价部分保持未知。'));
  $('models-new-chat').listeners.click();assert.equal($('models-explanation-pair').value,'vega,nova');
  explanationResult=null;Object.assign(run,retainedRun);delete run.role_dialogue;delete run.role_explanations;delete run.role_usage;summary=retainedSummary;
  restricted=true;canContinue=false;Object.assign(run,{state:'completed',purpose:'lyra',source_access:'restricted',answer:'Private statistics must not render',answer_html:'<p>Private statistics must not render</p>',evidence:[{tool:'lyra.reports.weekly.node',facts:{private:'Hidden source'}},{tool:'lyra.reports.daily.node',facts:{private:'Hidden daily source'}},{tool:'lyra.reports.weekly.combined.node',facts:{private:'Hidden combined source'}}]});
  await surface.open();assert.match($('models-conversation-note').textContent,/当前权限不足/);assert($('models-send').disabled);
  assert(!walk($('models-messages')).some(node=>(node.textContent || '').includes('Private statistics') || (node.innerHTML || '').includes('Private statistics')));
  assert(!walk($('models-messages')).some(node=>['从这里新建对话','换模型继续'].includes(node.textContent)));assert(!walk($('models-messages')).some(node=>node.className==='model-sources'));
  $('models-new-chat').listeners.click();assert(!/当前权限不足/.test($('models-conversation-note').textContent));
  restricted=false;Object.assign(run,retainedRun);delete run.source_access;delete run.answer_html;delete run.evidence;
  summary={...summary,ending:undefined};canContinue=true;expireOnAsk=false;await surface.open();
  $('models-end').listeners.click();delayedClose=true;const pending=$('models-end-confirm').listeners.click();await settle();
  session.epoch++;session.session=null;surface.clear();delayedClose({...summary,ending:{reason:'owner_ended'}});await pending;
  assert.equal($('models-messages').children.length,0);assert(!$('models-end-dialog').open);assert.equal($('models-message').textContent,'');
}
console.log('Dialogue lifecycle: bounded status recovery without resubmission, late reads, live search, local cancellation, versioned ending, retained branching, optional question/token/cost limits, zero unlimited, confirmed model-switch branches, confirmed-failure draft retry, expiry draft preservation and stale-login cleanup passed');
