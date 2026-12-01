import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.checked=false;this.classList={toggle(){}};}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;}
  addEventListener(event,callback){this.listeners[event]=callback;}
  setAttribute(){}
}
const settle=async()=>{for(let n=0;n<4;n++)await new Promise(setImmediate);};
const copy=value=>JSON.parse(JSON.stringify(value));
// Use the exact server templates, including their explicit default budgets.
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(value=>[value[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[...elements.entries()].filter(([id])=>id.startsWith('extensions-')).map(([,item])=>item)};
  vm.runInNewContext(layout.workbench,{window,document,TextEncoder,structuredClone});
  const session={epoch:1,session:{workflow_management_available:false,actor:{role:'member'}}};
  let response={workflows:[],builtins:layout.workflow_manifests,approved_capabilities:['vega.hardware.general','lyra.usage.mine','nova.reservations.mine','nova.reminders.create_preview']},defer=null;
  const calls=[],intents=[];
  const surface=window.ARISWorkflowRegistry({$,request:async(...args)=>{calls.push(args);return defer?new Promise(resolve=>{defer=resolve;}):copy(response);},begin:(...args)=>intents.push(args),session:()=>session,held:()=>false,onSaved:()=>{}});
  surface.open();await settle();assert.equal(calls.length,0,'members do not load administrator configuration');
  session.session.workflow_management_available=true;session.session.actor.role='admin';surface.open();await settle();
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
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();
  assert.deepEqual(JSON.parse($('extensions-json').value),created);assert($('extensions-name').disabled);assert(!$('extensions-json').disabled);
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();assert.equal($('extensions-mode').value,'form');assert.equal($('extensions-id').value,created.plugin_id);
  const advanced=copy(created);advanced.steps[1].depends_on=['hardware'];advanced.timeout_seconds=3;
  $('extensions-mode').value='json';$('extensions-mode').listeners.change();$('extensions-json').value=JSON.stringify(advanced,null,2);
  const exact=$('extensions-json').value;
  $('extensions-mode').value='form';$('extensions-mode').listeners.change();
  assert.equal($('extensions-mode').value,'json');assert.equal($('extensions-json').value,exact,'unsupported settings are never dropped');
  assert($('extensions-message').textContent.includes('高级设置'));
  $('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents[1][1].manifest_json,exact);
  response.workflows=[{manifest:created,revision:4,state:'enabled'}];surface.open();await settle();
  $('extensions-list').children[0].listeners.click();assert.equal($('extensions-mode').value,'form');
  $('extensions-version').value='1.1.0';$('extensions-query-hardware').checked=false;$('extensions-query-usage').checked=false;
  $('extensions-form').listeners.submit({preventDefault(){}});
  assert.equal(intents[2][1].expected_revision,4);
  const onlyReservations=JSON.parse(intents[2][1].manifest_json);
  assert.equal(onlyReservations.version,'1.1.0');assert.equal(onlyReservations.max_calls,1);assert.deepEqual(onlyReservations.parameters,[]);
  $('extensions-query-reservations').checked=false;$('extensions-form').listeners.submit({preventDefault(){}});assert.equal(intents.length,3,'empty query selections are rejected locally');
  response.workflows=[{manifest:advanced,revision:5,state:'enabled'}];surface.open();await settle();$('extensions-list').children[0].listeners.click();assert.equal($('extensions-mode').value,'json');assert.deepEqual(JSON.parse($('extensions-json').value),advanced);
  defer=true;surface.open();await settle();surface.clear();session.epoch++;session.session.actor.role='member';defer(copy(response));await settle();
  assert($('extensions-editor').hidden);assert.equal($('extensions-list').children.length,0);assert.equal($('extensions-name').value,'','late reads cannot restore an old administrator draft');
}
console.log('Workflow editor: server templates, local confirmation, exact advanced settings, versioned edits, member scope and stale-session cleanup passed');
