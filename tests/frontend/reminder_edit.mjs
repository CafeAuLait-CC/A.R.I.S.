import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const layouts=JSON.parse(fs.readFileSync(0,'utf8'));
class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.hidden=false;this.disabled=false;this.value='';this.classList={toggle(){}};}
  append(...v){this.children.push(...v);}
  replaceChildren(...v){this.children=v;}
  setAttribute(){}
  addEventListener(name,callback){this.listeners[name]=callback;}
  showModal(){this.open=true;}
  close(){this.open=false;this.listeners.close?.();}
  focus(){this.focused=true;}
  reset(){}
}
const settle=async()=>{for(let i=0;i<5;i++)await new Promise(setImmediate);};
const localDateInput=value=>{const date=new Date(value);return new Date(date.getTime()-date.getTimezoneOffset()*60000).toISOString().slice(0,19);};
const walk=(item,label)=>item.children.flatMap(child=>child instanceof Element?[child,...walk(child,label)]:[]).filter(child=>child.tagName==='button' && child.textContent===label);
for(const layout of layouts){
  const elements=new Map([...layout.html.matchAll(/\bid="([^"]+)"/g)].map(v=>[v[1],new Element()]));
  const $=id=>elements.get(id),window={},document={createElement:tag=>new Element(tag),getElementById:()=>null,querySelectorAll:()=>[]};
  vm.runInNewContext(layout.workbench,{window,document,Date,Intl,structuredClone,crypto:{randomUUID:()=> '00000000-0000-4000-8000-000000000002'}});
  $('reminder-form').reset=()=>{for(const id of ['reminder-due','reminder-repeat','reminder-until','reminder-text'])$(id).value='';};
  const session={epoch:1,session:{reminders_available:true}};
  const original={id:'00000000-0000-4000-8000-000000000001',version:7,text:'Original text',due_at:new Date(Date.now()+600000).toISOString(),state:'scheduled',repeat:{series_version:11,rule:{frequency:'weekly',timezone:'Pacific/Auckland',until:null},skipped:0}};
  const response=()=>({page:{reminders:[structuredClone(original)],next_cursor:null,read_at:new Date().toISOString()},delivery_state:'running'});
  {
    const quick=window.ARISPersonalReminders({$,request:async()=>response(),begin:()=>assert.fail('no writes'),session:()=>session,held:()=>false});
    await quick.fromShortcut({...original,version:6});
    assert.match($('reminder-status').textContent,/重新选择/);
    assert.equal($('reminder-text').value,'');
    $('reminders-dialog').close();
    await quick.fromShortcut(original);
    assert.equal($('reminder-text').value,original.text);
    assert.equal($('reminder-repeat').value,'weekly');
    $('reminders-dialog').close();
  }
  const calls=[],intents=[];let delayed=null;
  const surface=window.ARISPersonalReminders({$,request:async(...args)=>{calls.push(args);return delayed?new Promise(resolve=>{delayed=resolve;}):response();},begin:(...args)=>intents.push(args),session:()=>session,held:()=>false,localDateInput});
  surface.configure(true);$('open-reminders').listeners.click();await settle();
  assert.equal(calls.length,1);
  assert($('reminder-text').focused);
  assert.equal($('reminder-due').step,'60');
  assert(layout.html.indexOf('id="reminder-text"')<layout.html.indexOf('id="reminder-due"'));
  const plan=(date,rule='daily',until='')=>window.arisRecurrencePreview('America/New_York',new Date(date),rule,until).label;
  assert.match(plan('2030-03-09T07:30:00Z'),/03\/09.*03\/11.*03\/12.*02:30/);
  assert.match(plan('2030-11-02T05:30:00Z'),/11\/02.*11\/03.*11\/04.*01:30/);
  assert.match(plan('2030-11-02T05:30:00Z','weekly','2030-11-08'),/仅执行一次/);
  $('reminder-repeat').value='weekdays';$('reminder-due').value='2030-03-09T13:13';
  $('reminder-repeat').listeners.change();assert(!$('reminder-next-weekday').hidden);
  $('reminder-next-weekday').listeners.click();assert.equal($('reminder-due').value,'2030-03-11T13:13:00');
  assert($('reminder-next-weekday').hidden);
  $('reminder-repeat').value='';$('reminder-repeat').listeners.change();assert($('reminder-preview').hidden);
  walk($('reminder-list'),'修改')[0].listeners.click();
  assert.equal($('reminder-due').step,'1');
  assert.equal($('reminder-text').value,'Original text');
  assert($('reminder-timezone').textContent.includes('Pacific/Auckland'));
  $('cancel-reminder-edit').listeners.click();assert.equal(calls.length,1);assert.equal(intents.length,0);assert($('cancel-reminder-edit').hidden);
  walk($('reminder-list'),'修改')[0].listeners.click();
  $('reminder-text').value='Updated text';$('reminder-form').listeners.submit({preventDefault(){}});
  assert.equal(calls.length,1,'review is local and does not submit a command');
  const [command,parameters,,,preview]=intents.at(-1);
  assert.equal(command,'reminder.replace_own');
  assert.deepEqual(JSON.parse(JSON.stringify(parameters.previous)),{id:original.id,expected_version:7,expected_series_version:11});
  assert.notEqual(parameters.replacement.id,original.id);
  assert.equal(parameters.replacement.repeat.timezone,'Pacific/Auckland','editing preserves the original calendar zone');
  assert.equal(parameters.replacement.text,'Updated text');
  assert.equal(Date.parse(parameters.replacement.due_at),Date.parse(original.due_at));
  assert(preview.lines.some(line=>line.includes('本组之后')),'the full recurring scope must be visible before confirmation');
  await preview.onSaved();assert($('cancel-reminder-edit').hidden);assert.equal($('reminder-text').value,'');
  walk($('reminder-list'),'修改')[0].listeners.click();
  walk($('reminder-list'),'停止重复')[0].listeners.click();
  assert.equal(intents.at(-1)[0],'reminder.cancel_own');await intents.at(-1)[4].onSaved();
  assert($('cancel-reminder-edit').hidden,'stopping the currently edited reminder clears its stale draft');
  assert($('reminder-pages').hidden);
  $('close-reminders').listeners.click();
  const previous=intents.length,start=Math.floor(Date.now()/1000)*1000+1800000;
  session.session.actor={timezone:'Asia/Kathmandu'};
  surface.fromReservation({node_id:'node-a',index:0},start,'开始');await settle();
  assert.equal($('reminder-due').step,'1');
  assert.equal($('reminder-due').value,new Date(start-600000+345*60000).toISOString().slice(0,19));
  assert.match($('reminder-text').value,/node-a · GPU 0/);
  assert.match($('reminder-text').value,/\d\d:\d\d:\d\d \(GMT\+5:45\)/);
  assert(!$('reminder-booking-note').hidden);
  walk($('reminder-list'),'修改')[0].listeners.click();assert.match($('reminder-text').value,/node-a · GPU 0/);
  assert.equal(intents.length,previous);
  $('reminder-form').listeners.submit({preventDefault(){}});
  assert.equal(intents.at(-1)[0],'reminder.create_own');
  assert(intents.at(-1)[4].lines.some(line=>line.includes('独立提醒')));
  assert(!intents.at(-1)[1].repeat);
  $('close-reminders').listeners.click();
  original.state='expired';
  $('open-reminders').listeners.click();await settle();
  const repeat=walk($('reminder-list'),'用相同内容新建')[0];repeat.listeners.click();
  assert.equal($('reminder-text').value,original.text);
  assert.equal($('reminder-repeat').value,'');assert($('reminder-booking-note').hidden);
  $('reminder-text').value='Pending';repeat.listeners.click();
  assert.equal($('reminder-text').value,'Pending');
  $('close-reminders').listeners.click();original.state='scheduled';
  delete session.session.actor;
  delayed=true;$('shortcuts-reminders').listeners.click();await settle();
  assert(!$('reminder-text').disabled && !$('save-reminder').disabled);
  const readsBefore=calls.length;
  const reviewsBefore=intents.length;
  $('reminder-form').listeners.submit({preventDefault(){}});
  assert.match($('reminder-editor-error').textContent,/提醒内容/);
  $('reminder-text').value='Draft';$('reminder-tomorrow').listeners.click();
  assert($('reminder-editor-error').hidden);
  $('reminder-form').listeners.submit({preventDefault(){}});
  assert.equal(intents.length,reviewsBefore+1);
  assert.equal(intents.at(-1)[0],'reminder.create_own');
  assert.equal(intents.at(-1)[1].text,'Draft');
  assert.equal(calls.length,readsBefore);
  const tomorrow=new Date();tomorrow.setDate(tomorrow.getDate()+1);tomorrow.setHours(9,0,0,0);
  assert.equal($('reminder-due').value,localDateInput(tomorrow));
  delayed({...response(),page:{...response().page,next_cursor:'more'}});delayed=null;await settle();
  assert(!$('reminder-pages').hidden);
  $('next-reminders').listeners.click();await settle();assert(!$('previous-reminders').disabled);
  $('reminder-filter').listeners.change();await settle();assert.equal($('reminder-text').value,'Draft');
  assert.equal($('reminder-due').value,localDateInput(tomorrow));assert($('reminder-pages').hidden);
  delayed=true;$('refresh-reminders').listeners.click();await settle();surface.clear();session.epoch++;delayed(response());await settle();
  assert($('shortcuts-reminders').hidden);
  delayed=true;
  const readExisting=surface.fromShortcut(original);
  assert($('save-reminder').disabled,'do not create when waiting for an edit');
  $('reminder-form').listeners.submit({preventDefault(){}});
  assert.equal(intents.length,reviewsBefore+1);
  delayed(response());await readExisting;
  assert(!$('save-reminder').disabled);
  assert.equal($('reminder-text').value,original.text);
  surface.clear();
  assert(!$('reminders-dialog').open);assert.equal($('reminder-list').children.length,0);assert.equal($('reminder-text').value,'');
}
console.log('Reminder editing: immediate local review, cancellation, exact old versions, retained calendar zone, saved reset and stale-login cleanup passed');
