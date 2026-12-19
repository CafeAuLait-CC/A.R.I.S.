import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

class Element{
  constructor(tag='div'){this.tag=tag;this.children=[];this.listeners={};this.value='';this.hidden=false;this.disabled=false;this.textContent='';this.classList={toggle(){}};}
  append(...values){this.children.push(...values);}
  replaceChildren(...values){this.children=values;if(this.tag==='select')this.value=values[0]?.value || '';}
  setAttribute(){} focus(){} addEventListener(name,callback){this.listeners[name]=callback;}
  querySelector(tag){return this.children.find(node=>node.tag===tag);}
  querySelectorAll(){return this.children.flatMap(node=>[node,...node.querySelectorAll()]);}
}
const settle=async()=>{for(let i=0;i<10;i++)await new Promise(setImmediate);};
for(const layout of JSON.parse(fs.readFileSync(0,'utf8'))){
  async function fixture(options={}){
    const window={},document={getElementById:()=>null,querySelectorAll:()=>[],createElement:tag=>new Element(tag)},timers=new Map();let sequence=0;
    vm.runInNewContext(layout.workbench,{window,document,structuredClone,Date,crypto:{randomUUID:()=>String(++sequence)},setTimeout:(fn,delay)=>{const id=++sequence;timers.set(id,{fn,delay});return id;},clearTimeout:id=>timers.delete(id)});
    const days=['2026-11-21','2026-11-22'],session={epoch:1,session:{report_correction_nodes:['node-a']}};
    const c={current:null,held:false,review:'succeeded',commands:[],calls:[],intents:[],...options};
    const request=async(path,body,method,key)=>{
      c.calls.push({path,body,method,key});
      if(path===layout.commands){
        const command={id:'command-'+(c.commands.length+1),body:structuredClone(body),key};c.commands.push(command);
        if(c.postDelay)await new Promise(resolve=>c.finishPost=resolve);
        return {outcome:{command_id:command.id,state:'queued'}};
      }
      if(path.startsWith(layout.commands+'/')){
        const id=path.slice(layout.commands.length+1).split('/')[0],command=c.commands.find(row=>row.id===id);assert(command);
        if(c.afterFirstReview && c.commands.length===1)c.current={reference:{id:'changed',fingerprint:'changed'},selected_days:[]};
        return {command_id:id,request:{command:command.body.command,parameters:command.body.parameters,scope:{type:'node',id:c.wrongReview?'other-node':'node-a'}},outcome:{command_id:id,state:c.review,result:{state:'pending'}}};
      }
      if(body.action==='status'){
        if(c.delayStatusAfterCommand && c.commands.length)await new Promise(resolve=>c.finishStatus=resolve);
        return {current:c.current,days,works:c.pendingWorks?[{id:'work',day:days[0],state:'pending'}]:[],history:[],shared_review_available:false,shared_candidate_fingerprint:null};
      }
      if(body.action==='ledger_changes')return {node_id:'node-a',selected:body.query.selected,checked_days:days,changed_days:days};
      if(body.action==='prepare'){
        if(c.prepareDelay)await new Promise(resolve=>c.finishPrepare=resolve);
        return {command:'usage.prepare_report_correction',parameters:body.query,scope:{type:'node',id:c.wrongPrepared?'other-node':'node-a'}};
      }
      throw Error('Unexpected action '+JSON.stringify(body));
    };
    const workspace=window.ARISReportCorrections({request,begin:(...args)=>c.intents.push(args),session:()=>session,held:()=>c.held});
    const container=new Element();workspace.attach({container,view:{plan_id:'plan',original:{id:'original',fingerprint:'source'},node_id:'node-a',scope:'node'},reload(){},openVersion(){}});
    const details=container.children[0],all=()=>details.querySelectorAll(),find=label=>all().find(node=>node.textContent===label);
    details.open=true;details.listeners.toggle();await settle();find('查找补记日期').listeners.click();await settle();
    const batch=all().find(node=>node.textContent==='准备这些日期（2 天）');assert(batch && !batch.hidden && !batch.disabled);
    async function tick(delay=0){const entry=[...timers].find(([,value])=>value.delay===delay);assert(entry,'expected timer '+delay);timers.delete(entry[0]);entry[1].fn();await settle();}
    const start=async()=>{batch.listeners.click();await settle();};
    const text=()=>all().map(node=>node.textContent).join('\n');
    return {c,workspace,session,details,find,batch,timers,start,tick,text};
  }
  {
    const f=await fixture();assert.equal(f.c.commands.length,0);await f.start();assert.equal(f.c.commands.length,0);
    await f.tick();assert.equal(f.c.commands.length,1);await f.tick();
    assert.deepEqual(f.c.commands.map(row=>row.body.parameters.day),['2026-11-21','2026-11-22']);
    assert(f.c.commands.every(row=>row.body.command==='usage.prepare_report_correction'));
    assert.equal(new Set(f.c.commands.map(row=>row.key)).size,2);assert.equal(f.c.intents.length,0);
    assert.match(f.text(),/已提交 2 天。后台核实完成后，仍需核对并采用/);
    assert.equal(f.timers.size,0);assert(f.batch.hidden);f.workspace.clear();
  }
  {
    const f=await fixture({pendingWorks:true});await f.start();await f.tick();
    f.c.review='queued';await f.tick();
    assert.equal(f.c.commands.length,2);
    await f.tick(2000); // a slower previous day refresh must not cancel this command check
    f.c.review='succeeded';await f.tick(1500);
    assert.equal(f.c.commands.length,2,'no repeated prepare');
    assert.match(f.text(),/已提交 2 天/);
    f.c.pendingWorks=false;await f.tick(2000);
    assert.equal(f.timers.size,0);f.workspace.clear();
  }
  {
    const f=await fixture({review:'queued'});await f.start();await f.tick();
    assert.equal(f.c.commands.length,1);assert.equal(f.batch.textContent,'停止后续准备');
    f.batch.listeners.click();await settle();assert.equal(f.timers.size,0);
    assert.equal(f.c.commands.length,1);assert.match(f.text(),/已提交的核实任务会继续/);
    f.c.review='succeeded';const next=f.find('继续查看准备进度');assert(next && !next.disabled);
    next.listeners.click();await settle();assert.equal(f.c.commands.length,1,'resume uses the original command and idempotency key');
    assert.equal(f.timers.size,0,'manual resumption never restarts the stopped batch');f.workspace.clear();
  }
  {
    const f=await fixture({review:'queued'});await f.start();await f.tick();f.c.review='succeeded';await f.tick(1500);await f.tick();
    assert.equal(f.c.commands.length,2);assert.equal(f.timers.size,0);f.workspace.clear();
  }
  for(const reason of ['pause','close','logout','held']){
    const f=await fixture({prepareDelay:true});await f.start();await f.tick();assert.equal(typeof f.c.finishPrepare,'function');
    if(reason==='pause')f.workspace.pause();
    else if(reason==='close'){f.details.open=false;f.details.listeners.toggle();}
    else if(reason==='logout'){f.session.epoch++;f.session.session=null;f.workspace.clear();}
    else f.c.held=true;
    f.c.finishPrepare();await settle();assert.equal(f.c.commands.length,0,reason+' prevents a late preparation from submitting');
    assert.equal(f.timers.size,0);f.workspace.clear();
  }
  {
    const f=await fixture({postDelay:true});await f.start();await f.tick();assert.equal(f.c.commands.length,1);
    const before=f.c.calls.length;f.workspace.pause();f.c.finishPost();await settle();
    assert.equal(f.c.calls.length,before,'a late accepted POST cannot restart review or subsequent dates');
    assert.equal(f.timers.size,0);f.c.postDelay=false;f.workspace.resume();await settle();
    const beforeReview=f.c.calls.filter(call=>call.path.endsWith('/review')).length;
    f.find('继续查看准备进度').listeners.click();await settle();
    assert.equal(f.c.calls.filter(call=>call.path.endsWith('/review')).length,beforeReview+1);
    assert.equal(f.c.commands.length,1);f.workspace.clear();
  }
  for(const flag of ['wrongPrepared','wrongReview','afterFirstReview']){
    const f=await fixture({[flag]:true});await f.start();await f.tick();
    assert.equal(f.c.commands.length,flag==='wrongPrepared'?0:1);
    assert.equal(f.timers.size,0,'mismatched or changed sources stop the queue');assert.equal(f.c.intents.length,0);f.workspace.clear();
  }
  {
    const f=await fixture({delayStatusAfterCommand:true});await f.start();await f.tick();assert.equal(typeof f.c.finishStatus,'function');
    f.c.pendingWorks=true;f.workspace.pause();f.c.finishStatus();await settle();
    assert.equal(f.timers.size,0,'a late status response cannot restart polling on a hidden page');
    assert.equal(f.c.commands.length,1);
    f.c.delayStatusAfterCommand=false;f.workspace.resume();await settle();
    assert([...f.timers.values()].some(row=>row.delay===2000),'returning to the report only resumes read-only status progress');
    assert.equal(f.c.commands.length,1,'returning never resumes the cancelled batch');f.workspace.clear();
  }
}
console.log('Report day batching: finite per-day commands, no publication, queued progress, same-key resumption, stop/close/navigation/logout, held confirmations and exact source guards passed');
