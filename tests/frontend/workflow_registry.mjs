import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
import {randomUUID} from 'node:crypto';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.checked=false;this.classList={toggle(){}};}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;}
  addEventListener(event,callback){this.listeners[event]=callback;}
  setAttribute(){}
  click(){this.listeners.click?.();}
  showModal(){this.open=true;}
  close(){this.open=false;}
  remove(){}
}
const settle=async()=>{for(let n=0;n<4;n++)await new Promise(setImmediate);};
const copy=value=>JSON.parse(JSON.stringify(value));
// Use the exact server templates, including their explicit default budgets.
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(value=>[value[1],new Element()]));
  const downloads=[],urls=[],revoked=[];
  const $=id=>elements.get(id),window={},document={body:{append:element=>downloads.push(element)},createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[...elements.entries()].filter(([id])=>id.startsWith('extensions-')).map(([,item])=>item)};
  vm.runInNewContext(layout.workbench,{window,document,TextEncoder,TextDecoder,Blob,URL:{createObjectURL:blob=>{urls.push(blob);return 'blob:fixture-'+urls.length;},revokeObjectURL:url=>revoked.push(url)},setTimeout:callback=>callback(),structuredClone,crypto:{randomUUID}});
  const session={epoch:1,session:{workflow_management_available:false,actor:{role:'member'}}};
  let response={workflows:[],builtins:layout.workflow_manifests,approved_capabilities:['vega.hardware.general','lyra.usage.mine','lyra.reports.daily.mine','lyra.reports.weekly.mine','nova.reservations.mine','nova.reminders.create_preview','nova.reservations.choices','nova.reservations.create_preview','nova.quota.mine','nova.reminders.mine','nova.reminders.cancel_preview','nova.reminders.replace_preview']},historyResponse={entries:[],next_before_revision:null},defer=null;
  const calls=[],intents=[];let checkResult=null,checkDefer=null,trialResult=null,trialDefer=null;
  const surface=window.ARISWorkflowRegistry({$,request:async(...args)=>{calls.push(args);if(args[1].intent==='read_workflow_validation')return checkDefer?new Promise(resolve=>{checkDefer=resolve;}):copy(checkResult);if(args[1].intent==='read_workflow_trial')return trialDefer?new Promise(resolve=>{trialDefer=resolve;}):copy(trialResult);return defer?new Promise(resolve=>{defer=resolve;}):copy(args[1].intent==='read_workflow_history'?historyResponse:response);},begin:(...args)=>intents.push(args),session:()=>session,held:()=>false,onSaved:()=>{}});
  surface.open();await settle();assert.equal(calls.length,0,'members do not load administrator configuration');
  session.session.workflow_management_available=true;session.session.actor.role='admin';
  defer=true;
  const initial=surface.open();await settle();
  assert(!$('extensions-catalog').hidden && $('extensions-installed').hidden);
  assert(!$('extensions-search').disabled && $('extensions-new').disabled && $('extensions-import').disabled);
  assert($('extensions-empty').hidden);
  $('extensions-search').value='周报';$('extensions-search').listeners.input();
  defer(copy(response));defer=null;await initial;
  assert.equal($('extensions-search').value,'周报');
  assert($('extensions-builtins').children.length>0 && $('extensions-builtins').children.length<layout.workflow_manifests.length);
  $('extensions-search').value='';$('extensions-search').listeners.input();
  assert($('extensions-editor').hidden);
  assert(!$('extensions-catalog').hidden);
  const catalog=$('extensions-builtins'),search=$('extensions-search');
  const staleButton=catalog.children[0];
  assert.equal(catalog.children.length,layout.workflow_manifests.length);
  search.value='nothing-found';search.listeners.input();assert.equal(catalog.children.length,0);assert(!$('extensions-empty').hidden);
  search.value='周报';search.listeners.input();assert(catalog.children.length);assert($('extensions-empty').hidden);
  search.value='';search.listeners.input();
  for(const [i,button] of catalog.children.entries()){
    const source=layout.workflow_manifests[i];
    button.click();
    assert(!$('extensions-editor').hidden);
    assert($('extensions-catalog').hidden);
    assert(!$('extensions-enabled').checked);
    const draft=JSON.parse($('extensions-json').value);
    assert.equal(draft.plugin_id,'plugin.custom.'+source.plugin_id.split('.').at(-1));
    assert.deepEqual(draft,{...source,plugin_id:draft.plugin_id,provided_tools:[draft.plugin_id+'.run']});
    $('extensions-browse').click();
    assert(!$('extensions-catalog').hidden);
    assert(!$('extensions-resume').hidden);
    $('extensions-resume').click();
    assert.deepEqual(JSON.parse($('extensions-json').value),draft);
    $('extensions-browse').click();
  }
  assert.equal(intents.length,0);
  assert($('extensions-installed').hidden);
  $('extensions-resume').click();
  $('extensions-name').value='Keep this';
  $('extensions-form').listeners.input();
  $('extensions-browse').click();catalog.children[0].click();
  const warning=$('extensions-discard');
  assert(warning.open);assert.equal($('extensions-name').value,'Keep this');
  $('extensions-keep').click();assert(!warning.open);
  $('extensions-resume').click();assert.equal($('extensions-name').value,'Keep this');
  $('extensions-refresh').click();assert(warning.open);warning.listeners.cancel();
  assert.equal(calls.length,1);
  $('extensions-new').click();assert(warning.open);$('extensions-replace').click();
  assert(!warning.open);assert.equal($('extensions-name').value,'');
  $('extensions-new').click();
  assert.equal(calls.length,1);assert(!$('extensions-builder').hidden);assert($('extensions-json').disabled);
  $('extensions-name').value='Team resource overview';$('extensions-id').value='plugin.fixture.overview';$('extensions-version').value='1.0.0';$('extensions-description').value='Only the current member’s authorized resources';
  for(const id of ['hardware','usage','reservations'])$('extensions-query-'+id).checked=true;
  $('extensions-form').listeners.submit({preventDefault(){}});
  assert.equal(intents.length,1);assert.equal(calls.length,1,'review is local and submits no command');
  assert.equal(intents[0][0],'plugin.save_read_workflow');
  const created=JSON.parse(intents[0][1].manifest_json);
  assert.deepEqual(created.steps.map(value=>value.id),['hardware','usage','reservations']);
  assert.equal(created.max_calls,3);assert.deepEqual(created.parameters.map(value=>value.name),['node_id','period']);
  assert.equal(intents[0][1].expected_revision,0);assert.deepEqual(copy(intents[0][1].approved_permissions),created.permissions);
  assert(intents[0][4].lines.some(line=>line.includes('按本人权限')));
  assert(!intents[0][4].lines.some(line=>/^(新增能力|不再申请的能力)：/.test(line)),'a new installation has no old capability set');
  checkResult={kind:'declaration_check',valid:true,issues:[],summary:{plugin_id:created.plugin_id,name:created.name,version:created.version,fingerprint:'f'.repeat(64),permissions:created.permissions,steps:3,parameters:2,max_calls:3,timeout_seconds:8}};
  $('extensions-validate').listeners.click();await settle();assert(!$('extensions-check-result').hidden);assert($('extensions-check-result').children.some(item=>item.textContent==='结构检查通过。'));assert.equal(intents.length,1,'checking never submits a command');assert.deepEqual(JSON.parse(calls.at(-1)[1].request.manifest_json),created);
  checkResult={kind:'declaration_check',valid:false,issues:[{field:'version',message:'Check the version format'}],summary:null};$('extensions-validate').listeners.click();await settle();assert($('extensions-check-result').children.some(item=>item.tagName==='ul'));assert.equal(intents.length,1);
  checkDefer=true;$('extensions-validate').listeners.click();await settle();assert($('extensions-validate').disabled);assert(!$('extensions-name').disabled,'editing remains available during optional checking');$('extensions-description').value='Changed while checking';$('extensions-form').listeners.input();checkDefer({kind:'declaration_check',valid:true,issues:[],summary:{fingerprint:'f'.repeat(64),permissions:created.permissions}});await settle();assert($('extensions-check-result').hidden,'an old check cannot approve a changed draft');checkDefer=null;$('extensions-description').value=created.description;
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();
  assert.deepEqual(JSON.parse($('extensions-json').value),created);assert($('extensions-name').disabled);assert(!$('extensions-json').disabled);
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-mode').value,'form');assert.equal($('extensions-id').value,created.plugin_id);
  const advanced=copy(created);advanced.steps[1].depends_on=['hardware'];advanced.timeout_seconds=3;
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();$('extensions-json').value=JSON.stringify(advanced,null,2);
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();
  assert.equal($('extensions-mode').value,'form');assert($('extensions-dep-usage-hardware').checked);assert.equal($('extensions-timeout').value,'3');
  $('extensions-form').listeners.submit({preventDefault(){}});assert.deepEqual(JSON.parse(intents[1][1].manifest_json),advanced);
  assert(intents[1][4].lines.some(line=>line.includes('本人用量 等待 GPU 状态')));assert(intents[1][4].lines.some(line=>line.includes('3 秒')));
  const defaultInput=name=>$('extensions-defaults').children.flatMap(label=>label.children).find(input=>input.id==='extensions-default-'+name);
  $('extensions-max-calls').value='6';$('extensions-max-fact-bytes').value='4096';defaultInput('node_id').value='node-a';defaultInput('period').value='week';
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();const composed=JSON.parse($('extensions-json').value);
  assert.equal(composed.max_calls,6);assert.equal(composed.max_fact_bytes,4096);assert.equal(composed.parameters[0].default,'node-a');assert.equal(composed.parameters[1].default,'week');
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-mode').value,'form');assert.equal(defaultInput('period').value,'week');
  const beforeInvalid=intents.length;
  $('extensions-dep-hardware-usage').checked=true;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,beforeInvalid);assert($('extensions-message').textContent.includes('循环'));$('extensions-dep-hardware-usage').checked=false;
  for(const [name,input] of [['max-calls','2'],['timeout','9'],['max-fact-bytes','1.5']]){const prior=$('extensions-'+name).value;$('extensions-'+name).value=input;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,beforeInvalid);$('extensions-'+name).value=prior;}
  const unsupported=copy(composed);unsupported.steps[0].arguments.extra={source:'constant',value:'preserve me'};
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();$('extensions-json').value=JSON.stringify(unsupported,null,2);const exact=$('extensions-json').value;
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-mode').value,'json');assert.equal($('extensions-json').value,exact,'unsupported settings are never dropped');assert($('extensions-message').textContent.includes('高级设置'));
  response.workflows=[{manifest:created,revision:4,state:'enabled'}];surface.open();await settle();
  $('extensions-list').children[0].listeners.click();assert.equal($('extensions-mode').value,'form');
  $('extensions-version').value='1.1.0';$('extensions-query-hardware').checked=false;$('extensions-query-usage').checked=false;
  $('extensions-form').listeners.submit({preventDefault(){}});
  assert.equal(intents[2][1].expected_revision,4);
  const onlyReservations=JSON.parse(intents[2][1].manifest_json);
  assert.equal(onlyReservations.version,'1.1.0');assert.equal(onlyReservations.max_calls,1);assert.deepEqual(onlyReservations.parameters,[]);
  assert(intents[2][4].lines.includes('不再申请的能力：GPU 状态 · 我的用量'));
  assert(!intents[2][4].lines.some(line=>line.startsWith('新增能力：')));
  $('extensions-query-reservations').checked=false;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,3,'empty query selections are rejected locally');
  response.workflows=[{manifest:advanced,revision:5,state:'enabled'}];surface.open();await settle();$('extensions-list').children[0].listeners.click();assert.equal($('extensions-mode').value,'form');$('extensions-mode').value='json';$('extensions-mode').listeners.change();assert.deepEqual(JSON.parse($('extensions-json').value),advanced);
  for(const [kind,changes] of [['quota',{node_id:'node-a'}],['reminders',{}],['saved_day',{node_id:'node-a'}],['saved_week',{node_id:'node-a'}],['reminder',{text:'Check experiment',minutes:'30'}],['recurring_reminder',{frequency:'weekly',timezone:'UTC',text:'Weekly experiment'}],['reminder_delay',{minutes:'30'}],['reminder_cancel',{}],['conference',{conference:'Lab workshop',deadline_timezone:'Asia/Shanghai',days_before:'3'}],['conference_bundle',{conference:'Lab workshop',deadline_timezone:'UTC',days_before:'7'}],['booking',{purpose:'Lab training',timezone:'UTC'}]]){
    $('extensions-new').listeners.click();$('extensions-kind').value=kind;$('extensions-kind').listeners.change();
    assert($('extensions-query-fields').hidden);assert.equal($('extensions-defaults').hidden,['reminders','reminder_cancel'].includes(kind));
    $('extensions-name').value='Fixture '+kind;$('extensions-id').value='plugin.fixture.'+kind;$('extensions-version').value='1.0.0';$('extensions-description').value='Member confirms the original preview';
    for(const [name,value] of Object.entries(changes)){assert(defaultInput(name),name+' has an editable default');defaultInput(name).value=value;}
    assert(!defaultInput('gpu_uuid'));assert(!defaultInput('start'));assert(!defaultInput('end'));assert(!defaultInput('deadline'),'concrete devices and dates are never preset');assert(!defaultInput('reminder_id'),'members always select their own current target');
    assert(!defaultInput('day') && !defaultInput('week'),'saved report dates are chosen when used');
    if(kind.startsWith('saved_')){const before=calls.length;$('extensions-try').listeners.click();assert(!$('extensions-trial').hidden);const period=kind==='saved_day'?'day':'week',input=$('extensions-trial-parameters').children.flatMap(label=>label.children).find(input=>input.id==='extensions-trial-param-'+period);assert.equal(input.type,'date');assert.equal(input.value,'');assert.equal(calls.length,before);input.value='2026-02-30';await $('extensions-trial-run').listeners.click();assert.match($('extensions-trial-status').textContent,/有效日期/);assert.equal(calls.length,before);if(period==='week'){input.value='2026-11-17';await $('extensions-trial-run').listeners.click();assert.match($('extensions-trial-status').textContent,/周一/);assert.equal(calls.length,before);}assert.equal(window.ARISWorkflowDateError({parameters:[{name:'day',title:'Day',input_type:'date'}]},{day:'2024-02-29'}),'');$('extensions-trial-close').listeners.click();}
    const before=intents.length;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,before+1);assert.equal(intents.at(-1)[1].expected_revision,0);
    const action=JSON.parse(intents.at(-1)[1].manifest_json);
    for(const [name,value] of Object.entries(changes))assert.equal(action.parameters.find(param=>param.name===name).default,value);
    assert(intents.at(-1)[4].lines.some(line=>line.includes(['quota','reminders','saved_day','saved_week'].includes(kind)?'只执行声明的只读查询':'另行核对确认')));
    $('extensions-mode').value='json';$('extensions-mode').listeners.change();assert.deepEqual(JSON.parse($('extensions-json').value),action);
    $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-kind').value,kind);assert.equal($('extensions-mode').value,'form');
    const strict=copy(action);strict.timeout_seconds=2;
    $('extensions-mode').value='json';$('extensions-mode').listeners.change();$('extensions-json').value=JSON.stringify(strict);
    $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-mode').value,'json');assert.deepEqual(JSON.parse($('extensions-json').value),strict);
    $('extensions-new').listeners.click();$('extensions-kind').value=kind;$('extensions-kind').listeners.change();$('extensions-template').listeners.click();assert.equal($('extensions-kind').value,kind);assert.equal($('extensions-id').value,'plugin.custom.'+kind);
  }
  const copySource=copy(advanced);copySource.steps[0].arguments.extra={source:'constant',value:'Preserve custom settings'};
  response.workflows=[{manifest:copySource,revision:7,state:'enabled'}];surface.open();await settle();$('extensions-list').children[0].listeners.click();assert.equal($('extensions-mode').value,'json');
  const sourceBefore=JSON.stringify(response.workflows),beforeDuplicateCalls=calls.length,beforeDuplicateIntents=intents.length;
  $('extensions-json').value='{invalid';$('extensions-copy').listeners.click();assert.equal($('extensions-json').value,'{invalid');assert.equal(JSON.stringify(response.workflows),sourceBefore);
  const editedCopy=copy(copySource);editedCopy.parameters[0].default='node-b';$('extensions-json').value=JSON.stringify(editedCopy);
  $('extensions-copy').listeners.click();assert.equal(calls.length,beforeDuplicateCalls);assert.equal(intents.length,beforeDuplicateIntents);
  const duplicate=JSON.parse($('extensions-json').value);assert.match(duplicate.plugin_id,/^plugin\.[a-z][a-z0-9_.-]{0,79}$/);assert.notEqual(duplicate.plugin_id,editedCopy.plugin_id);
  assert.deepEqual(duplicate.provided_tools,[duplicate.plugin_id+'.run']);assert.equal(duplicate.version,'1.0.0');assert(duplicate.name.endsWith('（副本）'));
  for(const key of Object.keys(editedCopy).filter(key=>!['plugin_id','provided_tools','version','name'].includes(key)))assert.deepEqual(duplicate[key],editedCopy[key],key+' is preserved');
  assert.equal($('extensions-mode').value,'json');assert(!$('extensions-enabled').checked);assert($('extensions-copy').hidden);assert($('extensions-history').hidden);
  $('extensions-form').listeners.submit({preventDefault(){}});const copiedIntent=intents.at(-1);assert.equal(copiedIntent[1].expected_revision,0);assert.equal(copiedIntent[1].enabled,false);
  assert.equal(JSON.stringify(response.workflows),sourceBefore,'preparing a copy never updates the source');
  response.workflows.push({manifest:duplicate,revision:1,state:'disabled'});await copiedIntent[4].onSaved();assert($('extensions-current').textContent.includes(duplicate.plugin_id));assert($('extensions-current').textContent.includes('修订 1'));
  assert.deepEqual(response.workflows[0].manifest,copySource);assert.equal(response.workflows[0].revision,7);
  const past={manifest:advanced,revision:1,state:'enabled',fingerprint:'a'.repeat(64),updated_at:'2026-12-01T00:00:00Z'};
  response.workflows=[{...copy(past),manifest:{...copy(advanced),version:'2.9999.9999'},revision:4,fingerprint:'c'.repeat(64)}];
  historyResponse={entries:[{workflow:past}],next_before_revision:null};
  surface.open();await settle();$('extensions-list').children[0].listeners.click();$('extensions-history').open=true;$('extensions-history').listeners.toggle();await settle();
  const restoreButton=$('extensions-history-content').children[0].children.find(item=>item.tagName==='button');
  const beforeRestore=intents.length,readsBeforeRestore=calls.length;
  restoreButton.listeners.click();assert.equal(intents.length,beforeRestore+1);assert.equal(calls.length,readsBeforeRestore,'historical review opens locally');
  const restoration=intents.at(-1);assert.equal(restoration[0],'plugin.restore_read_workflow');
  assert.equal(restoration[1].version,'3.0.0');assert.equal(restoration[1].source_revision,1);assert.equal(restoration[1].expected_revision,4);assert.equal(restoration[1].source_fingerprint,past.fingerprint);assert.equal(restoration[1].enabled,true);assert.deepEqual(copy(restoration[1].approved_permissions),advanced.permissions);
  assert(restoration[4].lines.some(line=>line.includes('依赖')));assert(restoration[4].lines.some(line=>line.includes('预算')));assert(restoration[4].lines.some(line=>line.includes('历史记录保留')));
  assert(restoration[4].lines.includes('能力范围与当前版本相同。'));
  assert(restoration[4].lines.some(line=>line.includes('定时查询不会自动换版')));
  for(const id of ['extensions-disable','extensions-remove']){
    $(id).listeners.click();
    assert(intents.at(-1)[4].lines.some(line=>line.includes('定时查询将无法继续')));
  }
  response.workflows=[{...copy(past),manifest:{...copy(advanced),version:'3.0.0'},revision:5,state:'disabled',fingerprint:'d'.repeat(64)}];await restoration[4].onSaved();assert($('extensions-current').textContent.includes('修订 5'));
  response.workflows[0].manifest.version='9999.9999.9999';surface.open();await settle();$('extensions-history').open=true;$('extensions-history').listeners.toggle();await settle();
  const exhausted=$('extensions-history-content').children[0].children.find(item=>item.tagName==='button'),beforeExhausted=intents.length;exhausted.listeners.click();assert.equal(intents.length,beforeExhausted);assert($('extensions-message').textContent.includes('上限'));
  surface.clear();session.epoch++;session.session.actor.role='member';restoreButton.listeners.click();assert.equal(intents.length,beforeExhausted,'a stale administrator button cannot restore after sign-out');
  $('extensions-copy').listeners.click();assert.equal(intents.length,beforeExhausted,'copying cannot restore an old administrator draft');assert.equal($('extensions-json').value,'');
  session.session.actor.role='admin';session.epoch++;
  defer=true;surface.open();await settle();surface.clear();session.epoch++;session.session.actor.role='member';defer(copy(response));await settle();
  staleButton.click();assert($('extensions-catalog').hidden);assert.equal(catalog.children.length,0);assert($('extensions-editor').hidden);assert.equal($('extensions-list').children.length,0);assert.equal($('extensions-name').value,'','late reads cannot restore an old administrator draft');
  defer=null;session.session.actor.role='admin';session.epoch++;response.workflows=[];surface.open();await settle();$('extensions-new').click();
  $('extensions-mode').value='json';$('extensions-json').value=JSON.stringify(created);const trialRaw=$('extensions-json').value;
  const beforeTrialCalls=calls.length,beforeTrialIntents=intents.length;
  $('extensions-try').listeners.click();assert(!$('extensions-trial').hidden);assert.equal(calls.length,beforeTrialCalls,'opening the parameter form does not query');
  $('extensions-trial-close').listeners.click();assert($('extensions-trial').hidden);assert.equal(calls.length,beforeTrialCalls);
  $('extensions-try').listeners.click();
  const trialParam=name=>$('extensions-trial-parameters').children.map(label=>label.children.at(-1)).find(input=>input.id==='extensions-trial-param-'+name);
  trialParam('node_id').value='node-a';trialParam('period').value='week';
  trialResult={kind:'declaration_trial',result:{plugin_id:created.plugin_id,version:created.version,fingerprint:'a'.repeat(64),state:'partial',read_at:'2026-12-01T12:00:00Z',tasks:[{task_id:'hardware',tool:'vega.hardware.general',state:'available'},{task_id:'usage',tool:'lyra.usage.mine',state:'unavailable'}]}};
  $('extensions-trial-run').listeners.click();await settle();
  assert.equal(calls.at(-1)[1].intent,'read_workflow_trial');assert.equal(calls.at(-1)[1].request.manifest_json,trialRaw);assert.deepEqual(copy(calls.at(-1)[1].request.parameters),{node_id:'node-a',period:'week'});
  assert.equal(intents.length,beforeTrialIntents,'trials never request Core commands');assert.equal($('extensions-json').value,trialRaw);assert.equal($('extensions-trial-results').children.length,2);assert($('extensions-trial-status').textContent.includes('部分查询'));assert($('extensions-trial-status').textContent.includes('未保存'));
  trialParam('period').value='today';trialParam('period').listeners.input();assert.equal($('extensions-trial-results').children.length,0);
  trialDefer=true;$('extensions-trial-run').listeners.click();await settle();assert($('extensions-refresh').disabled);assert(!$('extensions-trial-close').disabled);
  $('extensions-trial-close').listeners.click();trialDefer(copy(trialResult));trialDefer=null;await settle();assert($('extensions-trial').hidden);assert.equal($('extensions-trial-results').children.length,0,'closed trials discard late private facts');
  $('extensions-try').listeners.click();trialParam('node_id').value='node-a';trialParam('period').value='week';trialDefer=true;$('extensions-trial-run').listeners.click();await settle();
  surface.clear();session.epoch++;session.session.actor.role='member';trialDefer(copy(trialResult));trialDefer=null;await settle();assert($('extensions-trial').hidden);assert.equal($('extensions-trial-results').children.length,0,'old administrator results cannot survive logout');
  $('extensions-try').listeners.click();assert($('extensions-trial').hidden);
  session.session.actor.role='admin';session.epoch++;surface.open();await settle();$('extensions-new').click();$('extensions-mode').value='json';$('extensions-json').value=JSON.stringify(layout.workflow_manifests.find(item=>item.plugin_id==='plugin.aris.quick_reminder'));
  const noPreviewReads=calls.length;$('extensions-try').listeners.click();assert($('extensions-trial').hidden);assert.equal(calls.length,noPreviewReads);assert($('extensions-message').textContent.includes('仅支持查询'));
  const portable=copy(advanced);portable.plugin_id='plugin.fixture.portable';portable.provided_tools=[portable.plugin_id+'.run'];portable.parameters[0].default='node-b';
  const portableRaw=JSON.stringify(portable),file=raw=>({size:new TextEncoder().encode(raw).length,arrayBuffer:async()=>new TextEncoder().encode(raw).buffer});
  const validPortable={kind:'declaration_check',valid:true,issues:[],summary:{plugin_id:portable.plugin_id,version:portable.version,fingerprint:'e'.repeat(64)}};
  checkResult=validPortable;const portableCommands=intents.length,sourceRegistration=JSON.stringify(response.workflows);
  $('extensions-import-file').files=[file(portableRaw)];$('extensions-import-file').listeners.change();await settle();
  assert.equal($('extensions-id').value,portable.plugin_id);assert(!$('extensions-enabled').checked);assert.equal($('extensions-import-file').value,'');
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();assert.deepEqual(JSON.parse($('extensions-json').value),portable);
  assert.equal(intents.length,portableCommands,'importing never installs or starts a workflow');assert.equal(JSON.stringify(response.workflows),sourceRegistration);
  $('extensions-export').listeners.click();await settle();assert.equal(downloads.length,1);assert.equal(downloads[0].download,'plugin.fixture.portable-1.0.0.json');assert.deepEqual(JSON.parse(await urls[0].text()),portable);assert.equal(revoked.length,1);
  const preserved=$('extensions-json').value,readsBeforeOversize=calls.length;
  $('extensions-import-file').files=[{size:16385,arrayBuffer:()=>{throw Error('oversized file must not be read');}}];$('extensions-import-file').listeners.change();await settle();assert.equal(calls.length,readsBeforeOversize);assert.equal($('extensions-json').value,preserved);
  $('extensions-import-file').files=[{size:2,arrayBuffer:async()=>new Uint8Array([255,254]).buffer}];$('extensions-import-file').listeners.change();await settle();assert.equal(calls.length,readsBeforeOversize);assert.equal($('extensions-json').value,preserved);
  checkResult={kind:'declaration_check',valid:false,issues:[{field:'manifest_json',message:'Invalid declaration'}],summary:null};
  $('extensions-import-file').files=[file('{"plugin_id":"a","plugin_id":"b"}')];$('extensions-import-file').listeners.change();await settle();assert.equal($('extensions-json').value,preserved);assert($('extensions-message').textContent.includes('未通过'));assert.equal(intents.length,portableCommands);
  checkDefer=true;$('extensions-import-file').files=[file(portableRaw)];$('extensions-import-file').listeners.change();await settle();assert($('extensions-name').disabled);assert($('extensions-new').disabled);assert($('extensions-import').disabled);
  surface.clear();session.epoch++;session.session.actor.role='member';checkDefer(copy(validPortable));checkDefer=null;await settle();assert.equal($('extensions-json').value,'');assert($('extensions-editor').hidden);assert.equal(downloads.length,1,'late imports cannot restore private drafts');
  $('extensions-export').listeners.click();await settle();assert.equal(downloads.length,1,'members cannot export administrator drafts');
  session.session.actor.role='admin';session.epoch++;surface.open();await settle();$('extensions-new').click();$('extensions-mode').value='json';$('extensions-json').value=portableRaw;checkDefer=true;$('extensions-export').listeners.click();await settle();$('extensions-panel').hidden=true;checkDefer(copy(validPortable));checkDefer=null;await settle();assert.equal(downloads.length,1,'leaving the page discards a late download');$('extensions-panel').hidden=false;
  checkResult=validPortable;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,portableCommands+1);assert.equal(intents.at(-1)[1].expected_revision,0);assert.equal(intents.at(-1)[0],'plugin.save_read_workflow');assert.equal(JSON.stringify(response.workflows),sourceRegistration);
  const conditional=copy(portable);conditional.compatible_sdk=2;conditional.entry='declarative_read_v2';conditional.steps[1].run_when='any_unavailable';
  $('extensions-mode').value='json';$('extensions-json').value=JSON.stringify(conditional);const conditionalRaw=$('extensions-json').value;
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-mode').value,'form');assert.equal($('extensions-when-usage').value,'any_unavailable');assert($('extensions-dep-usage-hardware').checked);
  const conditionalReads=calls.length;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(calls.length,conditionalReads,'conditional review is immediate and local');
  assert.deepEqual(JSON.parse(intents.at(-1)[1].manifest_json),conditional);assert(intents.at(-1)[4].lines.some(line=>line.includes('备用查询 usage') && line.includes('hardware') && line.includes('无权限')));
  const conditionalIntents=intents.length;$('extensions-dep-usage-hardware').checked=false;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,conditionalIntents);assert($('extensions-message').textContent.includes('前置查询'));$('extensions-dep-usage-hardware').checked=true;
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();assert.deepEqual(JSON.parse($('extensions-json').value),JSON.parse(conditionalRaw),'visual form preserves conditions, SDK and original parameters');
  $('extensions-export').listeners.click();await settle();assert.deepEqual(JSON.parse(await urls.at(-1).text()),conditional,'portable JSON retains the condition and SDK version');
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();$('extensions-when-usage').value='all_available';$('extensions-form').listeners.submit({preventDefault(){}});const unconditional=JSON.parse(intents.at(-1)[1].manifest_json);assert.equal(unconditional.compatible_sdk,1);assert.equal(unconditional.entry,'declarative_read_v1');assert(!Object.hasOwn(unconditional.steps[1],'run_when'));
  response.workflows=[{manifest:onlyReservations,revision:8,state:'enabled'}];surface.open();await settle();$('extensions-list').children[0].listeners.click();
  $('extensions-version').value='1.2.0';for(const id of ['hardware','usage','reservations'])$('extensions-query-'+id).checked=true;
  const readsBeforePermissionReview=calls.length;$('extensions-form').listeners.submit({preventDefault(){}});
  const expanded=intents.at(-1);assert.equal(calls.length,readsBeforePermissionReview,'capability changes are reviewed without a preparation request');
  assert(expanded[4].lines.includes('新增能力：GPU 状态 · 我的用量'));assert(!expanded[4].lines.some(line=>line.startsWith('不再申请的能力：')));
  assert.equal(expanded[1].expected_revision,8);assert.deepEqual(copy(expanded[1].approved_permissions),JSON.parse(expanded[1].manifest_json).permissions);
  assert.deepEqual(response.workflows[0].manifest,onlyReservations,'review never grants or saves the added capabilities');
  historyResponse={entries:[{workflow:past}],next_before_revision:null};$('extensions-history').open=true;$('extensions-history').listeners.toggle();await settle();
  $('extensions-history-content').children[0].children.find(item=>item.tagName==='button').listeners.click();
  assert(intents.at(-1)[4].lines.includes('新增能力：GPU 状态 · 我的用量'),'restoring an older broader version calls out the capabilities being reintroduced');
}
console.log('Workflow editor: server templates, local confirmation, explicit capability changes, exact advanced settings, versioned edits, member scope and stale-session cleanup passed');
