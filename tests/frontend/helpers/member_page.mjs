import assert from 'node:assert/strict';
import vm from 'node:vm';

export class Element {
  constructor(tag='div'){this.tagName=tag;this.children=[];this.listeners={};this.dataset={};this.value='';this.textContent='';this.hidden=false;this.disabled=false;this.checked=false;const values=new Set();this.classList={toggle:(k,on)=>on?values.add(k):values.delete(k),contains:k=>values.has(k),add:k=>values.add(k)};}
  append(...values){this.children.push(...values);}
  prepend(...values){this.children.unshift(...values);}
  replaceChildren(...values){this.children=values;}
  setAttribute(){}
  removeAttribute(name){delete this[name];}
  addEventListener(name,fn){(this.listeners[name] ||= []).push(fn);}
  showModal(){this.open=true;}
  close(){this.open=false;}
  focus(){}
  reset(){}
  matches(selector){return selector==='[data-workflow-parameter]'?Boolean(this.dataset?.workflowParameter):selector.startsWith('.')?(this.className || '').split(' ').includes(selector.slice(1)):this.tagName===selector;}
  querySelectorAll(selector){return this.children.flatMap(child=>[...(child.matches?.(selector)?[child]:[]),...(child.querySelectorAll?.(selector)||[])]);}
  querySelector(selector){return this.querySelectorAll(selector)[0] || null;}
  contains(value){return value===this || this.children.some(child=>child.contains?.(value));}
}
export const settle=async()=>{for(let i=0;i<3;i++)await new Promise(setImmediate);};
export async function page(layout,options={}) {
  const elements=new Map([...layout.html.matchAll(/<[^>]*\bid="([^"]+)"[^>]*>/g)].map(match=>[match[1],new Element()]));
  const calls=[],timers=new Map();let timerID=0;
  const control={submitted:0,confirmed:0,cancelled:0,phase:'awaiting_confirmation',...options};
  const session=()=>({actor:{user_id:'operator',display_name:'Operator',email:'operator@example.test',role:options.role || 'admin',timezone:control.sessionZone || 'UTC',directory_revision:2},account:{username:null,password_ready:false},nodes:['node-a'],live_preview_available:Boolean(control.preview),workspace_namespace:'TDEMO',csrf_token:'fixture-csrf',slack_roster_available:Boolean(control.slackAvailable),own_quota_nodes:control.quotaNodes,policy_workspace_available:Boolean(control.policyAvailable)});
  const response=(data,status=200)=>({ok:status>=200 && status<300,status,json:async()=>structuredClone(data)});
  const fetch=async(path,request={})=>{
    calls.push({path,...request});
    if(path===layout.account+'/general' && request.headers?.Accept==='application/vnd.aris.gpu-activity+json'){
      const result=control.activity?await control.activity(request):{status:404,body:{}};
      return response(result.body,result.status || 200);
    }
    if(control.preview && path===layout.account+'/general' && request.headers?.Accept==='application/x-ndjson'){
      return control.preview(JSON.parse(request.body),request);
    }
    if(control.overview && path===layout.account+'/general'){
      const value=await control.overview(JSON.parse(request.body),request);
      return response(value.body,value.status || 200);
    }
    if(path===layout.account+'/session' && control.holdSession){
      await new Promise(resolve=>control.releaseSession=resolve);
      if(control.sessionFailure)return response({error:{message:'Retry'}},503);
    }
    if(path===layout.account+'/session')return control.signedOut?response({error:{message:'Please sign in to continue'}},401):response(session());
    if(path===layout.account+'/session?view=logins'){
      if(control.holdLogins)await new Promise(resolve=>control.releaseLogins=resolve);
      if(control.onlyCurrent)return response({sessions:[{current:true,issued_at:'2026-11-19T01:00:00Z',expires_at:'2099-11-19T01:00:00Z'}],has_more:false});
      return response({sessions:[{current:true,issued_at:'2026-11-19T01:00:00Z',expires_at:'2099-11-19T01:00:00Z'},{current:false,issued_at:'2026-11-18T01:00:00Z',expires_at:'2099-11-18T01:00:00Z'}],has_more:Boolean(control.moreLogins)});
    }
    if(path===layout.account+'/logout' && JSON.parse(request.body).others===true){
      control.logoutOthers=(control.logoutOthers || 0)+1;
      if(control.holdLogout)await new Promise(resolve=>control.releaseLogout=resolve);
      if(control.logoutDenied)return response({error:{message:'Please sign in to continue'}},401);
      if(control.logoutLost)throw new Error('Synthetic lost acknowledgement');
      return response({signed_out_other_sessions:true,revoked_count:1});
    }
    if(path===layout.account+'/login')return response({error:{message:'Please sign in to continue'}},401);
    if(path===layout.account+'/invitation')return response({challenge_id:'fixture-challenge',expires_in:600,message:'Check Slack for your invitation code.'});
    if(path===layout.account+'/directory' && control.holdDirectory)await new Promise(resolve=>control.releaseDirectory=resolve);
    if(path===layout.account+'/directory')return response({directory:{namespace:{namespace:'TDEMO'},revision:2,next_cursor:JSON.parse(request.body).after?null:'second-page',members:options.directoryMembers || []},access:options.memberAccess || []});
    if(path===layout.account+'/slack-members')return response({roster:{revision:2,next_cursor:'slack-page',members:[]},access:[]});
    if(path===layout.account+'/general' && control.workflowReminders){if(control.holdReminderList)await new Promise(resolve=>control.releaseReminders=resolve);return response({tasks:[{tool:'nova.reminders.mine',state:'available',fact:{facts:{reminders:control.workflowReminders,next_cursor:control.moreReminders?'next':null}}}]});}
    if(path===layout.commands){
      control.submitted++;const payload=JSON.parse(request.body);control.command=payload.command;control.parameters=structuredClone(payload.parameters);
      if(control.blockSubmit)await new Promise(resolve=>control.release=resolve);
      if(control.loseSubmit && control.submitted===1)throw new Error('Synthetic lost response');
      return response({outcome:{command_id:'fixture-command'}});
    }
    if(path.endsWith('/review')){
      const parameters=structuredClone(control.parameters);
      if(control.changeDetails)parameters.profile.email='changed@example.test';
      if(control.defaults){parameters.role_policy_fingerprint='a'.repeat(64);Object.assign(parameters.changes[0],{login_username:null,active:null,role:null,previous_bindings:[]});}
      if(control.changeRole)Object.assign(parameters.changes[0],{role:'admin',previous_bindings:[]});
      if(control.changeReport)parameters.day='2026-11-22';
      if(control.changeNode)parameters.changes[0].node_ids=[];
      if(control.changeMaintenance)parameters.coverage.end_at='2026-11-30T00:00:00Z';
      if(control.changeAdminOwner)parameters.expected_owner_id='different-member';
      if(control.changeHandoff)parameters.token='different-signed-draft';
      if(control.changeBatch)parameters.tokens[1]='different-signed-draft';
      if(control.changeWatch)parameters.expires_at='2099-01-01T00:00:00Z';
      if(control.changeRestoration)parameters.source_fingerprint='e'.repeat(64);
      if(control.changeSubscription)parameters.replacement.first_at='2099-02-02T10:00:00Z';
      return response({command_id:'fixture-command',request:{command:control.wrongCommand?'other.command':control.command,scope:control.scope || {type:'global',id:'*'},parameters},outcome:{command_id:'fixture-command',state:control.phase,proof:'f'.repeat(64)}});
    }
    if(path.endsWith('/confirm')){control.confirmed++;assert.equal(JSON.parse(request.body).proof,'f'.repeat(64));control.phase='queued';return response({outcome:{state:'queued'}});}
    if(path.endsWith('/'+layout.cancel)){control.cancelled++;control.phase='cancelled';return response({outcome:{state:'cancelled'}});}
    throw new Error('Unexpected fixture request '+path);
  };
  const document={documentElement:{dataset:{cancelPath:layout.cancel}},getElementById:id=>elements.get(id),createElement:tag=>new Element(tag),createElementNS:(_namespace,tag)=>new Element(tag),activeElement:null,querySelectorAll:selector=>selector==="#members-body tr"?elements.get("members-body").children:[],addEventListener:options.onDocument || (()=>{})};
  const location=new URL('https://testserver'+(layout.account==='/account'?'/':'/internal/members/ui')+'#profile');
  const window={location,history:{replaceState(data,title,url){location.href=url.href;},pushState(_data,_unused,url){location.href=url.href;}},addEventListener(){}};
  if(options.phone)window.matchMedia=()=>options.phone;
  if(options.usage) {
    elements.set('usage-module',new Element());
    elements.get('usage-module').hidden=true;
    window.arisUsage=options.usage;
  }
  const context=vm.createContext({document,window,URL,URLSearchParams,fetch,structuredClone,crypto:{randomUUID:()=>crypto.randomUUID()},AbortController,TextDecoder,Intl,Date:options.Date || Date,console,Option:class extends Element{constructor(label,value){super('option');this.textContent=label;this.value=value;}},setTimeout:(fn,delay)=>{const id=++timerID;timers.set(id,{fn,delay});return id;},clearTimeout:id=>timers.delete(id)});
  if(options.calendarDownload){
    context.TextEncoder=TextEncoder;context.Blob=Blob;
    context.crypto.subtle=crypto.subtle;
    context.URL=class extends URL {
      static createObjectURL(blob){return blob;}
      static revokeObjectURL(){}
    };
    document.body={append(link){link.click=()=>options.calendarDownload(link);link.remove=()=>{};}};
  }
  vm.runInContext(layout.workbench,context);
  if(options.calendar)window.ARISReservationWeek=()=>options.calendar;
  if(options.findSlots)window.ARISReservationWeek=()=>({focusNode:options.findSlots,clear(){},configure(){}});
  if(options.watch)window.ARISPersonalGpuWatches=()=>({open:options.watch,clear(){},configure(){},controls(){}});
  const exposed=options.overviewOnly?'state,clear,trackUtilization,refreshGpuReadout,previewHardware,systemResources,readOverviewNode,refreshOverview,displayMember':"state,displayMember,reservationRecord,reservationActions,openCreateBooking,bookingValues,begin,operate,navigate,load,applySavedChanges,ownQuota,workspaceHardware,workspaceQuota,workspaceReminders,workspaceReservations,workspaceSavedReport,workflowFields,openUpdatedTemplate,refreshPersonalWorkspace,setWorkflowCatalog:items=>workspaceCatalog=items,workflowChange:proposal=>workspaceReminderChange({facts:proposal.preview},proposal,state.epoch,workspaceVersion),workflowBatch:proposals=>workspaceReminderBatch(proposals,state.epoch,workspaceVersion),workflowProposal:proposal=>workspaceReminder({facts:proposal.preview},proposal,state.epoch,workspaceVersion),workflowBooking:proposal=>workspaceBooking({facts:proposal.preview},proposal,state.epoch,workspaceVersion,\"UTC\")";
  vm.runInContext(layout.source.replace('\n})();','\n globalThis.testHooks={'+exposed+'};\n})();'),context);
  await settle();const hooks=context.testHooks,$=id=>elements.get(id);
  const begin=()=>hooks.begin('identity.edit_own_profile',{expected_revision:2,profile:{display_name:'Updated',timezone:'UTC',email:'draft@example.test'}},new Set());
  const beginMember=()=>{
    hooks.state.rows.set('UMEMBER',{id:'UMEMBER',user:'member-id',name:'Member',bindings:[],revoked_when_member:[]});
    hooks.begin('identity.manage_members',{expected_revision:2,reason:'Fixture update',changes:[{type:'edit_member',user_id:'member-id',profile:{display_name:'Updated member',timezone:'UTC',email:null}}]},new Set(['UMEMBER']));
  };
  const tick=async()=>{const next=[...timers].sort((a,b)=>a[1].delay-b[1].delay)[0];assert(next,'result follows automatically');timers.delete(next[0]);next[1].fn();await settle();};
  return {hooks,$,begin,beginMember,tick,calls,control,location,document,timers};
}
