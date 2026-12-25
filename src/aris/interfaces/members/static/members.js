"use strict";
(() => {
  const $ = id => document.getElementById(id);
  const workbench = window.arisWorkbench;
  const AUDIT_REASON = 'Member changes saved from the member portal.';
  let reviewTimer = null, invitationTimer = null;
  let memberEditor = null;
  let overviewBusy = false, overviewVersion = 0, overviewStarted = null, archiveNodes = [];
  const usage = window.arisUsage;
  const activity = window.arisGpuActivity({$,el,request});
  const memberViews = ['general','members','profile','policy','models','extensions','reservations','storage','shortcuts'];
  const loadingViews = new Map();
  const readyViews = new Set();
  const memberLists = new Map();
  const authChanges=typeof window.BroadcastChannel==='function'?new window.BroadcastChannel('aris-workbench-session'):null;
  const sessionMaxAge = 60000;
  const liveBackgroundMs = 120000;
  let routeVersion=0, pendingUrl=null, displayedUrl=null, checkedAt=0, checking=null, expiryTimer=null;
  let profileRevision=null;
  let browserLoginsVersion=0, browserLoginsBusy=false, logoutOthersEpoch=null;
  let overviewSnapshot = [], renderedHardware = '', livePreview = null, openGpu = null;
  let workspaceVersion = 0, workspaceRead=null, fieldRead=null;
  function stopWorkspaceRead(){
    workspaceRead?.abort();
    workspaceRead=null;
  }
  function stopFieldRead(){
    fieldRead?.abort();
    fieldRead=null;
  }
  async function readWorkflowChoices(body){
    const controller=new AbortController();
    fieldRead=controller;
    try{
      return await request('/internal/members/general',body,'POST',null,'application/vnd.aris.workspace+json',controller);
    }finally{
      if(fieldRead===controller)fieldRead=null;
    }
  }
  function liveShortcut(){
    return ['plugin.aris.personal_overview','plugin.aris.node_status','plugin.aris.own_quota','plugin.aris.own_agenda','plugin.aris.own_reminders'].includes(selectedWorkflow()?.manifest.plugin_id);
  }
  let workspaceCatalog = null;
  let workspaceFieldsVersion = 0, fieldSource=null, preferredQueryNode=null;
  let reservationVersion=0, reservationCursor=null, reservationNext=null, reservationBack=[], reservationBusy=false, reservationRead=null, upcomingOnly=false;
  let bookingContext=null, bookingVersion=0, bookingRead=null;
  const state = {session:null, view:null, csrf:"", epoch:0, directoryBusy:false, authBusy:false, accountBusy:false, authMode:'login',invitation:null,invitationSendAfter:0,source:"registered", directoryStatus:'', next:null, revision:null, rows:new Map(), page:[], edits:new Map(), selected:new Set(), intent:null};
  const held=()=>state.accountBusy || Boolean(state.intent && (!state.intent.terminal || state.intent.needsRefresh));
  const calendar=window.ARISReservationWeek?.({$,request,session:()=>state,openBooking:openCreateBooking,actions:reservationActions});
  const models=window.ARISModels?.({$,request,session:()=>state,reviewReservation:reviewModelReservation,reviewReminder:reviewModelReminder,openReservations:openReservationBrowser,
    readHardware:readOverviewNode,idleAlert,readQuota:node=>ownQuota.snapshot(node),
    findSlots:(node,windowHint)=>{
      if(state.view!=='models' || !calendar?.focusNode(node,{find:true,windowHint}))return;
      void navigate(new URL('/internal/members/ui#reservations',window.location.origin),{push:true,focus:true});
    },held});
  const extensions=window.ARISWorkflowRegistry?.({$,request,begin,session:()=>state,held,renderQuery:task=>({'vega.hardware.general':workspaceHardware,'lyra.usage.mine':workspaceUsage,'lyra.reports.daily.mine':workspaceSavedReport,'lyra.reports.weekly.mine':workspaceSavedReport,'nova.reservations.mine':workspaceReservations,'nova.quota.mine':workspaceQuota,'nova.reminders.mine':workspaceReminders}[task.tool]?.(task.fact || {tool:task.tool,reason:task.state})),onSaved:()=>{resetPersonalWorkspace();$('personal-workspace').hidden=!state.session?.workspace_overview_available;}});
  const ownQuota=window.ARISOwnQuota({$,request,openAlert:(node,current)=>subscriptions?.openQuota(node,current),session:()=>state,held});
  const policyWorkspace=window.ARISPortalPolicyWorkspace({$,request,begin,session:()=>state,held});
  window.arisReportCorrections=window.ARISReportCorrections({request,begin,session:()=>state,held});
  const nodeAccess=window.ARISNodeReservationAccess({$,request,begin,session:()=>state,selected:()=>[...state.selected].map(id=>({user_id:state.rows.get(id)?.user})),held:()=>state.directoryBusy || held(),notice});
  const isNodeAccess=command=>command==='identity.manage_node_reservations';
  const maintenance=window.ARISMaintenanceCalendar({$,request,begin,session:()=>state,held});
  const isMaintenance=command=>command==='maintenance.publish_calendar';
  const reservationAdmin=window.ARISReservationAdministration({$,request,begin,session:()=>state,held});
  const reminders=window.ARISPersonalReminders({$,request,begin,session:()=>state,held});
  const subscriptions=window.ARISReadSubscriptions?.({$,request,begin,session:()=>state,held,selection:scheduledWorkflowSelection,openUpdatedTemplate});
  const gpuWatches=window.ARISPersonalGpuWatches?.({$,request,begin,session:()=>state,held});
  const isAdminReservation=command=>['reservation.admin_cancel','reservation.admin_release'].includes(command);
  const adminReservationSuccess=intent=>intent.command==='reservation.admin_cancel'?'已取消这笔预约，原记录与历史保留。':'已释放剩余预约时段；不会停止 GPU 程序。';
  const maintenanceSuccess=intent=>'维护日历已保存。'+(Number.isInteger(intent.outcome?.result?.affected_reservations) && intent.outcome.result.affected_reservations>0?' 有 '+intent.outcome.result.affected_reservations+' 笔已有预约与维护时段相交，预约保持不变。':'');
  const reportSuccess=command=>command==='usage.seal_shared_day'?'所选共享时段的来源已保存。':command==='usage.review_shared_week'?'共享用量核对结果已保存。':command==='usage.cancel_report_correction'?'准备已停止，原报告保持不变。':'报告修订已保存。';
  const isReportChange=command=>['usage.seal_shared_day','usage.review_shared_week','usage.publish_report_correction','usage.cancel_report_correction'].includes(command);
  const isWorkflow=command=>['plugin.save_read_workflow','plugin.change_read_workflow_state','plugin.restore_read_workflow'].includes(command);
  const isWorkflowBooking=command=>command==='plugin.create_reservation';
  const workflowSuccess=intent=>intent.command==='plugin.restore_read_workflow'?'扩展已恢复为新版本。':intent.command==='plugin.save_read_workflow'?'扩展已保存。':({enabled:'扩展已启用。',disabled:'扩展已停用。',removed:'扩展已移除。'}[intent.parameters.state] || '扩展已保存。');
  const isSubscription=command=>['plugin.create_read_subscription','plugin.stop_read_subscription','plugin.reschedule_read_subscription'].includes(command);
  const isReminder=command=>Boolean(command && (command.startsWith('reminder.') || isSubscription(command) || ['plugin.create_reminder','plugin.create_reminders','plugin.cancel_reminder','plugin.replace_reminder','gpu_watch.create_own','gpu_watch.cancel_own'].includes(command)));
  const reminderSuccess=intent=>isSubscription(intent.command)?(intent.command==='plugin.stop_read_subscription'?'定时查询已停止。':intent.command==='plugin.reschedule_read_subscription'?'定时查询安排已更新。':'定时查询已保存。'):intent.command==='plugin.create_reminders'?intent.parameters.tokens.length+' 条提醒已创建。':intent.command==='gpu_watch.create_own'?'GPU 空闲提醒已开启。':intent.command==='gpu_watch.cancel_own'?'GPU 空闲提醒已取消。':['reminder.replace_own','plugin.replace_reminder'].includes(intent.command)?'提醒已更新。':intent.command==='plugin.cancel_reminder'?(intent.policy?.reminderRepeat?'重复提醒已停止。':'提醒已取消。'):['reminder.create_own','plugin.create_reminder'].includes(intent.command)?(intent.parameters.repeat || intent.policy?.reminderRepeat?'重复提醒已创建。':'提醒已创建。'):(intent.parameters.expected_series_version?'已停止重复提醒。':'提醒已取消。');
  function el(tag, value, className) {const node=document.createElement(tag);if(value!==undefined)node.textContent=value;if(className)node.className=className;return node;}
  function notice(value, error=false) {$('notice').textContent=value;$('notice').hidden=!value;$('notice').classList.toggle('error',error);}
  function reviewNotice(value,error=false,working=false) {if($('review-status').textContent!==value)$('review-status').textContent=value;$('review-status').classList.toggle('error',error);$('review-status').classList.toggle('working',working);$('review-dialog').setAttribute('aria-busy',String(working));}
  function controls() {
    const disabled=held(),directoryLocked=disabled || state.directoryBusy;
    $('member-results').setAttribute('aria-busy',String(state.directoryBusy));
    document.querySelectorAll('#members-panel input,#members-panel button').forEach(node=>node.disabled=directoryLocked || node.classList.contains('no-edit'));
    $('filter').disabled=disabled;
    $('active-only').disabled=disabled;
    $('member-filter-reset').disabled=disabled;
    document.querySelectorAll('#profile-form input,#profile-form button,#account-password-form input,#account-password-form button').forEach(node=>node.disabled=disabled || node.classList.contains('no-edit'));
    $('account-edit').disabled=disabled;
    profileControls(disabled);
    $('review-selected').disabled=directoryLocked || !state.selected.size;
    $('next-page').hidden=!state.next;
    $('previous-members').hidden=!memberLists.get(state.source)?.previous?.length;
    $('member-activation').disabled=disabled;
    $('resume-review').hidden=!state.intent || !state.session || $('review-dialog').open;
    $('resume-review').textContent=state.intent?.awaitingUser?'继续核对':state.intent?.terminal && !state.intent.needsRefresh?'查看保存结果':'查看保存进度';
    $('resume-review').disabled=state.directoryBusy && state.intent?.command==='identity.manage_members';
    $('sign-out').disabled=state.accountBusy;
    $('load-browser-logins').disabled=disabled || browserLoginsBusy;
    $('load-browser-logins').textContent=browserLoginsBusy?'正在读取…':$('browser-logins-list').children.length?'刷新登录记录':'查看登录记录';
    const knownSingle=$('browser-logins-list').children[0]?.children.length===1;
    $('logout-other-sessions').hidden=knownSingle;
    $('logout-other-sessions').disabled=disabled || browserLoginsBusy || knownSingle;
    $('confirm-logout-others').disabled=disabled;
    $('cancel-logout-others').disabled=state.accountBusy;
    $('bulk-controls').hidden=!state.selected.size;
    policyWorkspace.controls();ownQuota.controls();window.arisReportCorrections.controls();nodeAccess.controls();maintenance.controls();reservationAdmin.controls();
    models?.controls?.();
    reminders.controls();gpuWatches?.controls();extensions?.controls();subscriptions?.controls();
    const selected=[...state.selected].map(id=>state.rows.get(id));
    $('bulk-member').disabled=directoryLocked || !selected.some(row=>row?.user);
    for(const id of ['bulk-admin','bulk-remove'])$(id).disabled=directoryLocked || selected.some(row=>!row?.user);
    const visible=visibleMemberRows().filter(row=>state.rows.get(row.dataset.id).eligible);
    const count=visible.filter(row=>state.selected.has(row.dataset.id)).length;
    const outside=state.selected.size-count;
    $('selection-count').textContent='已选 '+state.selected.size+' 人'+(outside>0?'（含当前列表外 '+outside+' 人）':'');
    $('select-visible').checked=visible.length>0 && count===visible.length;
    $('select-visible').indeterminate=count>0 && count<visible.length;
    $('select-visible').disabled=directoryLocked || !visible.length;
  }
  async function request(path, body, method='POST', key=null, accept=null, controller=new AbortController()) {
    const epoch=state.epoch, timeout=setTimeout(()=>controller.abort(),12000);
    try {
      const response=await fetch(path,{method,credentials:'same-origin',cache:'no-store',redirect:'error',referrerPolicy:'no-referrer',headers:{'X-CSRF-Token':state.csrf,'X-Request-ID':crypto.randomUUID(),...(body!==undefined?{'Content-Type':'application/json'}:{}),...(key?{'Idempotency-Key':key}:{}),...(accept?{Accept:accept}:{})},body:body===undefined?undefined:JSON.stringify(body),signal:controller.signal});
      if(epoch!==state.epoch)throw new Error('The session changed.');
      const data=await response.json();if(epoch!==state.epoch)throw new Error('The session changed.');
      if(!response.ok){if(response.status===401 && state.session)expireSession();const error=new Error(data.error?.message || 'The request could not be verified.');error.status=response.status;error.code=data.error?.code;throw error;}
      return data;
    } finally {clearTimeout(timeout);}
  }
  function clear({checkingSession=false}={}) {
    ++routeVersion;pendingUrl=null;displayedUrl=null;checking=null;checkedAt=0;profileRevision=null;
    browserLoginsVersion++;browserLoginsBusy=false;logoutOthersEpoch=null;
    $('browser-logins-list').replaceChildren();$('browser-logins-message').textContent='';$('logout-others-dialog').close();
    clearTimeout(expiryTimer);expiryTimer=null;
    loadingViews.clear();readyViews.clear();memberLists.clear();
    calendar?.clear();usage?.clear();
    if($('usage-module'))$('usage-module').hidden=true;
    $('workbench-loading').hidden=true;
    $('workbench-loading-retry').onclick=null;
    workbench.pending(false);
    resetPersonalWorkspace();
    resetRetentionStatus();
    policyWorkspace.clear();ownQuota.clear();nodeAccess.clear();maintenance.clear();reservationAdmin.clear();models?.clear();reminders.clear();gpuWatches?.clear();extensions?.clear();subscriptions?.clear();
    stopLivePreview(false);
    overviewSnapshot=[];renderedHardware='';openGpu=null;
    clearTimeout(reviewTimer);reviewTimer=null;
    clearTimeout(invitationTimer);invitationTimer=null;
    $('resume-review').hidden=true;state.epoch++;state.session=null;state.view=null;state.csrf='';state.intent=null;state.rows.clear();state.edits.clear();state.selected.clear();state.page=[];state.next=null;state.directoryBusy=false;state.accountBusy=false;state.invitation=null;
    $('overview-reservations').hidden=true;
    state.source='registered';state.directoryStatus='';$('member-activation').value='';$('active-only').checked=true;
    $('profile-zone').replaceChildren();$('profile-zone').value='';$('profile-zone-hint').textContent='';
    $('profile-login').textContent='';$('account-password-form').hidden=true;$('account-edit').setAttribute('aria-expanded','false');
    $('members-body').replaceChildren();$('review-content').replaceChildren();$('general-data').replaceChildren();$('profile-name').value='';$('profile-email').value='';
    ['login-password','invitation-code','invitation-password','invitation-confirm','current-password','account-password','account-confirm','account-username'].forEach(id=>$(id).value='');
    $('review-dialog').close();$('member-dialog').close();$('gpu-dialog').close();
    memberEditor=null;$('manage-mappings').replaceChildren();
    $('workspace').hidden=true;$('login-panel').hidden=checkingSession;$('workbench-startup').hidden=!checkingSession;
    $('login-feedback').append($('notice'));workbench.session(null);
    archiveNodes=[];overviewBusy=false;overviewStarted=null;overviewVersion++;
    activity.clear();
    $('overview-stats').replaceChildren();
    $('overview-sample').textContent='';
    $('general-data').setAttribute('aria-busy','false');
    $('refresh-general').disabled=false;
    $('general-message').hidden=true;$('gpu-detail').replaceChildren();
    ['manage-id','manage-name','manage-email','manage-username','filter'].forEach(id=>$(id).value='');$('actor-name').textContent='';$('actor-role').textContent='';authMode('login');controls();
  }
  function displayMember(name,quotaRead=null,weekRead=null) {
    for(const view of memberViews)$(view+'-panel').hidden=view!==name;
    if(name==='models')models?.present();
    if(name==='policy' && state.view!==name)void policyWorkspace.present();
    if(name==='general'){
      if(state.view!==name)void refreshOverview();
      else refreshReturnedOverview();
      void activity.show();
    }
    if(name==='shortcuts' && state.view!==name && state.session?.workspace_overview_available){
      void subscriptions?.present();
      if($('workspace-detail').hidden){
        $('workspace-detail').hidden=false;
        void refreshPersonalWorkspace({overviewOnly:true});
      }
      else if(liveShortcut()){
        // Update only the visible, live built-in reads. Never replay a proposal.
        void refreshPersonalWorkspace();
      }
    }
    if(name==='storage' && state.view!==name && state.session?.retention_status_available)toggleRetention(true);
    if(name==='reservations'){
      if(state.view!==name){calendar?.load(false,false,weekRead);ownQuota.show(quotaRead);}
      else void ownQuota.resume();
    }
    return name;
  }
  let openingModels;
  function prepareMember(name,device) {
    if(readyViews.has(name))return;
    if(loadingViews.has(name))return loadingViews.get(name);
    const loadView={general:()=>{},reservations:()=>{},storage:()=>{},shortcuts:()=>{},members:()=>{void load('registered');},profile:()=>{},policy:()=>{},models:()=>{openingModels=models?.start({preferNew:Boolean(device) || state.view!==null,allowDraft:!device});},extensions:()=>{void extensions?.open();}}[name];
    const epoch=state.epoch;
    const pending=Promise.resolve().then(()=>{
      if(epoch===state.epoch)return loadView();
    }).then(()=>{
      if(epoch===state.epoch)readyViews.add(name);
    }).finally(()=>{
      if(loadingViews.get(name)===pending)loadingViews.delete(name);
    });
    loadingViews.set(name,pending);
    return pending;
  }
  function usageUrl(tab) {
    return new URL('/internal/usage/ui'+(tab==='records'?'':'#'+tab),window.location.origin);
  }
  function routeFor(url) {
    const hash=url.hash.slice(1);
    if(url.pathname==='/internal/usage/ui' && usage)return {module:'usage',hash};
    if(hash==='reservations' && reservationPageAvailable(state.session))return {module:'reservations'};
    if(hash==='shortcuts' && state.session.workspace_overview_available)return {module:'shortcuts'};
    if(hash==='storage' && state.session.actor.role==='admin' && state.session.retention_status_available)return {module:'storage'};
    if(hash==='members' && state.session.actor.role==='admin')return {module:'members'};
    if(hash==='policy' && state.session.policy_workspace_available)return {module:'policy'};
    if(hash==='models' && state.session.model_workspace_available)return {module:'models'};
    if(hash==='extensions' && state.session.workflow_management_available && state.session.actor.role==='admin')return {module:'extensions'};
    return {module:hash==='profile'?'profile':'general'};
  }
  function localUrl() {return new URL(window.location.href);}
  function accessKey(value) {
    const {actor,usage_access:access,...features}=value;
    const {actor:usageActor,...usageGrants}=access || {};
    return JSON.stringify([
      actor.user_id,actor.role,actor.timezone,value.csrf_token,features.nodes,
      features.policy_workspace_available,features.retention_status_available,features.report_correction_nodes,features.node_reservation_access_available,features.maintenance_calendar_available,features.reservation_administration_available,
      features.own_quota_nodes,features.gpu_watch_nodes,features.retention_nodes,features.reservation_history_available,features.reservation_booking,
      features.reservation_booking_unavailable,
      features.reservation_actions,features.workspace_overview_available,features.live_preview_available,features.model_workspace_available,
      features.slack_roster_available,features.reminders_available,features.scheduled_queries_available,features.workflow_management_available,features.usage_unavailable,usageGrants,
    ]);
  }
  function reservationPageAvailable(value) {
    return Boolean(value.reservation_history_available || value.reservation_booking?.create_nodes.length || value.maintenance_calendar_available || value.reservation_administration_available || value.own_quota_nodes?.length);
  }
  function configureWorkspace(actor) {
    workbench.session(actor);
    workbench.policy(Boolean(state.session.policy_workspace_available));
    workbench.models?.(Boolean(state.session.model_workspace_available));
    workbench.extensions?.(Boolean(state.session.workflow_management_available));
    workbench.usage(state.session.usage_access);
    $('shortcuts-nav').hidden=!state.session.workspace_overview_available;
    $('reservations-nav').hidden=!reservationPageAvailable(state.session);
    $('storage-nav').hidden=!(actor.role==='admin' && state.session.retention_status_available);
  }
  function rememberSession(next) {
    state.session=next;state.csrf=next.csrf_token;
    checkedAt=Date.now();
    clearTimeout(expiryTimer);
    const expiry=Date.parse(next.expires_at);
    if(Number.isFinite(expiry)){
      const remaining=expiry-Date.now();
      if(remaining>0)expiryTimer=setTimeout(()=>expireSession(),remaining);
    }
  }
  function setupSession(session) {
    rememberSession(session);
    profileRevision=state.revision=session.actor.directory_revision;
    archiveNodes=session.actor.role==='admin'?session.usage_access?.activity_preview_nodes || []:[];
    $('profile-name').value=session.actor.display_name;$('profile-email').value=session.actor.email || '';
    resetProfileZone();
    accountFields();
    ownQuota.configure(session.own_quota_nodes || []);
    reminders.configure(session.reminders_available);
    subscriptions?.configure(session.scheduled_queries_available);
    gpuWatches?.configure(session.gpu_watch_nodes || []);
    const usageEpoch=state.epoch;
    usage?.configure(session,tab=>navigate(usageUrl(tab),{push:true}),expireSession,tab=>{
      if(!state.session || state.epoch!==usageEpoch)return;
      if(state.view!=='usage' || pendingUrl || displayedUrl!==window.location.href)return;
      const next=usageUrl(tab);
      if(next.href===displayedUrl)return;
      window.history.replaceState(null,'',next);
      displayedUrl=next.href;
    });
    $('overview-live-toggle').hidden=!session.live_preview_available;
    $('overview-reservations').hidden=!session.reservation_history_available;
    $('general-node').replaceChildren(new Option('全部授权节点',''),...session.nodes.map(node=>new Option(node,node)));
    resetPersonalWorkspace();
    resetRetentionStatus();
    $('retention-panel').hidden=!session.retention_status_available;
    $('retention-node').replaceChildren(...(session.retention_nodes || []).map(node=>new Option(node,node)));
    $('personal-workspace').hidden=!session.workspace_overview_available;
    calendar?.configure(session);
    $('calendar-body').hidden=!session.reservation_history_available;
  }
  function expireSession() {
    if(!state.session)return;
    clear();notice('登录已失效，请重新登录。',true);
  }
  function validateSession() {
    if(Date.now()-checkedAt<sessionMaxAge)return null;
    if(checking)return checking;
    const pending=request('/internal/members/session',undefined,'GET').finally(()=>{
      if(checking===pending)checking=null;
    });
    checking=pending;
    return pending;
  }
  function showLoading(view) {
    if(state.view===null)configureWorkspace(state.session.actor);
    workbench.view(view);
    $('workbench-loading-title').textContent=$('workbench-title').textContent;
    $('workbench-loading-message').textContent='正在加载…';
    $('workbench-loading-retry').hidden=true;
    $('workspace').hidden=true;
    if($('usage-module'))$('usage-module').hidden=true;
    $('login-panel').hidden=true;
    $('workbench-startup').hidden=true;
    $('workbench-loading').hidden=false;
  }
  async function navigate(url,{push=false,focus=false,device=null}={}) {
    if(!state.session || pendingUrl===url.href)return;
    if(!pendingUrl && $('workbench-loading').hidden && url.href===displayedUrl && Date.now()-checkedAt<sessionMaxAge){
      refreshReturnedOverview();
      if(state.view==='reservations')void ownQuota.resume();
      return;
    }
    calendar?.cancelNavigation?.();
    const version=++routeVersion;
    pendingUrl=url.href;
    const target=routeFor(url);
    const destination=target.module==='usage'?usage.destination(target.hash):{
      view:target.module,ready:target.module==='profile' || readyViews.has(target.module),
    };
    let loadingDelay;
    const changing=displayedUrl!==url.href;
    if(!destination.ready || !$('workbench-loading').hidden)showLoading(destination.view);
    else if(changing){
      // Keep a fast cached switch seamless, but don't leave the old page
      // looking active through a slow permission check or an in-flight query.
      loadingDelay=setTimeout(()=>{
        if(version===routeVersion && pendingUrl===url.href)showLoading(destination.view);
      },160);
    }
    if(state.view==='general' && target.module!=='general')stopLivePreview();
    if(target.module!=='models')models?.leave();
    if(target.module!=='usage')usage?.close();
    workbench.pending(true);
    try {
      const validation=validateSession();
      const enteringCalendar=validation && target.module==='reservations' && state.view!=='reservations' && !held();
      const quotaRead=enteringCalendar?ownQuota.beginNavigation():null;
      const weekRead=enteringCalendar?calendar?.beginNavigation?.():null;
      const next=await validation;
      if(version!==routeVersion)return;
      if(next){
        if(next.actor.directory_revision!==state.session.actor.directory_revision || accessKey(next)!==accessKey(state.session)){
          clear({checkingSession:true});setupSession(next);
          return navigate(url,{push,focus});
        }
        const actor=state.session.actor;
        rememberSession(next);
        if(actor.display_name!==next.actor.display_name)configureWorkspace(next.actor);
      }
      const route=routeFor(url);
      const isUsage=route.module==='usage';
      const tab=isUsage?await usage.prepare(route.hash,()=>version===routeVersion):await prepareMember(route.module,device);
      if(version!==routeVersion || !state.session)return;
      const initial=state.view===null;
      const old=state.view;
      if(old!==route.module || displayedUrl!==url.href)notice('');
      if(old==='reservations' && route.module!=='reservations'){calendar?.leave();ownQuota.leave();}
      if(old==='profile' && route.module!=='profile'){
        passwordEditor(false);
        browserLoginsVersion++;browserLoginsBusy=false;
        $('browser-logins-list').replaceChildren();$('browser-logins-message').textContent='';
        controls();
      }
      if(old==='general' && route.module!=='general')stopLivePreview();
      if(old==='shortcuts' && route.module!=='shortcuts' && workspaceRead && liveShortcut()){
        // These four live reads are restarted on entry. Keep form drafts and previews intact.
        workspaceVersion++;
        stopWorkspaceRead();
        $('workspace-facts').setAttribute('aria-busy','false');
        $('workspace-refresh').disabled=false;
        $('workspace-status').textContent='';
      }
      if(route.module==='profile')previewProfileZone();
      if(!isUsage)usage?.close();
      const view=isUsage?usage.present(tab):displayMember(route.module,quotaRead,weekRead);
      if($('usage-module'))$('usage-module').hidden=!isUsage;
      $('workspace').hidden=isUsage;
      $('login-panel').hidden=true;
      $('workbench-startup').hidden=true;
      $('workbench-loading').hidden=true;
      $('workbench-loading-retry').onclick=null;
      if(initial){
        configureWorkspace(state.session.actor);
        $('workspace-feedback').append($('notice'));
      }
      workbench.view(view);
      state.view=route.module;
      displayedUrl=url.href;
      if(push && window.location.href!==url.href)window.history.pushState(null,'',url);
      if(route.module==='models')models?.syncRoute?.();
      if(focus && old!==route.module){
        const heading=isUsage?$('usage-title'):$(route.module+'-panel').querySelector('h1');
        window.scrollTo(0,0);if(heading){heading.tabIndex=-1;heading.focus({preventScroll:true});}
      }
      if(device && route.module==='models'){
        const epoch=state.epoch;
        void Promise.resolve(openingModels).then(()=>{
          if(epoch===state.epoch && version===routeVersion && state.view==='models' &&
              state.session?.model_workspace_available && state.session.nodes.includes(device.node)){
            models?.suggestDevice(device);
          }
        });
      }
      if(isUsage && tab==='weekly' && destination.review){
        window.arisReportCorrections.reveal(destination.review.node,destination.review.id,destination.review.check);
      }
      controls();
    } catch(error){
      if(version!==routeVersion)return;
      if(changing && state.session && $('workbench-loading').hidden)showLoading(destination.view);
      if(!$('workbench-loading').hidden){
        $('workbench-loading-message').textContent=error.message;
        $('workbench-loading-retry').hidden=false;
        $('workbench-loading-retry').onclick=()=>navigate(url,{push,focus,device});
      } else if(state.view===null)startupError(error);
      else workbench.error(error.message);
    } finally {
      clearTimeout(loadingDelay);
      if(version===routeVersion){calendar?.cancelNavigation?.();pendingUrl=null;workbench.pending(false);}
    }
  }
  async function connect() {
    const next=await request('/internal/members/session',undefined,'GET');
    if(state.session)clear({checkingSession:true});
    setupSession(next);
    await navigate(localUrl());
  }
  function startupError(error) {
    $('workbench-startup').hidden=false;
    $('workbench-startup-status').textContent=error.message || '暂时无法打开实验室工作台。';
    $('workbench-retry').hidden=false;
  }
  function restoreSession() {
    $('workbench-startup-status').textContent='正在打开实验室工作台…';
    $('workbench-retry').hidden=true;
    connect().catch(error=>{
      if(error.status===401)clear();
      else startupError(error);
    });
  }
  function followLocation(){if(state.session)navigate(localUrl());}
  $('workbench-retry').addEventListener('click',restoreSession);
  window.addEventListener('popstate',followLocation);
  window.addEventListener('hashchange',followLocation);
  document.addEventListener('click',event=>{
    if(!state.session || event.defaultPrevented || event.button!==0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey)return;
    const link=event.target.closest('a[href]');
    if(!link || link.target || link.hasAttribute('download'))return;
    const url=new URL(link.href);
    if(url.origin!==window.location.origin || !['/internal/members/ui','/internal/usage/ui'].includes(url.pathname))return;
    event.preventDefault();navigate(url,{push:true,focus:true});
  });
  authChanges?.addEventListener('message',()=>{
    clear({checkingSession:true});restoreSession();
  });
  function username(value) {
    const normalized=value.trim().toLowerCase();
    if(!/^[a-z][a-z0-9_.-]{2,63}$/.test(normalized))throw new Error('Use a username of 3–64 characters, starting with a letter and containing letters, numbers, dots, underscores or hyphens.');
    return normalized;
  }
  function password(value,confirmation=value) {
    if([...value].length<6 || [...value].length>128)throw new Error('Use a password of 6–128 characters.');
    if(value!==confirmation)throw new Error('The passwords do not match.');
    return value;
  }
  function authControls() {
    document.querySelectorAll('#login-panel input,#login-panel button').forEach(node=>node.disabled=state.authBusy);
    updateInvitationButton();
  }
  function updateInvitationButton() {
    clearTimeout(invitationTimer);invitationTimer=null;
    const remaining=Math.max(0,state.invitationSendAfter-Date.now());
    const send=$('send-invitation');
    send.disabled=state.authBusy || remaining>0;
    const label=state.invitation?'Resend invitation code':'Send invitation code';
    send.textContent=remaining?label+' ('+Math.ceil(remaining/1000)+'s)':label;
    if(remaining && state.authMode!=='login' && !state.session){
      invitationTimer=setTimeout(updateInvitationButton,Math.min(1000,remaining));
    }
  }
  function authMode(mode) {
    if(state.authBusy)return;
    notice('');
    state.authMode=mode;state.invitation=null;
    $('login-form').hidden=mode!=='login';$('invitation-form').hidden=mode==='login';$('invitation-fields').hidden=true;
    $('login-title').textContent=mode==='login'?'Sign in':mode==='activate'?'Sign up':'Reset password';
    $('login-intro').textContent=mode==='login'?'Enter your username and password.':'Request an invitation code in Slack, then choose your password.';
    $('complete-invitation').textContent=mode==='activate'?'Activate account':'Reset password';
    $('invitation-message').textContent='';
    ['login-password','invitation-code','invitation-password','invitation-confirm'].forEach(id=>$(id).value='');
    $('login-signup').hidden=mode!=='login';
    $('auth-sign-in').hidden=mode==='login';
    $('auth-reset').hidden=mode==='reset';
    authControls();
  }
  for(const [id,mode] of [['auth-sign-in','login'],['auth-activate','activate'],['auth-reset','reset']]) {
    $(id).addEventListener('click',()=>{
      if(state.authBusy)return;
      const name=$(state.authMode==='login'?'login-username':'invitation-username').value;
      authMode(mode);
      const field=$(mode==='login'?'login-username':'invitation-username');
      field.value=name;field.focus();
    });
  }
  async function signIn(payload) {
    if(state.authBusy)return;state.epoch++;state.authBusy=true;authControls();notice('Signing in…');
    try{const data=await request('/internal/members/login',payload);if(data.signed_in!==true)throw new Error('Sign-in could not be verified.');await connect();authChanges?.postMessage('changed');notice('');}
    catch(error){notice(error.message,true);}finally{state.authBusy=false;authControls();controls();}
  }
  $('login-form').addEventListener('submit',event=>{
    event.preventDefault();if(state.authBusy)return;
    try{const payload={username:username($('login-username').value),password:$('login-password').value,remember:$('remember').checked};$('login-password').value='';signIn(payload);}catch(error){notice(error.message,true);}
  });
  $('invitation-username').addEventListener('input',()=>{state.invitation=null;$('invitation-fields').hidden=true;['invitation-code','invitation-password','invitation-confirm'].forEach(id=>$(id).value='');$('invitation-message').textContent='Request a code for this username.';});
  $('send-invitation').addEventListener('click',async()=>{
    if(state.authBusy || Date.now()<state.invitationSendAfter || state.authMode==='login')return;
    let account;try{account=username($('invitation-username').value);}catch(error){notice(error.message,true);return;}
    state.authBusy=true;state.invitation=null;state.invitationSendAfter=Date.now()+60000;authControls();notice('');$('invitation-fields').hidden=true;$('invitation-message').textContent='Sending invitation code…';
    const epoch=state.epoch;
    for(const id of ['invitation-code','invitation-password','invitation-confirm'])$(id).value='';
    try {
      const data=await request('/internal/members/invitation',{username:account,purpose:state.authMode});
      if(epoch!==state.epoch || state.session)return;
      if(typeof data.challenge_id!=='string' || !data.challenge_id || !Number.isFinite(data.expires_in) || data.expires_in<=0 || data.expires_in>600)throw new Error('Invitation delivery could not be verified.');
      state.invitation={username:account,purpose:state.authMode,id:data.challenge_id,expiresAt:Date.now()+data.expires_in*1000};
      $('invitation-fields').hidden=false;$('invitation-message').textContent=data.message || 'Check Slack for your invitation code.';
    } catch(error){if(epoch===state.epoch && !state.session)$('invitation-message').textContent=error.message+(error.status?'':' Delivery is uncertain. Wait before requesting another code.');}
    finally{
      state.authBusy=false;authControls();
      if(epoch===state.epoch && state.invitation && !state.session)$('invitation-code').focus();
    }
  });
  $('invitation-username').addEventListener('keydown',event=>{
    if(event.key!=='Enter' || event.isComposing || event.repeat)return;
    event.preventDefault();
    if(state.authBusy || state.authMode==='login')return;
    if(state.invitation)$('invitation-code').focus();
    else if(!$('send-invitation').disabled)$('send-invitation').focus();
  });
  $('invitation-form').addEventListener('submit',async event=>{
    event.preventDefault();if(state.authBusy)return;
    let payload,invitation=state.invitation;
    try {
      if(!invitation || invitation.username!==username($('invitation-username').value) || invitation.purpose!==state.authMode)throw new Error('Request an invitation code for this username first.');
      if(Date.now()>=invitation.expiresAt)throw new Error('This invitation code expired. Request a new code.');
      const code=$('invitation-code').value.trim();if(!/^[0-9]{6}$/.test(code))throw new Error('Enter the six-digit invitation code from Slack.');
      payload={username:invitation.username,challenge_id:invitation.id,code,password:password($('invitation-password').value,$('invitation-confirm').value),remember:$('invitation-remember').checked};
    }catch(error){notice(error.message,true);return;}
    state.authBusy=true;authControls();['invitation-code','invitation-password','invitation-confirm'].forEach(id=>$(id).value='');notice(state.authMode==='activate'?'Activating account…':'Resetting password…');
    let acknowledged=false;
    try {const data=await request('/internal/members/'+(invitation.purpose==='activate'?'register':'password-reset'),payload);if(data.signed_in!==true)throw new Error('Account activation could not be verified.');acknowledged=true;state.invitation=null;await connect();authChanges?.postMessage('changed');notice('');}
    catch(error){notice(acknowledged?'Password saved. Sign in with your new password to continue.':error.message+(error.status?'':' The result is uncertain. Try signing in with your chosen password before requesting another code.'),true);}
    finally{state.authBusy=false;authControls();controls();}
  });
  function passwordEditor(open){
    const ready=state.session?.account?.password_ready;
    $('account-password-form').hidden=!open;
    $('account-edit').textContent=open?'取消':ready?'修改密码':'设置密码';
    $('account-edit').setAttribute('aria-expanded',String(open));
    $('account-username').value=state.session?.account?.username || '';
    ['current-password','account-password','account-confirm'].forEach(id=>$(id).value='');
    $('account-message').textContent='';
  }
  $('account-edit').addEventListener('click',()=>{
    if(!state.session || $('account-edit').disabled)return;
    const open=$('account-password-form').hidden;
    passwordEditor(open);
    if(open)$(state.session.account?.password_ready?'current-password':'account-username').focus();
  });
  function accountFields() {
    const account=state.session?.account || {username:null,password_ready:false};
    $('profile-login').textContent=account.password_ready?'登录名 · '+account.username:'尚未设置登录密码';
    $('account-username').readOnly=account.password_ready;
    $('current-password-field').hidden=!account.password_ready;$('current-password').required=account.password_ready;
    $('save-password').textContent=account.password_ready?'更新密码':'设置密码';
    $('account-note').textContent=account.password_ready?'登录名由管理员管理。密码长度为 6 到 128 个字符。':'请设置登录名和密码。密码长度为 6 到 128 个字符。';
    passwordEditor(false);
    profileControls();
  }
  $('account-password-form').addEventListener('submit',async event=>{
    event.preventDefault();if($('account-password-form').hidden || !state.session || state.accountBusy || (state.intent && (!state.intent.terminal || state.intent.needsRefresh)))return;
    let payload;try{payload={username:username($('account-username').value),password:password($('account-password').value,$('account-confirm').value)};if(state.session.account?.password_ready)payload.current_password=$('current-password').value;}catch(error){$('account-message').textContent=error.message;return;}
    state.accountBusy=true;controls();$('account-message').textContent='正在保存…';['current-password','account-password','account-confirm'].forEach(id=>$(id).value='');
    let acknowledged=false;
    try{const data=await request('/internal/members/password',payload);if(data.signed_in!==true)throw new Error('暂时无法确认密码是否已更新。');acknowledged=true;await connect();authChanges?.postMessage('changed');await navigate(new URL('/internal/members/ui#profile',window.location.origin),{push:true});$('account-message').textContent='密码已保存。';}
    catch(error){$('account-message').textContent=acknowledged?'密码已保存，请重新登录。':error.message+(error.status?'':' 暂时无法确认结果，请先尝试使用新密码登录。');}
    finally{state.accountBusy=false;controls();}
  });
  $('sign-out').addEventListener('click',async()=>{if(state.accountBusy)return;try{await request('/internal/members/logout',{});clear();authChanges?.postMessage('changed');notice('Signed out.');}catch(error){if(state.session)workbench.error(error.message);}});
  async function loadBrowserLogins() {
    if(!state.session || state.accountBusy || browserLoginsBusy)return;
    const epoch=state.epoch,version=++browserLoginsVersion;
    const current=()=>epoch===state.epoch && version===browserLoginsVersion;
    browserLoginsBusy=true;controls();$('browser-logins-message').textContent='正在读取登录记录…';$('browser-logins-list').replaceChildren();
    try {
      const result=await request('/internal/members/session?view=logins',undefined,'GET');if(!current())return;
      if(!Array.isArray(result.sessions) || result.sessions.length<1 || result.sessions.length>21 || result.sessions[0].current!==true || typeof result.has_more!=='boolean' || result.sessions.some((item,index)=>item.current!==(index===0) || !Number.isFinite(Date.parse(item.issued_at)) || !Number.isFinite(Date.parse(item.expires_at))))throw new Error('暂时无法核实登录记录。');
      if(result.has_more && result.sessions.length===1)throw new Error('暂时无法核实登录记录。');
      const zone=state.session.actor.timezone || 'UTC',clock=window.arisClockLabel(zone);
      const list=el('ul',undefined,'login-history');
      for(const item of result.sessions){
        const row=el('li'),start=el('time','登录于 '+clock.format(item.issued_at)),end=el('time','到期于 '+clock.format(item.expires_at),'muted');
        start.dateTime=item.issued_at;end.dateTime=item.expires_at;
        row.append(el(item.current?'strong':'span',item.current?'当前浏览器':'其他登录'),start,end);
        list.append(row);
      }
      $('browser-logins-list').replaceChildren(list);
      $('browser-logins-message').textContent=timezoneLabel(zone)+' · '+(result.has_more?'仅列出当前浏览器和最近 20 次其他登录。退出其他登录会对所有其他有效登录生效。':result.sessions.length===1?'只有当前浏览器已登录。':'共 '+result.sessions.length+' 个有效登录');
    }catch(error){if(current())$('browser-logins-message').textContent=error.message;}
    finally{if(current()){browserLoginsBusy=false;controls();}}
  }
  $('load-browser-logins').addEventListener('click',loadBrowserLogins);
  $('logout-other-sessions').addEventListener('click',()=>{
    if(!state.session || $('logout-other-sessions').disabled)return;
    logoutOthersEpoch=state.epoch;$('logout-others-progress').textContent='';$('logout-others-dialog').showModal();
  });
  $('cancel-logout-others').addEventListener('click',()=>{if(!state.accountBusy){logoutOthersEpoch=null;$('logout-others-dialog').close();}});
  $('logout-others-dialog').addEventListener('cancel',event=>{if(state.accountBusy)event.preventDefault();else logoutOthersEpoch=null;});
  $('logout-others-dialog').addEventListener('close',()=>{if(!$('logout-others-dialog').open)logoutOthersEpoch=null;});
  $('confirm-logout-others').addEventListener('click',async()=>{
    if(!state.session || state.accountBusy || logoutOthersEpoch!==state.epoch || !$('logout-others-dialog').open)return;
    const epoch=state.epoch;state.accountBusy=true;controls();$('browser-logins-message').textContent='正在退出其他登录…';$('logout-others-progress').textContent='正在退出其他登录…';$('logout-others-dialog').setAttribute('aria-busy','true');
    try {
      const result=await request('/internal/members/logout',{others:true});if(epoch!==state.epoch)return;
      if(result.signed_out_other_sessions!==true || !Number.isSafeInteger(result.revoked_count) || result.revoked_count<0)throw new Error('暂时无法确认结果。');
      $('browser-logins-list').replaceChildren();$('browser-logins-message').textContent=result.revoked_count?'已退出其他登录，当前浏览器保持登录。':'只有当前浏览器已登录。';
    }catch(error){if(epoch===state.epoch)$('browser-logins-message').textContent=error.message+(error.status?'':' 请先刷新登录记录并核对结果。');}
    finally{if(epoch===state.epoch){state.accountBusy=false;logoutOthersEpoch=null;$('logout-others-dialog').setAttribute('aria-busy','false');$('logout-others-dialog').close();controls();}}
  });
  function cacheRow(row, access) {
    const registered=row.registered, slack=row.slack;
    return {id:slack?.external_id || registered.external_id,user:registered?.user_id || null,name:slack?.display_name || registered.profile.display_name,profile:registered?.profile || {display_name:slack.display_name,timezone:slack.timezone || state.session.actor.timezone,email:null},status:registered?.status || 'unregistered',slackDeleted:slack?.deleted ?? null,eligible:registered || (slack?.deleted===false && slack?.is_bot===false && slack?.is_app_user!==true),mappings:registered?.mappings || [],role:access?.role || 'member',bindings:access?.bindings || [],revoked_when_member:access?.revoked_when_member || [],login_username:access?.login_username || null,password_ready:access?.password_ready===true,revision:state.revision};
  }
  function rememberMemberList() {
    const cached=memberLists.get(state.source);
    if(!cached)return;
    cached.page=[...state.page];
    cached.rows=state.page.map(id=>state.rows.get(id));
    cached.next=state.next;
    cached.revision=state.revision;
    cached.filter=$('filter').value;
    cached.activeOnly=$('active-only').checked;cached.activation=$('member-activation').value;
  }
  async function load(source, next=false, refresh=false, previousPage=false) {
    if(state.directoryBusy)return false;
    const epoch=state.epoch;
    rememberMemberList();
    const cached=memberLists.get(source);
    const previous=[...(cached?.previous || [])];
    if(previousPage && !previous.length)return false;
    const cursor=next?state.next:previousPage?previous.pop():null;
    if(next)previous.push(cached?.cursor ?? null);
    if(source!==state.source) {
      state.page=[];state.next=null;
      $('filter').value=cached?.filter || '';
      $('active-only').checked=cached?.activeOnly ?? true;
      $('member-activation').value=cached?.activation || '';
    }
    state.source=source;
    if(cached && !next && !refresh && !previousPage) {
      state.page=[...cached.page];state.next=cached.next;state.revision=cached.revision;
      for(const row of cached.rows)state.rows.set(row.id,row);
      state.directoryStatus=cached.status;
      render();
      return true;
    }
    state.directoryStatus='正在读取成员…';
    state.directoryBusy=true;render();
    try {
      if(source==='slack' && !state.session.slack_roster_available) {
        state.directoryStatus='此门户尚未配置 Slack 名单。';
        memberLists.set(source,{status:state.directoryStatus});
        rememberMemberList();
        render();
        return true;
      }
      const data=source==='slack'
        ? await request('/internal/members/slack-members',{cursor})
        : await request('/internal/members/directory',{after:cursor,limit:20});
      if(epoch!==state.epoch)return false;
      const page=source==='slack'?data.roster:data.directory;
      const priorRevision=state.revision;
      state.revision=page.revision;
      state.next=page.next_cursor;
      const access=new Map(data.access.map(item=>[item.user_id,item]));
      state.page=page.members.map(member=>{
        const item=source==='slack'?member:{registered:member,slack:null};
        const row=cacheRow(item,access.get(item.registered?.user_id));
        state.rows.set(row.id,row);
        return row.id;
      });
      if(source==='registered' && cursor===null) {
        for(const row of state.rows.values())if(row.manual)state.page.push(row.id);
      }
      state.directoryStatus='';
      memberLists.set(source,{status:'',cursor,previous:next || previousPage?previous:[]});
      rememberMemberList();
      render();
      if(state.view==='members' && priorRevision!==state.revision && state.edits.size)notice('成员目录有更新。已保留暂存的变更，核对前请重新读取涉及的成员。');
      return true;
    } catch(error) {
      if(epoch===state.epoch){
        state.directoryStatus=cached?'刷新失败，当前显示上次读取的名单。':'成员名单读取失败。可点击刷新名单重试。';
        render();if(state.view==='members')notice(error.message,true);
      }
      return false;
    } finally {
      if(epoch===state.epoch){state.directoryBusy=false;controls();}
    }
  }
  $('refresh-members').addEventListener('click',()=>{notice('');load(state.source,false,true);});
  function draft(row,key,fallback) {return state.edits.get(row.id)?.[key] ?? fallback;}
  function mappingsFor(row,node) {return row?.mappings.filter(link=>link.node_id===node) || [];}
  function memberAccount(row) {
    if(!row.user)return row.manual?['待登记','reserved']:['未登记','offline'];
    if(!draft(row,'active',row.status==='active'))return ['已停用','danger'];
    return row.password_ready?['已激活','available']:['待激活','reserved'];
  }
  function memberInitials(name) {
    return name.trim().split(/\s+/).slice(0,2).map(part=>Array.from(part)[0]).join('').toUpperCase();
  }
  function visibleMemberRows() {
    return [...document.querySelectorAll('#members-body tr')].filter(row=>!row.hidden);
  }
  function focusMember(id) {
    const row=visibleMemberRows().find(item=>item.dataset.id===id);
    const target=row?.querySelector('.member-manage') || $('members-'+state.source);
    target.focus();
  }
  function render() {
    const slack=state.source==='slack';
    $('member-slack-active').hidden=!slack;
    $('member-activation-label').hidden=slack;
    $('filter').placeholder=slack?'姓名、邮箱或 Slack ID':'姓名、邮箱、登录名、Linux 用户名或 Slack ID';
    for(const source of ['registered','slack']) {
      const tab=$('members-'+source);
      tab.setAttribute('aria-selected',String(source===state.source));
      tab.tabIndex=source===state.source?0:-1;
    }
    $('member-results').setAttribute('aria-labelledby','members-'+state.source);
    const heading=el('tr'),selectAll=el('th');
    selectAll.scope='col';selectAll.append($('select-visible'));
    heading.append(selectAll);
    const mappingHeading=state.session.nodes.length<=2?'映射 · '+state.session.nodes.join(' / '):'Linux 映射';
    const columns=slack
      ? ['显示名 / 邮箱','Slack Member ID','Slack 状态','A.R.I.S. 账户','操作']
      : ['显示名 / 邮箱','Slack ID','登录用户名','角色','登录状态',mappingHeading,'操作'];
    for(const value of columns) {
      const cell=el('th',value);cell.scope='col';heading.append(cell);
    }
    $('members-head').replaceChildren(heading);
    $('members-body').replaceChildren();
    for(const id of state.page) {
      const row=state.rows.get(id),tr=el('tr');
      const name=draft(row,'display_name',row.profile.display_name);
      const email=draft(row,'email',row.profile.email || '');
      tr.dataset.id=id;tr.dataset.search=[name,row.name,id,email].join(' ').toLowerCase();
      const enabled=draft(row,'active',row.status==='active');
      tr.dataset.inactive=String(slack?row.slackDeleted!==false:row.user && !enabled);
      tr.dataset.activation=!row.user?'unregistered':!enabled?'suspended':row.password_ready?'ready':'pending';
      const check=el('input');
      check.type='checkbox';check.checked=state.selected.has(id);
      check.setAttribute('aria-label','选择 '+name);
      check.addEventListener('change',()=>{
        if(check.checked)state.selected.add(id);else state.selected.delete(id);
        controls();
      });
      const selectCell=el('td');
      if(row.eligible)selectCell.append(check);
      const who=el('td'),identity=el('div',undefined,'member-identity'),info=el('div');
      const avatar=el('span',memberInitials(name),'aris-avatar');
      avatar.setAttribute('aria-hidden','true');
      info.append(el('strong',name,'member-name'));
      if(email)info.append(el('small',email,'muted'));
      identity.append(avatar,info);who.append(identity);
      tr.append(selectCell,who,el('td',id,'member-mono'));
      if(slack) {
        const status=el('td');
        const value=row.slackDeleted===false?['活跃','available']:row.slackDeleted?['非活跃','offline']:['未知','offline'];
        status.append(badge(value));tr.append(status);
      } else {
        const role=el('td'),value=draft(row,'role',row.role);
        role.append(el('span',value==='admin'?'管理员':'成员','member-role '+(value==='admin'?'admin':'')));
        tr.append(el('td',draft(row,'login_username',row.login_username || '—'),'member-mono'),role);
      }
      const account=el('td');account.append(badge(memberAccount(row)));
      if(state.edits.has(id) || row.manual)account.append(el('small','有暂存变更','member-draft'));
      tr.append(account);
      if(!slack) {
        const links=el('td',undefined,'member-mono member-mapping-cell');
        const values=state.session.nodes.map(node=>{
          const existing=mappingsFor(row,node);
          return draft(row,'node:'+node,existing.map(link=>link.os_username).join(', ')) || '—';
        });
        const login=draft(row,'login_username',row.login_username || '');
        tr.dataset.search+=' '+[login,...values].join(' ').toLowerCase();
        links.textContent=values.join(' / ') || '—';
        links.title=state.session.nodes.map((node,index)=>node+' · '+values[index]).join('\n');
        tr.append(links);
      }
      const actions=el('td'),button=el('button',row.user || row.manual?'管理':'登记','member-manage');
      button.type='button';
      button.setAttribute('aria-label',button.textContent+' '+name);
      if(!row.eligible){
        button.classList.add('no-edit');button.title='仅可登记活跃的 Slack 人员账户。';
      }
      button.addEventListener('click',()=>openMemberEditor(row));
      actions.append(button);tr.append(actions);$('members-body').append(tr);
    }
    filterMembers();
  }
  function filterMembers() {
    const query=$('filter').value.trim().toLowerCase();
    const slack=state.source==='slack';
    const activation=slack?'':$('member-activation').value;
    const onlyActive=slack?$('active-only').checked:!activation;
    $('member-filter-reset').hidden=!query && onlyActive;
    for(const row of document.querySelectorAll('#members-body tr')) {
      row.hidden=(onlyActive && row.dataset.inactive==='true') ||
        (Boolean(activation) && activation!=='all' && row.dataset.activation!==activation) ||
        (Boolean(query) && !row.dataset.search.includes(query));
    }
    const count=visibleMemberRows().length;
    const page=(memberLists.get(state.source)?.previous?.length || 0)+1;
    const paged=page>1 || state.next;
    $('member-count').textContent=state.directoryStatus?'':(paged?'第 '+page+' 页 · 本页匹配 ':'')+count+' 人';
    $('members-empty').textContent=state.directoryStatus || (paged?'本页没有匹配项。可翻页或调整筛选。':'没有匹配的成员。请调整搜索词或筛选条件。');
    $('members-empty').hidden=!state.directoryStatus && count>0;
    controls();
  }
  function chooseMemberSource(source) {
    if(state.directoryBusy)return;
    notice('');
    load(source).then(()=>{if(state.view==='members' && state.source===source)$('members-'+source).focus();});
  }
  for(const source of ['registered','slack']) {
    const tab=$('members-'+source);
    tab.addEventListener('click',()=>chooseMemberSource(source));
    tab.addEventListener('keydown',event=>{
      if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;
      event.preventDefault();
      const target=event.key==='Home'?'registered':event.key==='End'?'slack':source==='slack'?'registered':'slack';
      chooseMemberSource(target);
    });
  }
  $('filter').addEventListener('input',filterMembers);
  $('active-only').addEventListener('change',filterMembers);
  $('member-activation').addEventListener('change',filterMembers);
  $('member-filter-reset').addEventListener('click',()=>{
    $('filter').value='';
    if(state.source==='slack')$('active-only').checked=true;
    else $('member-activation').value='';
    filterMembers();$('filter').focus();
  });
  $('select-visible').addEventListener('change',()=>{
    const checked=$('select-visible').checked;
    for(const row of visibleMemberRows()) {
      const id=row.dataset.id;
      if(!state.rows.get(id).eligible)continue;
      if(checked)state.selected.add(id);else state.selected.delete(id);
      row.querySelector('input[type="checkbox"]').checked=checked;
    }
    controls();
  });
  $('clear-selection').addEventListener('click',()=>{
    state.selected.clear();render();$('select-visible').focus();
  });
  for(const [id,key,value] of [['bulk-member','role','member'],['bulk-admin','role','admin'],['bulk-remove','active',false]]) {
    $(id).addEventListener('click',()=>{
      for(const selected of state.selected) {
        if(!state.rows.get(selected).user)continue;
        state.edits.set(selected,{...state.edits.get(selected),[key]:value});
      }
      render();
    });
  }
  $('previous-members').addEventListener('click',()=>load(state.source,false,false,true));
  $('next-page').addEventListener('click',()=>load(state.source,true));

  function editorError(value) {
    const error=$('member-editor-error');
    error.textContent=value;error.hidden=!value;
  }
  function openMemberEditor(row=null) {
    const registered=Boolean(row?.user),mappingInputs=new Map();
    memberEditor={row,mappingInputs};
    $('member-dialog-title').textContent=registered || row?.manual?'管理成员':row?'登记成员':'添加成员';
    $('member-editor-summary').textContent=row?draft(row,'display_name',row.profile.display_name)+' · '+row.id:'使用已核对的 Slack Member ID 登记成员。';
    $('manage-id').value=row?.id || '';$('manage-id').readOnly=Boolean(row);
    $('manage-name').value=row?draft(row,'display_name',row.profile.display_name):'';
    $('manage-email').value=row?draft(row,'email',row.profile.email || ''):'';
    $('manage-username').value=row?draft(row,'login_username',row.login_username || ''):'';
    $('manage-role').value=row?draft(row,'role',row.role):'member';
    $('manage-active').value=registered && !draft(row,'active',row.status==='active')?'suspended':'active';
    $('manage-role').disabled=$('manage-active').disabled=!registered;
    $('member-editor-note').textContent=registered
      ? '停用将撤销登录，历史预约和用量记录会保留。'
      : '新登记账户默认为 Member。设置登录用户名后，成员可在 Slack 获取激活邀请码。';
    const fields=$('manage-mappings');fields.replaceChildren();
    for(const node of state.session.nodes) {
      const existing=mappingsFor(row,node),label=el('label',node),field=el('input');
      field.dataset.node=node;field.autocomplete='off';field.spellcheck=false;
      const aliases=existing.map(link=>link.os_username).join(', ');
      field.value=row?draft(row,'node:'+node,aliases):'';
      field.readOnly=existing.length>1;
      label.append(field);
      if(field.readOnly)label.append(el('small','现有的多个映射会保留。','muted'));
      else mappingInputs.set(node,field);
      fields.append(label);
    }
    editorError('');$('member-dialog').showModal();
    if(!row)$('manage-id').focus();
  }
  function readMemberEditor() {
    const row=memberEditor.row,id=$('manage-id').value.trim();
    const name=$('manage-name').value.trim(),email=$('manage-email').value.trim();
    const entered=$('manage-username').value.trim(), login=entered?username(entered):'';
    if(!name)throw new Error('请输入显示名。');
    if(!row && state.rows.has(id))throw new Error('此成员已在名单中，请通过该行的「管理」或「登记」进入。');
    if(row?.login_username && row.user && !login)throw new Error('请保留当前登录用户名，或输入新的登录用户名。');
    const edits={};
    if(!row || name!==row.profile.display_name)edits.display_name=name;
    if(!row || email!==(row.profile.email || ''))edits.email=email;
    if(!row || login!==(row.login_username || ''))edits.login_username=login;
    for(const [node,input] of memberEditor.mappingInputs) {
      const value=input.value.trim();
      if(/\s/.test(value))throw new Error('Linux 用户名不能包含空格。');
      if(value!==(mappingsFor(row,node)[0]?.os_username || ''))edits['node:'+node]=value;
    }
    if(row?.user && $('manage-role').value!==row.role)edits.role=$('manage-role').value;
    const active=$('manage-active').value==='active';
    if(row?.user && active!==(row.status==='active'))edits.active=active;
    return {id,edits,row:row || {
      id,user:null,name,profile:{display_name:name,timezone:state.session.actor.timezone,email:email || null},
      status:'unregistered',eligible:true,mappings:[],role:'member',bindings:[],
      login_username:login || null,password_ready:false,revision:state.revision,manual:true,
    }};
  }
  $('add-member').addEventListener('click',()=>openMemberEditor());
  for(const id of ['close-member','cancel-member'])$(id).addEventListener('click',()=>$('member-dialog').close());
  $('member-dialog').addEventListener('close',()=>{
    memberEditor=null;$('manage-mappings').replaceChildren();
  });
  $('member-editor').addEventListener('submit',event=>{
    event.preventDefault();
    if(!memberEditor || state.directoryBusy)return;
    const stage=event.submitter?.value==='stage';
    try {
      const {id,edits,row}=readMemberEditor();
      const selected=new Set([id]);
      if(!Object.keys(edits).length && row.user && !state.edits.has(id))throw new Error('没有需要保存的变更。');
      const parameters=stage?null:changes(selected,{row,edits});
      state.rows.set(id,row);
      if(row.manual && state.source==='registered' && !state.page.includes(id))state.page.push(id);
      if(Object.keys(edits).length)state.edits.set(id,edits);else state.edits.delete(id);
      if(row.user && !Object.keys(edits).length)state.selected.delete(id);else state.selected.add(id);
      $('member-dialog').close();render();focusMember(id);
      if(parameters)reviewMemberChanges(selected,parameters);
    } catch(error) {
      editorError(error.message);
    }
  });
  function changes(selected,prepared=null) {
    const result=[];
    for(const id of selected) {
      const row=prepared?.row || state.rows.get(id);if(!row?.eligible)throw new Error('Only verified active human members can be registered.');
      const values=prepared?.edits || state.edits.get(id) || {};
      const chosen=(key,fallback)=>values[key] ?? fallback;
      if(!row.manual && row.revision!==state.revision)throw new Error('请先刷新 '+id+' 所在的名单页。暂存的修改已保留。');
      const profile={display_name:chosen('display_name',row.profile.display_name).trim(),timezone:row.profile.timezone,email:chosen('email',row.profile.email || '').trim() || null};
      if(!profile.display_name)throw new Error('请为 '+id+' 填写显示名称。');
      const loginValue=chosen('login_username',row.login_username || '').trim();
      if(row.user && row.login_username && !loginValue)throw new Error('请为 '+id+' 保留或重新填写登录名。');
      const login=loginValue?username(loginValue):null;
      const mappings=[];
      for(const node of state.session.nodes) {
        const links=mappingsFor(row,node);if(links.length>1)continue;
        const value=chosen('node:'+node,links[0]?.os_username || '').trim();if(value && /\s/.test(value))throw new Error('Linux 用户名不能包含空白字符。');
        if(!row.user){if(value)mappings.push({node_id:node,os_username:value});}
        else {
          if(links[0] && links[0].os_username!==value)result.push({type:'remove_node_user',node_id:node,os_username:links[0].os_username,expected_user_id:row.user});
          if(value && (!links[0] || links[0].os_username!==value || links[0].confidence!=='verified' || links[0].source!=='manual'))result.push({type:'assign_node_user',node_id:node,os_username:value,user_id:row.user,expected_user_id:links[0]?.os_username===value?row.user:null});
        }
      }
      if(!row.user)result.push({type:'register_identity',subject:{provider:'slack',namespace:state.session.workspace_namespace,external_id:id},profile,mappings,...(login?{login_username:login}:{})});
      else {
        const role=chosen('role',row.role),active=chosen('active',row.status==='active'),change={type:'edit_member',user_id:row.user};
        if(profile.display_name!==row.profile.display_name || profile.email!==(row.profile.email || null))change.profile=profile;
        if(active!==(row.status==='active'))change.active=active;
        if(login!==(row.login_username || null))change.login_username=login;
        if(role!==row.role || values.role!==undefined || !row.bindings.some(binding=>binding.role_name===role && binding.scope.type==='global' && binding.scope.id==='*')){change.role=role;change.previous_bindings=row.bindings;}
        if(Object.keys(change).length>2)result.push(change);
      }
    }
    if(!result.length)throw new Error('所选成员没有待保存的修改。');
    if(result.length>30)throw new Error('变更超过 30 项，请分批保存。');
    return result;
  }
  const bookingLabels={
    'reservation.create':'新建预约','reservation.reschedule':'修改预约', 'reservation.extend':'延长预约','reservation.shorten':'缩短预约',
    'reservation.cancel':'取消预约', 'reservation.release':'释放预约',
    'plugin.create_reservation':'新建预约',
  };
  const identityLabels={
    'identity.edit_own_profile':'个人资料',
    'identity.manage_members':'成员变更',
  };
  const reminderLabels={
    'reminder.create_own':'创建提醒','reminder.replace_own':'修改提醒','reminder.cancel_own':'取消提醒',
    'gpu_watch.create_own':'开启空闲提醒','gpu_watch.cancel_own':'取消空闲提醒',
    'plugin.create_reminder':'创建提醒','plugin.create_reminders':'批量创建提醒',
    'plugin.replace_reminder':'修改提醒','plugin.cancel_reminder':'取消提醒',
    'plugin.create_read_subscription':'创建定时查询','plugin.reschedule_read_subscription':'修改定时查询',
    'plugin.stop_read_subscription':'停止定时查询',
  };
  const hasAdminForm=command=>isMaintenance(command) || isAdminReservation(command) || isNodeAccess(command);
  function canReturnToDraft(intent){
    if(!intent || intent.busy || !intent.awaitingUser || intent.commandId || intent.requestedSave || intent.pendingOperation)return false;
    const localBooking=Boolean(bookingLabels[intent.command]);
    return localBooking || hasAdminForm(intent.command) || Boolean(reminderLabels[intent.command] || identityLabels[intent.command]);
  }
  function reviewButtons(command){
    if(isNodeAccess(command) || isAdminReservation(command)){
      $('confirm-review').textContent=isNodeAccess(command)?'确认修改权限':command==='reservation.admin_cancel'?'确认取消预约':'确认释放预约';
      $('withdraw-review').textContent=isNodeAccess(command)?'返回修改':'保留预约';
      return;
    }
    if(isMaintenance(command)){
      $('confirm-review').textContent='确认保存维护日历';
      $('withdraw-review').textContent='返回修改';
      return;
    }
    if(identityLabels[command]){
      $('confirm-review').textContent='确认保存';
      $('withdraw-review').textContent='返回';
      return;
    }
    const reminder=reminderLabels[command];
    if(reminder){
      $('confirm-review').textContent='确认'+reminder;
      $('withdraw-review').textContent=reminder.startsWith('取消')?'保留提醒':
        command==='plugin.stop_read_subscription'?'继续定时查询':'返回';
      return;
    }
    const booking=bookingLabels[command];
    if(!booking)return;
    $('confirm-review').textContent='确认'+booking;
    $('withdraw-review').textContent=command==='reservation.cancel' || command==='reservation.release'
      ? '保留预约' : '返回';
  }
  function begin(command,parameters,selected,reservation=null,policy=null) {
    if(held() || (state.directoryBusy && (command==='identity.manage_members' || isNodeAccess(command))))return;
    clearTimeout(reviewTimer);reviewTimer=null;
    state.intent={command,parameters:structuredClone(parameters),selected:[...selected],users:new Set([...selected].map(id=>state.rows.get(id)?.user).filter(Boolean)),key:crypto.randomUUID(),confirmKey:crypto.randomUUID(),withdrawKey:crypto.randomUUID(),commandId:null,proof:null,busy:false,terminal:false,needsRefresh:false,successApplied:false,pollCount:0,confirmedAt:null,pendingOperation:null,uncertain:false,awaitingUser:true,requestedSave:false};
    state.intent.reviewParameters=structuredClone(parameters);
    state.intent.reservation=reservation;state.intent.policy=policy;
    const reservationChange=command.startsWith('reservation.') || isWorkflowBooking(command);
    const policyChange=command.startsWith('policy.') || isReminder(command) || isReportChange(command) || isNodeAccess(command) || isMaintenance(command) || isWorkflow(command);
    $('review-dialog').lang='zh-CN';
    $('close-review').textContent='关闭';
    $('review-title').textContent=isWorkflow(command)?'确认扩展变更':isReminder(command)?(isSubscription(command)?'确认定时查询':'确认提醒'):isAdminReservation(command)?'确认管理员预约操作':isMaintenance(command)?'确认维护日历':isNodeAccess(command)?'确认节点预约权限':reservationChange?'确认预约变更':isReportChange(command)?(command==='usage.seal_shared_day'?'确认保存共享来源':command==='usage.cancel_report_correction'?'确认停止准备':'确认报告修订'):policyChange?'确认策略变更':identityLabels[command]?'核对'+identityLabels[command]:'核对变更';
    $('confirm-review').textContent='确认变更';
    $('withdraw-review').textContent='取消';
    reviewButtons(command);
    const content=$('review-content');content.replaceChildren();describeReview(content,state.intent,parameters);
    reviewView('confirmation',isWorkflow(command)?'核对扩展内容和所需能力后确认。':isReminder(command)?(isSubscription(command)?'核对查询内容、时间和接收范围后确认。':'核对提醒内容和时间后确认。'):isAdminReservation(command)?'核对成员、GPU 和预约时段后确认。':isMaintenance(command)?'核对范围和维护安排后确认。':isNodeAccess(command)?'核对所选成员和节点后确认。':reservationChange?'核对这笔预约后确认。':command==='usage.seal_shared_day'?'核对所选日期和共享时段后确认。':isReportChange(command)?'核对报告修订后确认。':policyChange?'核对策略及操作范围后确认。':command==='lyra.retry_week_retention'?'确认恢复这项数据整理任务。':'核对以上内容后确认保存。');$('confirm-review').disabled=false;$('withdraw-review').disabled=false;
    $('review-dialog').showModal();controls();
  }
  function reviewMemberChanges(selected,values) {
    begin('identity.manage_members',{expected_revision:state.revision,reason:AUDIT_REASON,changes:values},selected);
  }
  $('review-selected').addEventListener('click',()=>{try{reviewMemberChanges(state.selected,changes(state.selected));}catch(error){notice(error.message,true);}});
  function resetProfileZone(){
    const zone=state.session.actor.timezone,local=Intl.DateTimeFormat().resolvedOptions().timeZone;
    const labels=new Map([['America/Vancouver','温哥华'],['America/Toronto','多伦多'],['America/New_York','纽约'],
      ['America/Los_Angeles','洛杉矶'],['Asia/Shanghai','上海'],['Asia/Tokyo','东京'],['Europe/London','伦敦']]);
    const select=$('profile-zone');
    const zones=new Set([zone,local,'UTC',...labels.keys()]);
    select.replaceChildren(...Array.from(zones).filter(Boolean).map(value=>{
      const label=labels.has(value)?labels.get(value)+' · '+value:value;
      return new Option(label+(value===local?'（本机）':''),value);
    }));
    select.value=zone;
    previewProfileZone();
  }
  function previewProfileZone(){
    const zone=$('profile-zone').value,actor=state.session?.actor;
    if(!actor || !zone)return;
    let example;
    try{
      example=new Intl.DateTimeFormat('zh-CN',{timeZone:zone,month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit',hourCycle:'h23',timeZoneName:'shortOffset'}).format(new Date());
    }catch{
      $('profile-zone-hint').textContent='当前浏览器无法预览此时区。';return;
    }
    $('profile-zone-hint').textContent='时间预览 · '+example+'。'+(zone===actor.timezone?'预约日历和新提醒使用此时区。':'保存后将重新加载工作台，已有预约的实际时间不变。');
  }
  // Populate the full database only on intent to edit, keeping other views light.
  function moreProfileZones(){
    const select=$('profile-zone');
    if(select.children.length>12 || !Intl.supportedValuesOf)return;
    const shown=new Set(Array.from(select.children,item=>item.value));
    select.append(...Intl.supportedValuesOf('timeZone').filter(zone=>!shown.has(zone)).map(zone=>new Option(zone,zone)));
  }
  $('profile-zone').addEventListener('pointerdown',moreProfileZones);
  $('profile-zone').addEventListener('focus',moreProfileZones);
  $('profile-zone').addEventListener('change',()=>{previewProfileZone();profileControls();});
  function profileControls(locked=state.accountBusy || Boolean(state.intent && (!state.intent.terminal || state.intent.needsRefresh))){
    const actor=state.session?.actor,name=$('profile-name').value.trim(),email=$('profile-email').value.trim();
    const zone=$('profile-zone');
    zone.disabled=locked;
    const changed=Boolean(actor && (name!==actor.display_name || email!==(actor.email || '') || zone.value!==actor.timezone));
    $('profile-save').disabled=locked || !changed || !name || !zone.value;
    $('profile-undo').hidden=!changed;
    $('profile-undo').disabled=locked;
  }
  $('profile-form').addEventListener('input',()=>profileControls());
  $('profile-undo').addEventListener('click',()=>{
    if(!state.session || $('profile-undo').disabled)return;
    $('profile-name').value=state.session.actor.display_name;
    $('profile-email').value=state.session.actor.email || '';
    resetProfileZone();profileControls();$('profile-name').focus();
  });
  $('profile-form').addEventListener('submit',event=>{
    event.preventDefault();profileControls();
    if($('profile-save').disabled)return;
    if($('profile-zone').value!==state.session.actor.timezone && (state.edits.size || state.selected.size)){
      notice('更改时区前，请先保存或还原成员修改并取消批量选择。',true);return;
    }
    begin('identity.edit_own_profile',{expected_revision:profileRevision,profile:{display_name:$('profile-name').value.trim(),timezone:$('profile-zone').value,email:$('profile-email').value.trim() || null}},new Set());
  });
  function reviewView(phase,message,error=false,working=false) {
    $('review-dialog').classList.toggle('preparing',phase==='preparing');
    $('review-dialog').classList.toggle('saving',['saving','cancelling'].includes(phase));
    $('review-dialog').setAttribute('aria-busy',String(working));
    $('confirm-review').hidden=phase!=='confirmation';$('confirm-review').disabled=true;
    $('withdraw-review').hidden=phase!=='confirmation';$('withdraw-review').disabled=true;
    reviewNotice(message,error,working);
  }
  function scheduleReview(intent,immediate=false) {
    clearTimeout(reviewTimer);reviewTimer=null;
    if(state.intent!==intent || intent.awaitingUser || (intent.terminal && !intent.needsRefresh))return;
    const delay=immediate?250:Math.min(5000,500*2**Math.min(intent.pollCount++,4));
    reviewTimer=setTimeout(()=>{reviewTimer=null;advanceReview();},delay);
  }
  function savingText(intent) {if(identityLabels[intent.command])return '正在保存'+identityLabels[intent.command]+'…';if(isWorkflow(intent.command))return '正在保存扩展…';if(isReminder(intent.command))return isSubscription(intent.command)?'正在保存定时查询…':'正在保存提醒…';if(isAdminReservation(intent.command))return '正在保存预约变更…';if(isMaintenance(intent.command))return '正在保存维护日历…';if(isNodeAccess(intent.command))return '正在保存节点预约权限…';if(isReportChange(intent.command))return intent.command==='usage.seal_shared_day'?'正在保存共享时段来源…':intent.command==='usage.cancel_report_correction'?'正在停止准备…':'正在保存报告修订…';if(intent.command.startsWith('policy.'))return '正在保存策略变更…';if(intent.command.startsWith('reservation.'))return '正在保存预约…';if(intent.command==='lyra.retry_week_retention')return '正在恢复整理…';return intent.confirmedAt && Date.now()-intent.confirmedAt>=15000?'仍在保存，请稍候…':'正在保存…';}
  function safeTarget(change,intent) {
    if(change.type==='register_identity')return change.subject.provider==='slack' && change.subject.namespace===state.session.workspace_namespace && intent.selected.includes(change.subject.external_id) && change.mappings.every(link=>state.session.nodes.includes(link.node_id));
    if(change.type==='remove_node_user')return intent.users.has(change.expected_user_id) && state.session.nodes.includes(change.node_id);
    if(change.type==='assign_node_user')return intent.users.has(change.user_id) && state.session.nodes.includes(change.node_id);
    return change.type==='edit_member' && intent.users.has(change.user_id);
  }
  function reviewFingerprint(parameters) {
    // The server fills optional no-op defaults and stamps its role-policy version.
    // Every actual value, target, array order and expected revision must still match.
    function ordered(value) {
      if(Array.isArray(value))return value.map(ordered);
      if(value && typeof value==='object')return Object.fromEntries(Object.keys(value).sort().filter(key=>value[key]!==null && !(Array.isArray(value[key]) && !value[key].length)).map(key=>[key,ordered(value[key])]));
      return value;
    }
    const copy=structuredClone(parameters);delete copy.role_policy_fingerprint;
    return JSON.stringify(ordered(copy));
  }
  function describeReview(content,intent,parameters) {
    if(isWorkflowBooking(intent.command)){content.append(el('h3',intent.policy?.title || '确认创建预约'));for(const line of intent.policy?.lines || [])content.append(el('p',line));return;}
    if(isWorkflow(intent.command)){content.append(el('h3',intent.policy?.title || '只读扩展变更'));for(const line of intent.policy?.lines || [])content.append(el('p',line));return;}
    if(isReminder(intent.command)){content.append(el('h3',intent.policy?.title || '本人的提醒'));for(const line of intent.policy?.lines || [])content.append(el('p',line));return;}
    if(intent.command.startsWith('reservation.') && !isAdminReservation(intent.command)) {
      content.append(el('h3',bookingLabels[intent.command]),el('p',intent.reservation?.label || '本人的预约'),el('p',intent.reservation?.window || '请核对原预约时段。'));
      if(intent.command==='reservation.create' && parameters.purpose)content.append(el('p','用途：'+parameters.purpose));
      else if(intent.command==='reservation.reschedule')content.append(el('p','原时段 '+intent.reservation.previousWindow),el('p','确认后将重新核对新时段和额度。未通过时保留原预约。'));
      else if(intent.command==='reservation.shorten')content.append(el('p','原结束时间 '+intent.reservation.previousEnd),el('p','确认后将腾出新结束时间之后的时段。GPU 上的程序不会停止。'));
      else if(intent.command==='reservation.extend'){
        if(intent.reservation?.previousEnd)content.append(el('p','原结束时间 '+intent.reservation.previousEnd));
        content.append(el('p','只延长预约，不会启动或停止 GPU 上的程序。'));
      }
      else content.append(el('p',intent.command==='reservation.cancel'?'取消后，这个预约时段将不再保留。':'释放剩余预约时段；不会停止 GPU 上的程序。'));
    } else if(intent.command.startsWith('policy.') || isReportChange(intent.command) || isNodeAccess(intent.command) || isMaintenance(intent.command) || isWorkflow(intent.command) || isAdminReservation(intent.command)) {
      content.append(el('h3',intent.policy?.title || '策略变更'));
      for(const line of intent.policy?.lines || [])content.append(el('p',line));
    } else if(intent.command==='lyra.retry_week_retention') {
      content.append(el('h3','重试数据整理'),el('p',parameters.node_id+' · '+parameters.week+' 起自然周'),el('p','从已保存的进度继续；所有来源与保留条件会重新检查。'));
    } else if(intent.command==='identity.edit_own_profile') {
      content.append(el('h3','个人资料'),el('p','显示名称  '+parameters.profile.display_name),el('p','邮箱  '+(parameters.profile.email || '未填写')),el('p','账号时区  '+parameters.profile.timezone));
      if(parameters.profile.timezone!==state.session.actor.timezone){
        content.append(el('p','时区将从 '+state.session.actor.timezone+' 切换至 '+parameters.profile.timezone+'。已有预约的实际时间不变。工作台会重新加载，请先保存其他页面的修改。','muted'));
      }
    } else {
      const groups=new Map();
      for(const change of parameters.changes) {
        const user=change.user_id || change.expected_user_id,row=change.type==='register_identity'?state.rows.get(change.subject.external_id):[...state.rows.values()].find(row=>row.user===user);
        const key=change.type==='register_identity'?change.subject.external_id:user;
        if(!groups.has(key))groups.set(key,{row,title:(change.type==='register_identity'?change.profile.display_name:row?.name || user)+(row?.id?' · '+row.id:''),lines:[]});
        const lines=groups.get(key).lines;
        if(change.type==='register_identity') {
          lines.push('登记为普通成员。','显示名称  '+change.profile.display_name,'邮箱  '+(change.profile.email || '未设置'));
          if(change.login_username)lines.push('登录名  '+change.login_username);
          if(!change.mappings.length)lines.push('未关联 Linux 用户名。');
          change.mappings.forEach(link=>lines.push('关联 '+link.node_id+' / '+link.os_username));
        } else if(change.type==='edit_member') {
          if(change.profile)lines.push('显示名称  '+change.profile.display_name,'邮箱  '+(change.profile.email || '未设置'));
          if(change.active===false)lines.push('停用账号并禁止登录，历史记录保留。');
          if(change.active===true)lines.push('恢复账号。该成员可申请邀请码激活账号或重置密码。');
          if(change.login_username)lines.push('登录名  '+change.login_username);
          if(change.role) {
            lines.push('角色改为'+(change.role==='admin'?'管理员':'普通成员')+'。');
            const remove=change.role==='member'?(row?.revoked_when_member || []):change.previous_bindings.filter(binding=>['admin','member'].includes(binding.role_name) && !(binding.role_name===change.role && binding.scope.type==='global' && binding.scope.id==='*'));
            remove.forEach(binding=>lines.push('移除权限  '+binding.role_name+' ('+binding.scope.type+' / '+binding.scope.id+')'));
            const removed=new Set(remove.map(binding=>JSON.stringify(binding)));
            const retained=change.previous_bindings.filter(binding=>!removed.has(JSON.stringify(binding)));
            if(retained.length)lines.push('保留权限  '+retained.map(binding=>binding.role_name+' ('+binding.scope.id+')').join(', '));
          }
        } else if(change.type==='assign_node_user')lines.push('关联 '+change.node_id+' / '+change.os_username);
        else if(change.type==='remove_node_user')lines.push('解除关联 '+change.node_id+' / '+change.os_username);
      }
      for(const group of groups.values()){content.append(el('h3',group.title));const list=el('ul');group.lines.forEach(line=>list.append(el('li',line)));content.append(list);}
    }

  }
  const identitySuccess=command=>(identityLabels[command] || '变更')+'已保存。';
  async function applySavedChanges(intent) {
    intent.needsRefresh=true;
    if(isWorkflowBooking(intent.command)){if(intent.policy?.onSaved)await intent.policy.onSaved();intent.needsRefresh=false;intent.successApplied=true;notice(reservationSuccess(intent));return;}
    if(isWorkflow(intent.command)){if(intent.policy?.onSaved)await intent.policy.onSaved();intent.needsRefresh=false;intent.successApplied=true;notice(workflowSuccess(intent));return;}
    if(isReminder(intent.command)) {
      if(intent.policy?.onSaved)await intent.policy.onSaved();
      intent.needsRefresh=false;intent.successApplied=true;notice(reminderSuccess(intent));
      if(state.view==='shortcuts' && selectedWorkflow()?.manifest.plugin_id==='plugin.aris.own_reminders'){
        void refreshPersonalWorkspace();
      }
      return;
    }
    if(isAdminReservation(intent.command)) {
      if(intent.policy?.onSaved)await intent.policy.onSaved();
      intent.needsRefresh=false;intent.successApplied=true;notice(adminReservationSuccess(intent));return;
    }
    if(isMaintenance(intent.command)) {
      if(intent.policy?.onSaved)await intent.policy.onSaved();
      intent.needsRefresh=false;intent.successApplied=true;notice(maintenanceSuccess(intent));return;
    }
    if(isReportChange(intent.command)) {
      if(intent.policy?.onSaved)await intent.policy.onSaved();
      intent.needsRefresh=false;intent.successApplied=true;notice(reportSuccess(intent.command));return;
    }
    if(intent.command.startsWith('policy.')) {
      ownQuota.invalidate();
      await policyWorkspace.saved(intent);intent.needsRefresh=false;intent.successApplied=true;notice(policySuccess(intent));return;
    }
    if(intent.command.startsWith('reservation.')) {
      if(['reservation.create','reservation.extend','reservation.shorten','reservation.reschedule'].includes(intent.command))resetBookingDialog();
      reservationCursor=null;reservationBack=[];
      await Promise.all([loadReservationPage(),state.view==='shortcuts' && refreshPersonalWorkspace(),state.view==='reservations' && calendar?.load()]);
      intent.needsRefresh=false;intent.successApplied=true;
      notice(reservationSuccess(intent));return;
    }
    if(intent.command==='lyra.retry_week_retention') {
      await refreshRetention();
      intent.needsRefresh=false;intent.successApplied=true;notice('已恢复整理任务，保留上次进度。');
      return;
    }
    if(!intent.successApplied) {
      for(const id of intent.selected){state.edits.delete(id);state.selected.delete(id);}
      memberLists.clear();
      intent.successApplied=true;
    }
    const next=await request('/internal/members/session',undefined,'GET');
    if(accessKey(next)!==accessKey(state.session)){
      clear({checkingSession:true});
      setupSession(next);
      await navigate(localUrl());
      notice(isNodeAccess(intent.command)?'节点预约权限已保存。':identitySuccess(intent.command));
      return;
    }
    rememberSession(next);profileRevision=next.actor.directory_revision;
    configureWorkspace(state.session.actor);
    $('profile-name').value=state.session.actor.display_name;$('profile-email').value=state.session.actor.email || '';
    resetProfileZone();
    accountFields();
    if(state.session.actor.role==='admin') {
      if(intent.command==='identity.edit_own_profile' && state.view!=='members' &&
         !state.directoryBusy && !loadingViews.has('members') && !state.edits.size && !state.selected.size){
        // A profile save needs the new session, not an unrelated roster read.
        // Retire any hidden directory; the next visit must fetch current data.
        memberLists.clear();readyViews.delete('members');
        state.rows.clear();state.page=[];state.next=null;state.directoryStatus='';
        $('members-body').replaceChildren();
        intent.needsRefresh=false;
        notice('个人资料已保存。');
        return;
      }
      if(!await load(state.source,false,true))throw new Error('已保存，正在重新读取成员名单。');
    } else if(!$('members-panel').hidden) {await navigate(new URL('/internal/members/ui#profile',window.location.origin),{push:true});}
    intent.needsRefresh=false;notice(isNodeAccess(intent.command)?'节点预约权限已保存。':identitySuccess(intent.command));
  }
  function policySuccess(intent) {return {'policy.update_quota_settings':intent.outcome?.result?.changed===false?'规则没有变化。':'配额规则已保存并生效。','policy.record_draft':'草稿已保存。','policy.record_historical_review':'审核样本已保存。','policy.approve_source':'本人批准已保存。','policy.revoke_source_approval':'本人批准已撤销。','policy.configure_enforcement':intent.parameters.enabled?'正式配额规则已生效。':'正式配额规则已停用。','policy.publish_shadow':intent.parameters.rollback_to?'试运行已回退到所选版本。':'试运行版本已更新。'}[intent.command] || '策略变更已保存。';}
  function failedMessage(code,intent) {
    if(intent?.command?.startsWith('gpu_watch.'))return {GPU_WATCH_EXISTS:'你已在等待这个节点的空闲提醒，可在列表中查看或取消。',GPU_WATCH_LIMIT:'空闲提醒数量已达上限，请稍后再试。',GPU_WATCH_TIME_INVALID:'请选择 24 小时以内的有效等待期限。',GPU_WATCH_UNAVAILABLE:'空闲提醒服务暂不可用，请稍后重试。',PERMISSION_DENIED:'当前账号无权订阅这个节点的空闲提醒。',NOT_FOUND:'这条空闲提醒已不可用。',CONFLICT:'这条空闲提醒已变化，请重新查看列表。'}[code] || '空闲提醒未能保存，请稍后重试。';
    if(isWorkflow(intent?.command))return {PLUGIN_CHANGED:'扩展版本或状态已变化，请刷新列表后核对。',PERMISSION_DENIED:'当前账号没有扩展管理权限。',PLUGIN_PERMISSION_NOT_APPROVED:'当前宿主不支持此扩展需要的能力。',PLUGIN_LIMIT:'扩展数量已达上限。',VALIDATION_ERROR:'请核对清单内容、版本号和所需能力。'}[code] || '扩展未能保存，请稍后重试。';
    if(isSubscription(intent?.command))return {PLUGIN_CHANGED:'快捷查询已变化，请重新安排。',PERMISSION_DENIED:'当前账号没有这项查询或投递权限。',SUBSCRIPTION_TIME_INVALID:'请选择至少一分钟后、366 天以内的时间。',SUBSCRIPTION_LIMIT:'已有二十个当前计划，请先停止不需要的计划。',CONFLICT:'计划已变化，请刷新后重新核对。',NOT_FOUND:'这项计划已不可用。'}[code] || '定时查询未能保存，请重试。';
    if(isReminder(intent?.command))return {PLUGIN_CHANGED:'扩展已变化，请重新生成提醒建议。',PLUGIN_PROPOSAL_EXPIRED:'提醒建议已过期，请重新生成。',PLUGIN_PROPOSAL_INVALID:'请重新生成这条提醒建议。',CONFLICT:'提醒已变化或已开始投递，请刷新列表核对。',PERMISSION_DENIED:'当前账号暂不能使用个人提醒。',NOT_FOUND:'这条提醒已不可用。',REMINDER_TIME_INVALID:'请选择至少一分钟后、366 天以内的时间。',REMINDER_LIMIT:'待提醒数量已达上限，请先取消不需要的提醒。'}[code] || '提醒未能保存，请稍后重试。';
    if(isAdminReservation(intent?.command))return {CONFLICT:'预约已变化，请重新打开列表核对。',PERMISSION_DENIED:'当前账号无权管理这笔预约。',NOT_FOUND:'这笔预约已不可用。'}[code] || '预约未能修改，请重新核对当前记录。';
    if(isMaintenance(intent?.command))return {CONFLICT:'日历或设备已变化，请重新打开维护日历核对。',PERMISSION_DENIED:'当前账号无权管理维护日历。',VALIDATION_ERROR:'请核对时间范围和维护时段。'}[code] || '维护日历未能保存，请稍后重试。';
    if(isNodeAccess(intent?.command))return {CONFLICT:'成员权限已变化，请重新打开节点权限核对。',PERMISSION_DENIED:'当前账号无权管理节点预约权限。',CONFIGURATION_ERROR:'现有预约角色需要核对，权限保持不变。',VALIDATION_ERROR:'请核对所选成员、账户状态和节点。'}[code] || '节点预约权限未能保存，请稍后重试。';
    if(isReportChange(intent?.command))return {CONFLICT:'报告版本已变化，请重新打开报告核对。',REPORT_SOURCE_CHANGED:'新的资料已到达，请重新准备这一天。',PERMISSION_DENIED:'当前账号没有报告修订权限。'}[code] || '报告修订未能保存，原报告仍可使用。';
    if(intent?.command.startsWith('policy.'))return {CONFLICT:'策略或审核状态已变化，请刷新后重新核对。',PERMISSION_DENIED:'当前账号没有此项策略权限。',POLICY_REVIEW_INCOMPLETE:'当前审核样本或批准尚未满足要求。',POLICY_REVIEW_EXPIRED:'审核样本或批准已过期，请重新核对。',POLICY_NOT_SUPPORTED:'这类规则暂未接入试运行。',VALIDATION_ERROR:'部分策略参数无效，请核对后重试。'}[code] || '策略变更未能保存，请稍后重试。';
    if(isWorkflowBooking(intent?.command) && ['PLUGIN_CHANGED','PLUGIN_PROPOSAL_EXPIRED','PLUGIN_PROPOSAL_INVALID'].includes(code))return '预约建议已过期或扩展已变化，请重新生成后核对。';
    if(intent?.command==='reservation.shorten')return {CONFLICT:'预约已变化或新结束时间已过，请重新核对。',PERMISSION_DENIED:'当前账号无权缩短这笔预约。',NOT_FOUND:'找不到这笔预约。'}[code] || '预约未能缩短，请刷新后重试。';
    if(['reservation.create','reservation.extend','reservation.reschedule','plugin.create_reservation'].includes(intent?.command))return {CONFLICT:'时段冲突或预约已变化，请重新核对。',GPU_QUOTA_REACHED:'已核实用量已达到该节点本周额度。仍可预约下一自然周。',QUOTA_NOT_READY:'用量或规则正在更新，暂时无法确认剩余额度，请稍后重试。',CONCURRENT_GPU_LIMIT_REACHED:'这会超过同时预约的 GPU 数量上限，请减少重叠预约或换个时段。',PERMISSION_DENIED:'当前账号无权执行这项预约操作。',NOT_EVALUATED:'当前可预约时间尚未开放，请联系管理员。',STALE_DATA:'设备状态尚未确认，请稍后再试。',POLICY_REJECTED:'这个时段不符合当前预约规则。',NOT_FOUND:'设备或本人的预约已不可用。'}[code] || '预约未能保存，请稍后重试。';
    if(intent?.command.startsWith('reservation.'))return code==='CONFLICT'?'预约状态或版本已变化，请刷新后重新核对。':code==='PERMISSION_DENIED'?'当前账号无权修改这笔预约。':code==='NOT_FOUND'?'这笔本人预约已不可用。':'预约未能保存，请刷新记录后重试。';
    if(intent?.command==='lyra.retry_week_retention')return code==='CONFLICT'?'整理状态已变化，请刷新后再试。':code==='PERMISSION_DENIED'?'当前账号无权恢复这项整理任务。':'暂时无法恢复整理任务，请稍后再试。';
    const known={CONFLICT:'资料已变化，请刷新后重新核对。',PERMISSION_DENIED:'当前账号没有修改权限。',VALIDATION_ERROR:'请核对填写的信息。',DEPENDENCY_UNAVAILABLE:'服务暂不可用，请稍后重试。'};
    return '未保存更改。'+(known[code] || '请检查输入后重试。');
  }
  function checkingNotice() {
    return '还未收到保存结果，正在自动核对。可先关闭窗口，稍后点击「查看保存进度」。';
  }
  async function advanceReview() {
    const intent=state.intent;if(!intent || intent.busy || intent.awaitingUser)return;
    clearTimeout(reviewTimer);reviewTimer=null;intent.busy=true;intent.proof=null;
    $('confirm-review').disabled=true;$('withdraw-review').disabled=true;
    try {
      if(!intent.commandId) {
        reviewView('saving',savingText(intent),false,true);
        const data=await request('/internal/commands',{command:intent.command,parameters:intent.parameters},'POST',intent.key);
        intent.commandId=data.outcome?.command_id;
        if(!intent.commandId)throw new Error('The request has not been verified.');
      }
      const data=await request('/internal/commands/'+encodeURIComponent(intent.commandId)+'/review',undefined,'GET');
      const expectedScope=intent.policy?.scope || intent.reservation?.scope || {type:'global',id:'*'};
      if(data.command_id!==intent.commandId || data.outcome.command_id!==intent.commandId || data.request.command!==intent.command || data.request.scope.type!==expectedScope.type || data.request.scope.id!==expectedScope.id){const error=new Error('The canonical request target differs. Confirmation is blocked.');error.localTerminal=isWorkflowBooking(intent.command) || intent.command.startsWith('reservation.') || isReminder(intent.command) || intent.command.startsWith('policy.') || isReportChange(intent.command) || isNodeAccess(intent.command) || isMaintenance(intent.command) || isWorkflow(intent.command);throw error;}
      const parameters=data.request.parameters;
      if((isWorkflowBooking(intent.command) || intent.command.startsWith('reservation.') || isReminder(intent.command) || intent.command.startsWith('policy.') || isReportChange(intent.command) || isNodeAccess(intent.command) || isMaintenance(intent.command) || isWorkflow(intent.command)) && reviewFingerprint(parameters)!==reviewFingerprint(intent.parameters)){const error=new Error('操作内容已变化，已阻止确认。请关闭窗口后重新核对。');error.localTerminal=true;throw error;}
      intent.reviewParameters=structuredClone(parameters);
      if(intent.command==='identity.manage_members' && !parameters.changes.every(change=>safeTarget(change,intent)))throw new Error('The canonical member selection differs. Confirmation is blocked.');
      const signature=JSON.stringify(parameters);
      if(intent.reviewSignature!==signature){const content=$('review-content');content.replaceChildren();describeReview(content,intent,parameters);intent.reviewSignature=signature;}
      const outcome=data.outcome;
      if(['succeeded','failed','expired','cancelled'].includes(outcome.state)) {
        intent.terminal=true;intent.pendingOperation=null;
        if(outcome.state==='succeeded') {
          try {intent.outcome=outcome;await applySavedChanges(intent);reviewView('terminal',isWorkflow(intent.command)?workflowSuccess(intent):isReminder(intent.command)?reminderSuccess(intent):isAdminReservation(intent.command)?adminReservationSuccess(intent):isMaintenance(intent.command)?maintenanceSuccess(intent):isNodeAccess(intent.command)?'节点预约权限已保存。':isReportChange(intent.command)?reportSuccess(intent.command):intent.command.startsWith('policy.')?policySuccess(intent):(isWorkflowBooking(intent.command) || intent.command.startsWith('reservation.'))?reservationSuccess(intent):intent.command==='lyra.retry_week_retention'?'已恢复整理任务，保留上次进度。':identitySuccess(intent.command));}
          catch(error){reviewView('terminal',error.message || '已保存，正在重新加载页面内容。',true,true);}
        } else if(outcome.state==='failed')reviewView('terminal',failedMessage(outcome.code,intent),true);
        else if(outcome.state==='expired')reviewView('terminal','确认已过期，未保存更改。请重新核对。',true);
        else reviewView('terminal',isSubscription(intent.command)?'已取消，未保存定时查询。':'已取消，未保存更改。');
        return;
      }
      if(outcome.state==='queued') {
        intent.confirmedAt ||= Date.now();
        if(intent.pendingOperation?.kind==='confirm')intent.pendingOperation=null;
      }
      if(outcome.state==='awaiting_confirmation' && intent.requestedSave && !intent.pendingOperation) {
        if(reviewFingerprint(parameters)!==intent.consentSignature) {
          intent.requestedSave=false;intent.confirmedAt=null;intent.awaitingUser=true;intent.proof=outcome.proof;$('withdraw-review').textContent='撤回申请';
          reviewView('confirmation','内容有变化，请重新核对后确认。');
          $('confirm-review').disabled=false;$('withdraw-review').disabled=false;
          return;
        }
        intent.pendingOperation={kind:'confirm',proof:outcome.proof};
      }
      if(intent.pendingOperation && ['awaiting_confirmation','queued'].includes(outcome.state)) {
        const operation=intent.pendingOperation;
        reviewView(operation.kind==='withdraw'?'cancelling':'saving',operation.kind==='withdraw'?'正在撤回…':savingText(intent),false,true);
        try {
          const action=operation.kind==='withdraw'?(document.documentElement.dataset.cancelPath || 'withdraw'):operation.kind;
          const path='/internal/commands/'+encodeURIComponent(intent.commandId)+'/'+action;
          await request(path,operation.kind==='confirm'?{proof:operation.proof}:{},'POST',operation.kind==='confirm'?intent.confirmKey:intent.withdrawKey);
        } catch(error) {
          intent.uncertain=true;
          reviewNotice(checkingNotice(),false,true);
        }
        return;
      }
      if(outcome.state==='queued' || intent.confirmedAt) {
        reviewView('saving',savingText(intent),false,true);
      } else if(outcome.state==='awaiting_confirmation') {
        intent.awaitingUser=true;intent.proof=outcome.proof;$('withdraw-review').textContent='撤回申请';
        reviewView('confirmation','核对以上内容后确认保存。');$('withdraw-review').disabled=false;$('confirm-review').disabled=false;
      } else throw new Error('The request state is not yet verified.');
    } catch(error) {
      if(state.intent!==intent)return;
      if(error.localTerminal){intent.terminal=true;reviewView('terminal',error.message,true);return;}
      if(!intent.commandId && !intent.uncertain && [400,401,403,409,422].includes(error.status)) {
        intent.terminal=true;
        reviewView('terminal',failedMessage(error.code,intent),true);
      } else {
        intent.uncertain=true;
        reviewView('checking',checkingNotice(),false,true);
      }
    } finally {
      intent.busy=false;
      if(state.intent===intent){controls();scheduleReview(intent);}
    }
  }
  function operate(kind) {
    const intent=state.intent;if(!intent || intent.busy || intent.terminal || intent.pendingOperation)return;
    if(kind==='withdraw' && !intent.commandId) {
      // The initial review is local. Return directly to the underlying form,
      // retaining the user's edits. Never drop a request with an uncertain result.
      if(canReturnToDraft(intent)){
        $('review-dialog').close();
        return;
      }
      intent.awaitingUser=false;intent.terminal=true;
      reviewView('terminal',isSubscription(intent.command)?'已取消，未保存定时查询。':'已取消，未保存更改。');controls();return;
    }
    intent.awaitingUser=false;intent.pollCount=0;
    if(kind==='confirm') {
      intent.consentSignature=reviewFingerprint(intent.reviewParameters);intent.requestedSave=true;intent.confirmedAt=Date.now();
      if(intent.proof)intent.pendingOperation={kind,proof:intent.proof};
    } else intent.pendingOperation={kind,proof:intent.proof};
    reviewView(kind==='withdraw'?'cancelling':'saving',kind==='withdraw'?'正在撤回…':savingText(intent),false,true);
    advanceReview();
  }
  $('confirm-review').addEventListener('click',()=>operate('confirm'));$('withdraw-review').addEventListener('click',()=>operate('withdraw'));$('close-review').addEventListener('click',()=>$('review-dialog').close());
  $('resume-review').addEventListener('click',()=>{if(!state.intent || !state.session)return;
    $('review-dialog').showModal();controls();
    if(!state.intent.terminal || state.intent.needsRefresh)advanceReview();});
  $('review-dialog').addEventListener('close',()=>{
    if($('review-dialog').open)return;
    const intent=state.intent;
    const returnToForm=canReturnToDraft(intent) && hasAdminForm(intent.command) ? intent.policy?.returnToForm : null;
    if(canReturnToDraft(intent) || (intent?.terminal && !intent.needsRefresh)){
      clearTimeout(reviewTimer);reviewTimer=null;state.intent=null;$('review-content').replaceChildren();
    }
    controls();
    returnToForm?.();
  });

  function overviewMessage(value,error=false) {
    const message=$('general-message');
    message.textContent=value;
    message.hidden=!value;
    message.classList.toggle('error',error);
  }
  const number=new Intl.NumberFormat('zh-CN',{maximumFractionDigits:1});
  const percent=value=>value===null?'—':number.format(value)+'%';
  const memory=(used,total,units)=>used===null || total===null?'—':number.format(used/units)+' / '+number.format(total/units)+' GB';
  const gpuDigits=new Intl.NumberFormat('zh-CN',{maximumFractionDigits:3});
  function gpuAmount(value){
    if(!Number.isSafeInteger(value) || value<0)return '未知';
    return (value>0 && value<3600000?'< 0.001':gpuDigits.format(value/3600000000))+' GPU 小时';
  }
  const timezoneLabel=zone=>zone==='America/Vancouver'?'温哥华时间':zone;
  function resetPersonalWorkspace() {
    resetReservationBrowser();
    workspaceVersion++;workspaceFieldsVersion++;
    stopWorkspaceRead();stopFieldRead();
    $('personal-workspace').hidden=true;
    $('workspace-detail').hidden=true;
    workspaceCatalog=null;fieldSource=null;preferredQueryNode=null;
    $('workspace-access').hidden=true;$('workspace-access').replaceChildren();
    $('workspace-period').hidden=true;$('workspace-period').replaceChildren();
    $('workspace-workflow').replaceChildren();$('workspace-parameters').replaceChildren();$('workspace-description').textContent='';
    $('workspace-facts').replaceChildren();
    $('workspace-facts').setAttribute('aria-busy','false');
    $('workspace-status').textContent='';
    $('workspace-refresh').disabled=false;subscriptions?.controls();
  }
  function workspaceCard(title) {
    const card=el('section',undefined,'workspace-fact');
    card.append(el('h3',title));
    return card;
  }
  function workspaceUnavailable(card,section) {
    const messages={access_denied:'当前账号没有此项查看权限。',not_enabled:'此项暂未启用。',deadline:'读取超时，请重试。',unavailable:'暂时无法读取，请重试。',input_unavailable:'依赖查询没有返回所需参数，请调整配置。'};
    card.append(el('p',messages[section?.reason] || messages.unavailable,'muted small'));
    return card;
  }
  function idleAlert(hardware,current=()=>true) {
    const epoch=state.epoch,nodeId=hardware.node_id;
    const allowed=()=>state.epoch===epoch && current() && state.session?.gpu_watch_nodes?.includes(nodeId);
    if(!gpuWatches || !allowed() || hardware.status!=='ONLINE' || hardware.telemetry_status!=='CURRENT' ||
        !hardware.gpus.length || !hardware.gpus.every(gpu=>gpu.state==='busy'))return null;
    const watch=el('button','空闲时提醒我','quiet node-watch');
    watch.type='button';
    watch.setAttribute('aria-label',nodeId+' 有 GPU 空闲时提醒我');
    watch.addEventListener('click',()=>{if(allowed())gpuWatches.open(nodeId);});
    return watch;
  }
  function workspaceHardware(section,liveQuery) {
    const card=workspaceCard('GPU 状态');
    if(!section?.facts)return workspaceUnavailable(card,section);
    const facts=section.facts, fresh=facts.status==='ONLINE' && facts.telemetry_status==='CURRENT';
    card.append(el('strong',facts.status==='ONLINE'?'在线':facts.status==='OFFLINE'?'离线':'状态待确认','workspace-value'));
    if(!fresh || !facts.gpus.length){
      card.append(el('p','暂无最新采样，无法判断 GPU 是否空闲。','muted small'));
    }else if(liveQuery && state.view==='shortcuts' && state.session?.nodes?.includes(facts.node_id)){
      const epoch=state.epoch;
      const current=()=>epoch===state.epoch && liveQuery() && state.view==='shortcuts' && state.session?.nodes?.includes(facts.node_id);
      const devices=el('div',undefined,'workspace-devices');
      for(const gpu of facts.gpus){
        const row=el('button',undefined,'workspace-device');
        row.type='button';
        row.setAttribute('aria-label',facts.node_id+' GPU '+gpu.index+' · '+gpuStates[gpu.state][0]+' · 查看详情');
        row.append(el('span','GPU '+gpu.index),badge(gpuStates[gpu.state]),el('span','›','gpu-next'));
        row.addEventListener('click',()=>{if(current())showGpu(facts,gpu);});
        devices.append(row);
      }
      card.append(devices);
      const watch=idleAlert(facts,current);
      if(watch)card.append(watch);
    }else{
      const counts=Object.entries(gpuStates).map(([key,[label]])=>{
        const count=facts.gpus.filter(gpu=>gpu.state===key).length;
        return count?count+' 张'+label:'';
      });
      card.append(el('p',counts.filter(Boolean).join(' · '),'muted small'));
    }
    return card;
  }
  function workspaceUsage(section) {
    const card=workspaceCard('我的已记录用量');
    if(!section?.facts)return workspaceUnavailable(card,section);
    const facts=section.facts;
    card.append(el('strong',gpuAmount(facts.recorded_microseconds),'workspace-value'));
    card.append(el('p',(facts.period==='today'?'今天':'本周')+' · '+timezoneLabel(facts.timezone),'muted small'));
    const link=el('a','查看使用明细');link.href='/internal/usage/ui#records?'+new URLSearchParams({node:facts.node_id,period:facts.period});card.append(link);
    workspaceCalendarLink(card,facts.node_id,'查看本周额度');
    return card;
  }
  function workspaceSlotLink(card,node,current){
    const epoch=state.epoch;
    const available=()=>calendar && current?.() && epoch===state.epoch && state.view==='shortcuts' &&
      state.session?.reservation_history_available && state.session.nodes.includes(node) &&
      state.session.reservation_booking?.create_nodes.includes(node);
    if(!available())return;
    const link=el('button','找 '+node+' 预约空档','quiet workspace-slots');
    link.type='button';
    link.addEventListener('click',()=>{
      if(!available() || held() || !calendar.focusNode(node,{find:true}))return;
      return navigate(new URL('/internal/members/ui#reservations',window.location.origin),{push:true,focus:true});
    });
    card.append(link);
  }
  function workspaceCalendarLink(card,node,label) {
    if(state.view==='shortcuts' && calendar && state.session?.reservation_history_available && state.session.own_quota_nodes?.includes(node)){
      const epoch=state.epoch,version=workspaceVersion;
      const quota=el('button',label,'quiet');
      quota.type='button';
      quota.addEventListener('click',()=>{
        if(state.epoch!==epoch || state.view!=='shortcuts' || version!==workspaceVersion || !calendar.focusNode(node))return;
        void navigate(new URL('/internal/members/ui#reservations',window.location.origin),{push:true,focus:true});
      });
      card.append(quota);
    }
  }
  function workspaceSavedReport(section) {
    const facts=section?.facts,weekly=facts?.assessment_scope==='saved_personal_week' || section?.tool==='lyra.reports.weekly.mine';
    const card=workspaceCard(weekly?'我的已保存周报':'我的已保存日报');
    if(!facts)return workspaceUnavailable(card,section);
    const report=facts.report,zone=timezoneLabel(facts.timezone || report?.timezone);
    let range=weekly?facts.week:facts.day;
    if(weekly){
      const sunday=new Date(facts.week+'T12:00:00Z');
      if(sunday.toJSON()?.slice(0,10)===facts.week && Number.isFinite(sunday.getTime())){
        sunday.setUTCDate(sunday.getUTCDate()+6);
        range+=' – '+sunday.toISOString().slice(0,10);
      }
    }
    card.append(el('p',[facts.node_id,range,zone].filter(Boolean).join(' · '),'muted small'));
    if(facts.state==='not_saved' || !report){card.append(el('p','该时段尚未保存本人汇总，不代表用量为零。','muted small'));return card;}
    const recorded=report.recorded_microseconds,total=report.total_usage_microseconds;
    const gap=report.retained_gap_microseconds,sessionTime=report.session_microseconds;
    const metrics=el('div',undefined,'workspace-totals');
    function metric(name,value){
      const group=el('div');
      group.append(el('span',name,'muted small'),el('strong',gpuAmount(value),'workspace-value'));
      metrics.append(group);
    }
    metric('已记录用量',recorded);
    if(total!=null && total!==recorded)metric('完整用量',total);
    if(gap!=null || sessionTime!=null){
      if(gap!==0)metric('核实短空档',gap);
      if(gap!==0 || sessionTime!==recorded)metric('会话占用',sessionTime);
    }
    card.append(metrics);
    const coverage={complete:'完整覆盖',partial:'部分覆盖',unknown:'覆盖待确认'};
    const note=[coverage[report.coverage] || '覆盖待确认'];
    if(total==null)note.push('完整用量未知，仅显示已核实部分');
    if(gap===0 && sessionTime===recorded && recorded!=null)note.push('无核实短空档，会话占用与记录相同');
    card.append(el('p',note.join(' · '),'muted small'));
    const savedLink=window.arisReportLink(state.session?.usage_access,facts) ||
      (!weekly && window.arisRecentDayLink(state.session?.usage_access,facts,state.session?.actor.timezone));
    if(savedLink)card.append(savedLink);

    return card;
  }
  function workspaceQuota(section,remember) {
    const card=workspaceCard('我的当前周额度'),body=el('div');
    if(!section?.facts || !ownQuota.renderInto(body,section.facts))return workspaceUnavailable(card,section);
    card.append(body);
    if(remember?.(section.facts))workspaceCalendarLink(card,section.facts.node_id,'查看 '+section.facts.node_id+' 预约日历');
    return card;
  }
  function workspaceReminders(section,current){
    const card=workspaceCard('我的待办提醒');
    if(!section?.facts)return workspaceUnavailable(card,section);
    const facts=section.facts;
    const actionable=current && state.session.reminders_available;
    function action(label,row){
      const button=el('button',label,'quiet');
      button.type='button';
      button.setAttribute('aria-controls','reminders-dialog');
      button.addEventListener('click',()=>{
        if(current() && state.view==='shortcuts' && !held())return reminders.fromShortcut(row);
      });
      return button;
    }
    if(!facts.reminders.length)card.append(el('p','当前没有待办提醒。','muted small'));
    if(actionable)card.append(action('新建提醒'));
    for(const row of facts.reminders){
      const time=window.arisClockLabel(row.repeat?.rule.timezone || state.session.actor.timezone).format(row.due_at);
      const statuses={scheduled:'等待提醒',cancelled:'已取消',expired:'已过期',dispatching:({delivered:'已送达',failed:'未送达',uncertain:'投递待核对'}[row.delivery] || '发送中')};
      const item=el('div',undefined,'workspace-reminder');
      item.append(el('p',row.text,'reminder-body'),el('p',time+' · '+(statuses[row.state] || '状态待核对'),'muted small'));
      if(row.repeat)item.append(el('p',window.ARISReminderRuleText(row.repeat),'muted small'));
      if(actionable && row.state==='scheduled')item.append(action('修改',row));
      card.append(item);
    }
    if(facts.next_cursor)card.append(el('p','仅显示前 20 条，完整列表可在“我的提醒”查看。','muted small'));
    return card;
  }
  function workspaceReservations(section,readAt,liveQuery,agenda=false) {
    const card=workspaceCard(agenda?'当前与未来 · 全部节点':'我的最近预约（全部节点）');
    if(!section?.facts)return workspaceUnavailable(card,section);
    const facts=section.facts, rows=facts.page.reservations;
    const more=agenda && facts.page.next_cursor;
    const browse=el('button',more?'查看完整日程':'查看全部预约','quiet');
    browse.type='button';browse.id='open-reservations';
    browse.addEventListener('click',()=>{if(!liveQuery || liveQuery())return openReservationBrowser(more?'upcoming':'all');});
    if(!rows.length){card.append(el('p',agenda?'目前没有进行中或即将开始的预约。':'还没有预约记录。','muted small'),browse);return card;}
    const labels=new Map(facts.labels.map(label=>[label.gpu_uuid,label]));
    const statuses={pending:'待确认',confirmed:'已预约',active:'使用时段内',cancelled:'已取消',completed:'已结束',rejected:'未获批准',reclaiming:'回收处理中'};
    const list=el('ul',undefined,'workspace-reservations');
    const history=el('ul',undefined,'workspace-reservations'),cutoff=Date.parse(readAt);
    const past=row=>['confirmed','active'].includes(row.status) && Date.parse(row.end_at)<=cutoff;
    const archived=row=>past(row) || ['cancelled','completed','rejected'].includes(row.status);
    const current=rows.filter(row=>!archived(row)).sort((a,b)=>Date.parse(a.start_at)-Date.parse(b.start_at));
    const previous=rows.filter(archived);
    for(const row of [...current,...previous]) {
      const label=labels.get(row.gpu_uuid), item=el('li');
      item.append(el('strong',label?label.node_id+' · GPU '+label.index:'设备编号暂不可用'));
      const start=new Date(row.start_at), end=new Date(row.end_at);
      const options={timeZone:state.session.actor.timezone,month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hourCycle:'h23'};
      item.append(el('span',start.toLocaleString('zh-CN',options)+' – '+end.toLocaleString('zh-CN',options)+' · '+(past(row)?'时段已过':statuses[row.status] || '状态待确认'),'muted small'));
      if(liveQuery && !archived(row)){
        const locate=calendarLocation(row,label,()=>state.view==='shortcuts' && liveQuery());
        if(locate)item.append(locate);
      }
      (archived(row)?history:list).append(item);
    }
    if(current.length)card.append(list);
    else card.append(el('p','近期记录中没有进行中或即将开始的预约。','muted small'));
    if(previous.length){
      const details=el('details',undefined,'workspace-history');
      details.append(el('summary','历史预约（'+previous.length+'）'),history);
      card.append(details);
    }
    card.append(browse);
    if(facts.page.next_cursor){
      card.append(el('p',agenda?'按开始时间展示前 '+rows.length+' 笔。':'此处仅显示最近 '+rows.length+' 条。','muted small'));
    }
    return card;
  }
  function reservationSuccess(intent) {
    return {'reservation.cancel':'预约已取消。','reservation.release':'预约已释放。','reservation.create':'预约已创建。','reservation.extend':'预约已延长。','reservation.shorten':'预约已缩短。','reservation.reschedule':'预约已修改。','plugin.create_reservation':'预约已创建。'}[intent.command];
  }
  function reviewModelReservation(value) {
    const proposal=value.proposal, row=proposal.reservation, label=value.resource_label;
    const zone=state.session.actor.timezone;
    const format=date=>new Date(date).toLocaleString('zh-CN',{timeZone:zone});
    const start=row?.start_at || proposal.parameters.start_at;
    const end=['extend','shorten'].includes(proposal.operation) ? proposal.parameters.new_end_at : row?.end_at || proposal.parameters.end_at;
    begin(proposal.command,proposal.parameters,[],{
      label:label?label.node_id+' · GPU '+label.index:'本人的预约',
      window:format(start)+' – '+format(end)+' · '+zone,
      ...(row && ['extend','shorten'].includes(proposal.operation)?{previousEnd:format(row.end_at)+' · '+zone}:{}),
      ...(proposal.operation === 'create' && label ? {scope:{type:'node',id:label.node_id}} : {}),
    });
  }
  function reviewModelReminder(value) {
    if(value.operation==='replace') {
      const previous=value.reminder,replacement=value.parameters.replacement;
      const describe=row=>{const repeat=row.repeat,zone=repeat?.rule?.timezone || repeat?.timezone || state.session.actor.timezone;return [row.text,new Date(row.due_at).toLocaleString('zh-CN',{timeZone:zone})+' · '+zone,repeat?window.ARISReminderRuleText(repeat):'仅此一次，不重复。'];};
      const lines=['原提醒：',...describe(previous),'更新为：',...describe(replacement),previous.repeat?'本组之后的重复提醒将被以上安排替代，已发送记录保留。':'原待发提醒将被以上安排替代，旧记录保留。'];
      begin(value.command,value.parameters,[],null,{title:'确认修改提醒',scope:{type:'global',id:'*'},lines,onSaved:()=>reminders.refresh()});return;
    }
    const reminder=value.reminder || value.parameters,repeat=reminder.repeat,zone=repeat?.rule?.timezone || repeat?.timezone || state.session.actor.timezone;
    const time=new Date(reminder.due_at).toLocaleString('zh-CN',{timeZone:zone});
    const lines=[reminder.text,time+' · '+zone];if(repeat)lines.push(window.ARISReminderRuleText(repeat));lines.push(value.operation==='create'?'到期后由 Slack bot 私信本人。':repeat?'停止本组之后的重复提醒。':'取消后不会发送这条提醒。');
    begin(value.command,value.parameters,[],null,{title:value.operation==='create'?(repeat?'确认创建重复提醒':'确认创建提醒'):(repeat?'确认停止重复提醒':'确认取消提醒'),scope:{type:'global',id:'*'},lines,onSaved:()=>reminders.refresh()});
  }
  function describeBookingTime(instant){
    return window.arisClockLabel(bookingContext.zone).format(instant);
  }
  function setBookingTime(key,instant) {
    const field=$('booking-'+key);
    field.value=bookingContext.clock.format(instant);
    // Preserve an exact calendar choice even if datetime-local drops seconds.
    bookingContext.initialTimes[key]={value:field.value,instant};
    bookingTime(key);
  }
  function bookingTime(key) {
    const value=$('booking-'+key).value,initial=bookingContext.initialTimes[key];
    const picker=$('booking-'+key+'-fold'),field=$('booking-'+key+'-fold-field');
    let options=bookingContext.times[key];
    if(!options || options.value!==value || options.initial!==initial){
      const choices=bookingContext.clock.candidates(value);
      options=bookingContext.times[key]={value,initial,choices};
      field.hidden=choices.length<2 || (bookingContext.kind==='edit' && !bookingContext.movable && key==='start');
      picker.disabled=field.hidden;
      picker.replaceChildren();
      if(!field.hidden){
        picker.append(new Option('请选择',''),...choices.map(instant=>new Option(describeBookingTime(instant),String(instant))));
        picker.value=initial?.value===value?String(Math.floor(initial.instant/1000)*1000):'';
      }
    }
    if(options.choices.length>1 && !field.hidden){
      if(!picker.value || !options.choices.includes(Number(picker.value)))return new Date(NaN);
      if(initial?.value===value && Number(picker.value)===Math.floor(initial.instant/1000)*1000)return new Date(initial.instant);
      return new Date(Number(picker.value));
    }
    return new Date(initial?.value===value && value?initial.instant:options.choices[0] ?? NaN);
  }
  const bookingLengths=[-60,-30,30,60,120,240];
  function editAccess(label){
    return {
      shorten:Boolean(state.session?.reservation_actions?.includes('shorten')),
      extend:Boolean(state.session?.reservation_booking?.extend_nodes?.includes(label.node_id)),
    };
  }
  function canMoveBooking(row,label){
    return row.status==='confirmed' && new Date(row.start_at).getTime()>Date.now() &&
      state.session.reservation_actions?.includes('cancel') && editAccess(label).extend &&
      state.session.reservation_booking.create_nodes.includes(label.node_id);
  }
  function startChanged(){
    return bookingContext.movable && bookingTime('start').getTime()!==new Date(bookingContext.row.start_at).getTime();
  }
  function durationWindow(){
    if(!bookingContext)return null;
    const {row,label,kind}=bookingContext;
    if(kind==='create' || startChanged())return {base:bookingTime('start'),remaining:state.session.reservation_booking.max_duration_seconds};
    if(!row)return null;
    const base=new Date(row.end_at),start=new Date(row.start_at),access=editAccess(label);
    const remaining=access.extend?state.session.reservation_booking.max_duration_seconds-(base-start)/1000:0;
    return {base,remaining,access,start};
  }
  function canPreset(range,minutes){
    if(minutes>0)return minutes*60<=range.remaining;
    return range.access?.shorten && range.base.getTime()+minutes*60000>Math.max(Date.now(),range.start.getTime());
  }
  function reservationDuration(seconds) {
    return [Math.floor(seconds/3600)+' 小时',Math.floor(seconds%3600/60)+' 分钟',seconds%60+' 秒'].filter(part=>!part.startsWith('0 ')).join(' ');
  }
  function showDuration() {
    const range=durationWindow();
    $('booking-durations').hidden=!range;
    if(!range){$('booking-duration').textContent='';return;}
    const {base,remaining,access}=range,seconds=(bookingTime('end')-base)/1000;
    let summary;
    if(!Number.isFinite(seconds) || (!access && seconds<=0))summary='请选择有效时段';
    else if(access && seconds===0)summary=!access.extend?'仅可缩短预约':!access.shorten?'仅可延长预约':'结束时间未变';
    else if(access && seconds<0)summary=access.shorten?'缩短 '+reservationDuration(-seconds):'仅可延长预约';
    else if(access && !access.extend)summary='仅可缩短预约';
    else summary=(access?'延长 ':'共 ')+reservationDuration(seconds)+(seconds>remaining?' · 超出单次时长上限':'');
    $('booking-duration').textContent=summary;
    $('booking-durations').setAttribute('aria-label',access?'相对原结束时间调整':'选择预约时长');
    for(const minutes of bookingLengths){
      const button=$('booking-duration-'+minutes),amount=Math.abs(minutes);
      button.textContent=(access?(minutes<0?'− ':'+ '):'')+(amount<60?amount+' 分钟':amount/60+' 小时');
      button.hidden=!canPreset(range,minutes);
      button.disabled=!Number.isFinite(base.getTime());
      button.setAttribute('aria-pressed',String(minutes*60===seconds));
    }
  }
  for(const minutes of bookingLengths)$('booking-duration-'+minutes).addEventListener('click',()=>{
    const range=durationWindow();
    if(!range || !canPreset(range,minutes))return;
    const instant=range.base.getTime()+minutes*60000;
    if(!Number.isFinite(instant))return;
    setBookingTime('end',instant);
    if(bookingContext.kind==='create')bookingContext.followDuration=minutes*60000;
    bookingRangeEdited();
  });
  const alternatives=$('booking-alternatives');
  function clearAlternatives(){
    alternatives.hidden=true;alternatives.replaceChildren();
  }
  function bookingRangeEdited(){
    clearAlternatives();
    if(!bookingContext)return;
    if(bookingRead==='devices'){
      // The list depends on the node only. Preserve its request, skip the initial slot check.
      bookingContext.edited=true;
    }else{
      if(bookingRead==='availability'){bookingVersion++;bookingRead=null;bookingContext.read?.abort();}
      $('booking-message').textContent='';
    }
    bookingControls();
  }
  function bookingControls() {
    showDuration();
    const creating=bookingContext?.kind==='create',editing=bookingContext?.kind==='edit';
    const hasDevices=creating && bookingContext.labels.size>0;
    $('booking-start').disabled=!creating && !bookingContext?.movable;
    $('booking-purpose').disabled=!creating;
    $('booking-end').disabled=!bookingContext;
    $('booking-target').disabled=!hasDevices;
    $('check-booking').disabled=Boolean(bookingRead) || !hasDevices;
    const unchanged=editing && !startChanged() && (!bookingContext.row || bookingTime('end').getTime()===new Date(bookingContext.row.end_at).getTime());
    $('review-booking').disabled=Boolean(bookingRead) || unchanged || !(editing || hasDevices);
    $('booking-form').setAttribute('aria-busy',String(Boolean(bookingRead)));
  }
  function resetBookingDialog() {
    bookingContext?.read?.abort();clearAlternatives();
    bookingVersion++;bookingContext=null;bookingRead=null;
    if($('booking-dialog').open)$('booking-dialog').close();
    for(const key of ['start','end']){
      $('booking-'+key+'-fold-field').hidden=true;$('booking-'+key+'-fold').replaceChildren();
    }
    $('booking-form').reset();$('booking-target').replaceChildren();$('booking-message').textContent='';$('booking-resource').textContent='';
    bookingControls();
  }
  function prepareBookingDialog(kind) {
    resetBookingDialog();
    const zone=state.session.actor.timezone;
    const clock=window.arisZonedClock(zone);
    bookingContext={kind,labels:new Map(),initialTimes:{},times:{},zone,clock};
    const editing=kind==='edit';
    $('booking-title').textContent=editing?'修改预约':'新建预约';
    for(const id of ['booking-target-field','booking-start-field','booking-purpose-field'])$(id).hidden=editing;
    $('booking-resource').hidden=!editing;$('check-booking').hidden=editing;
    const maximum=state.session?.reservation_booking?.max_concurrent_gpus;
    $('booking-timezone').textContent='日历和预约时间均为'+timezoneLabel(zone)+(maximum?' · 最多同时预约 '+maximum+' 张 GPU':'');
    $('booking-dialog').showModal();bookingControls();
  }
  function defaultStart(now,rules,earliest,latest){
    const preferred=Math.max(earliest,now+Math.max(rules.min_notice_seconds+60,600)*1000);
    const rounded=Math.ceil(preferred/300000)*300000;
    return rounded<=latest ? rounded : Math.min(latest,Math.ceil(preferred/60000)*60000);
  }
  async function openCreateBooking(selection=null) {
    if(!state.session?.reservation_booking?.create_nodes.length)return;
    prepareBookingDialog('create');const epoch=state.epoch,version=++bookingVersion;
    const current=()=>epoch===state.epoch && version===bookingVersion && $('booking-dialog').open;
    const rules=state.session.reservation_booking,now=Date.now();
    const earliest=Math.max(Math.ceil((now+rules.min_notice_seconds*1000)/1000)*1000,selection?.earliest ?? 0);
    const latest=Math.min(Math.floor((now+rules.max_advance_seconds*1000)/1000)*1000,selection?.latest ?? Infinity);
    const start=new Date(Math.max(earliest,Math.min(selection?.start ?? defaultStart(now,rules,earliest,latest),latest)));
    const repeat=selection?.repeat;
    const end=new Date(Math.min(start.getTime()+rules.max_duration_seconds*1000,selection?.end ?? start.getTime()+(repeat?.duration ?? 3600000)));
    bookingContext.followDuration=end-start;
    if(repeat){
      $('booking-title').textContent='再次预约';
      $('booking-purpose').value=repeat.purpose;
      $('booking-resource').hidden=false;
      $('booking-resource').textContent=repeat.purpose?'已沿用上次的用途和时长，请核对新的开始时间。':'已沿用上次的时长，请核对新的开始时间。';
    }
    setBookingTime('start',start.getTime());setBookingTime('end',end.getTime());
    let check=false;
    bookingContext.read=new AbortController();
    bookingRead='devices';bookingControls();$('booking-message').textContent='正在读取可预约设备…';
    try {
      const result=await request('/internal/members/general',{intent:'reservation_choices'},'POST',null,'application/vnd.aris.workspace+json',bookingContext.read);
      if(!current())return;
      const labels=result.facts.labels.filter(label=>rules.create_nodes.includes(label.node_id) && (!selection || label.node_id===selection.node));
      bookingContext.labels=new Map(labels.map(label=>[label.gpu_uuid,label]));
      $('booking-target').replaceChildren(...labels.map(label=>new Option(label.node_id+' · GPU '+label.index+' · '+label.model,label.gpu_uuid)));
      const selected=selection?.gpuIndex===undefined?null:labels.find(label=>label.index===selection.gpuIndex && (!repeat || label.gpu_uuid===repeat.uuid));
      if(selection?.gpuIndex!==undefined)$('booking-target').value=selected?.gpu_uuid || '';
      check=Boolean(selection?.checkAvailability && selected && !result.facts.truncated && (repeat?end-start===repeat.duration:selection.start===start.getTime() && selection.end===end.getTime()));
      $('booking-message').textContent=result.facts.truncated?'设备列表未完整载入，请按设备编号核对。':labels.length?'保存时会重新核对预约规则和时段冲突。':'当前没有可创建预约的设备。';
      if(selection?.gpuIndex!==undefined && !selected)$('booking-message').textContent='所选 GPU 现已不可预约，请重新选择设备。';
    } catch(error) {if(current())$('booking-message').textContent=error.status===403?'当前账号没有创建预约的权限。':'暂时无法读取设备，请关闭后重试。';}
    finally {if(current()){bookingRead=null;bookingContext.read=null;bookingControls();}}
    if(check && current() && !bookingContext.edited)await checkBooking();
  }
  function openEditBooking(row,label) {
    const access=editAccess(label);
    if(!access.shorten && !access.extend)return;
    prepareBookingDialog('edit');
    bookingContext.row=structuredClone(row);bookingContext.label=structuredClone(label);
    bookingContext.movable=canMoveBooking(row,label);
    $('booking-start-field').hidden=!bookingContext.movable;
    const start=new Date(row.start_at),end=new Date(row.end_at);
    bookingContext.previousWindow=describeBookingTime(start)+' – '+describeBookingTime(end);
    $('booking-resource').textContent=label.node_id+' · GPU '+label.index+' · 原时段 '+bookingContext.previousWindow;
    setBookingTime('start',start.getTime());
    setBookingTime('end',end.getTime());
    bookingControls();
    $(bookingContext.movable?'booking-start':'booking-end').focus();
  }
  function bookingRange() {
    if(!bookingContext || bookingRead)throw new Error('请等待设备读取完成。');
    const editing=bookingContext.kind==='edit',label=editing?bookingContext.label:bookingContext.labels.get($('booking-target').value);
    if(!label)throw new Error('请选择可预约设备。');
    const start=editing && !bookingContext.movable?new Date(bookingContext.row.start_at):bookingTime('start'),end=bookingTime('end');
    if(!Number.isFinite(start.getTime()) || !Number.isFinite(end.getTime())){
      const key=Number.isFinite(start.getTime())?'end':'start';
      throw new Error((key==='start'?'开始时间':'结束时间')+($('booking-'+key+'-fold-field').hidden?
        '无效，请检查日期或避开时钟跳过的时段。':'重复出现，请选择对应时区偏移。'));
    }
    if(end<=start)throw new Error('结束时间需要晚于开始时间。');
    const utc=value=>value.toISOString().replace('.000Z','Z');
    if(editing){
      const row=bookingContext.row,delta=end-new Date(row.end_at);
      if(startChanged()){
        if(!canMoveBooking(row,label))throw new Error('开始时间已不可修改，请重新打开预约。');
        const rules=state.session.reservation_booking,notice=(start.getTime()-Date.now())/1000;
        if(notice<=0 || notice<rules.min_notice_seconds)throw new Error('请选择未来的开始时间，至少提前 '+reservationDuration(rules.min_notice_seconds || 1)+'。');
        if(notice>rules.max_advance_seconds)throw new Error('所选开始时间超出可预约范围。');
        if(end-start>rules.max_duration_seconds*1000)throw new Error('单次最多预约 '+reservationDuration(rules.max_duration_seconds)+'。');
        return {label,start,end,command:'reservation.reschedule',parameters:{reservation_id:row.id,expected_version:row.version,new_start_at:utc(start),new_end_at:utc(end),reason:'Rescheduled by owner from member portal.'}};
      }
      if(!delta)throw new Error('请修改原结束时间。');
      if(end.getTime()<=Date.now())throw new Error('新结束时间需要晚于当前时间。');
      const access=editAccess(label),shorter=delta<0;
      if(shorter && !access.shorten)throw new Error('当前只能延长这笔预约。');
      if(!shorter && !access.extend)throw new Error('当前只能缩短这笔预约。');
      const command=shorter?'reservation.shorten':'reservation.extend';
      const reason=shorter?'Shortened by owner from member portal.':'Extended by owner from member portal.';
      return {label,start,end,command,parameters:{reservation_id:row.id,expected_version:row.version,new_end_at:utc(end),reason}};
    }
    return {label,start,end,command:'reservation.create',parameters:{gpu_uuid:label.gpu_uuid,start_at:utc(start),end_at:utc(end)}};
  }
  function bookingValues() {
    const values=bookingRange();
    if(values.command==='reservation.create'){
      values.parameters.purpose=$('booking-purpose').value.trim();
    }
    return values;
  }
  $('create-reservation').addEventListener('click',()=>openCreateBooking());
  $('overview-reservations').addEventListener('click',()=>openReservationBrowser('upcoming'));
  $('close-booking').addEventListener('click',()=>$('booking-dialog').close());
  $('booking-dialog').addEventListener('close',()=>{if(!$('booking-dialog').open)resetBookingDialog();});
  $('booking-form').addEventListener('input',event=>{
    if(event?.target===$('booking-purpose'))return;
    if(bookingContext?.kind==='create'){
      if(event?.target===$('booking-end') || event?.target===$('booking-end-fold'))bookingContext.followDuration=null;
      if((event?.target===$('booking-start') || event?.target===$('booking-start-fold')) && bookingContext.followDuration>0){
        const end=bookingTime('start').getTime()+bookingContext.followDuration;
        if(Number.isFinite(end))setBookingTime('end',end);
      }
    }
    bookingRangeEdited();
  });
  $('booking-form').addEventListener('submit',event=>{
    event.preventDefault();if(bookingRead)return;try {
      const values=bookingValues();
      begin(values.command,values.parameters,[],{...(bookingContext.kind==='edit'?{previousWindow:bookingContext.previousWindow,previousEnd:describeBookingTime(new Date(bookingContext.row.end_at))}:{}),label:values.label.node_id+' · GPU '+values.label.index,window:describeBookingTime(values.start)+' – '+describeBookingTime(values.end)+' · '+timezoneLabel(bookingContext.zone),scope:values.command==='reservation.create'?{type:'node',id:values.label.node_id}:{type:'global',id:'*'}});
    } catch(error){$('booking-message').textContent=error.message;}
  });
  $('check-booking').addEventListener('click',checkBooking);
  $('booking-target').addEventListener('change',()=>{
    if(bookingContext?.kind!=='create' || bookingRead==='devices')return;
    bookingRangeEdited();
    return checkBooking();
  });
  function offerOtherDevices(values,current){
    const target=$('booking-target');
    alternatives.setAttribute('aria-label','换卡检查相同时段');
    for(const label of bookingContext.labels.values()){
      if(label.node_id!==values.label.node_id || label.gpu_uuid===values.label.gpu_uuid)continue;
      const button=el('button','改查 GPU '+label.index,'quiet');
      button.type='button';
      button.addEventListener('click',()=>{
        if(!current() || bookingRead || !alternatives.contains(button) || target.value!==values.label.gpu_uuid)return;
        target.value=label.gpu_uuid;
        bookingRangeEdited();
        target.focus();
        return checkBooking();
      });
      alternatives.append(button);alternatives.hidden=false;
    }
  }
  function offerLaterTime(start,values,current,rules,now){
    const duration=values.end-values.start;
    if(start>values.start && start>now+rules.min_notice_seconds*1000 &&
       start<=now+rules.max_advance_seconds*1000 && duration<=rules.max_duration_seconds*1000){
      const shift=el('button','改到 '+describeBookingTime(new Date(start))+' 并重新检查','quiet');
      shift.type='button';
      shift.addEventListener('click',()=>{
        if(!current() || bookingRead || !alternatives.contains(shift) ||
           $('booking-target').value!==values.label.gpu_uuid)return;
        setBookingTime('start',start);setBookingTime('end',start+duration);
        bookingContext.followDuration=duration;
        bookingRangeEdited();
        $('booking-start').focus();
        return checkBooking();
      });
      alternatives.setAttribute('aria-label','换卡或调整开始时间');
      alternatives.append(shift);alternatives.hidden=false;
    }
  }
  function overlapHint(result,values,current){
    offerOtherDevices(values,current);
    const {reservation_conflicts:bookings,maintenance_conflicts:maintenance}=result;
    const message=result.reason==='MAINTENANCE_OVERLAP'?'这张 GPU 在所选时段有维护安排。':
      bookings?.total && maintenance?.total?'所选时段同时有预约和维护安排。':'所选时段已有预约。';
    // Overlaps only describe the original range. A later slot always needs its own check.
    if([bookings,maintenance].some(group=>!group || group.truncated ||
      !Array.isArray(group.windows) || group.windows.length!==group.total))return message;
    const overlaps=[...bookings.windows,...maintenance.windows];
    if(!overlaps.length)return message;
    const until=Math.max(...overlaps.map(row=>Date.parse(row.end_at)));
    const now=Date.parse(result.generated_at) || Date.now();
    offerLaterTime(Math.ceil(until/1000)*1000,values,current,result.rules_snapshot || state.session.reservation_booking,now);
    return message;
  }
  function policyHint(result,values,current){
    const rules=result.rules_snapshot || state.session.reservation_booking;
    if(result.reason==='WINDOW_TOO_LONG'){
      return '单次最多预约 '+reservationDuration(rules.max_duration_seconds)+'，请缩短时长。';
    }
    const now=Date.parse(result.generated_at) || Date.now();
    const latest=now+rules.max_advance_seconds*1000;
    if(result.reason==='TOO_FAR_AHEAD')return '目前最晚可选 '+describeBookingTime(new Date(latest))+' 开始。';
    if(result.reason!=='NOTICE_TOO_SHORT')return '这个时段不符合当前预约规则。';
    const start=defaultStart(now,rules,now+rules.min_notice_seconds*1000,Math.floor(latest/1000)*1000);
    offerLaterTime(start,values,current,rules,now);
    return rules.min_notice_seconds?'请至少提前 '+reservationDuration(rules.min_notice_seconds)+' 预约。':'开始时间已过，请选择稍后的时段。';
  }
  async function checkBooking(){
    let values;try {values=bookingRange();}catch(error){$('booking-message').textContent=error.message;return;}
    clearAlternatives();bookingContext.read=new AbortController();
    const epoch=state.epoch,version=++bookingVersion;bookingRead='availability';bookingControls();$('booking-message').textContent='正在检查时段…';
    const current=()=>epoch===state.epoch && version===bookingVersion && $('booking-dialog').open;
    try {
      const result=await request('/internal/members/general',{intent:'reservation_availability',gpu_uuid:values.parameters.gpu_uuid,start_at:values.parameters.start_at,end_at:values.parameters.end_at},'POST',null,'application/vnd.aris.workspace+json',bookingContext.read);
      if(current()){
        const {code,reason}=result.facts;
        const status=$('booking-message');
        if(code==='NOT_FOUND')offerOtherDevices(values,current);
        if(code==='CONFLICT' || (code==='POLICY_REJECTED' && reason==='MAINTENANCE_OVERLAP')){
          status.textContent=overlapHint(result.facts,values,current);
        }else if(code==='POLICY_REJECTED'){
          status.textContent=policyHint(result.facts,values,current);
        }else if(code==='NOT_EVALUATED' && ['MAINTENANCE_NOT_COVERED','MAINTENANCE_UNCONFIGURED'].includes(reason)){
          status.textContent='所选时段的维护安排尚未核对。请换个时段或联系管理员更新维护日历。';
        }else{
          status.textContent={AVAILABLE:'当前可预约；保存时会再次核对。',STALE_DATA:'设备状态尚未确认，请稍后再试。',NOT_EVALUATED:'当前可预约时间尚未开放，请联系管理员。',NOT_FOUND:'所选设备已不可用。'}[code] || '暂时无法确认这个时段。';
        }
      }
    } catch(error){if(current())$('booking-message').textContent='暂时无法检查时段，请稍后重试。';}
    finally {if(current()){bookingRead=null;bookingContext.read=null;bookingControls();}}
  }
  function reservationControls() {
    $('reservation-pages').hidden=!reservationBack.length && !reservationNext;
    $('previous-reservations').disabled=reservationBusy || !reservationBack.length;
    $('next-reservations').disabled=reservationBusy || !reservationNext;
    $('refresh-reservations').disabled=reservationBusy;
    $('reservations-upcoming').setAttribute('aria-pressed',String(upcomingOnly));
    $('reservations-all').setAttribute('aria-pressed',String(!upcomingOnly));
    $('reservation-records').setAttribute('aria-busy',String(reservationBusy));
  }
  function resetReservationBrowser() {
    resetBookingDialog();
    reservationVersion++;reservationCursor=null;reservationNext=null;reservationBack=[];reservationBusy=false;
    reservationRead?.abort();reservationRead=null;upcomingOnly=false;
    $('create-reservation').hidden=!state.session?.reservation_booking?.create_nodes.length;
    $('booking-availability-status').hidden=!state.session?.reservation_booking_unavailable;
    $('reservation-records').replaceChildren();$('reservation-message').textContent='';
    if($('reservation-dialog').open)$('reservation-dialog').close();
    reservationControls();
  }
  function calendarLocation(row,label,valid,fromDialog=false) {
    const start=Date.parse(row.start_at),end=Date.parse(row.end_at);
    const canLocate=()=>calendar && label?.gpu_uuid && label.gpu_uuid===row.gpu_uuid &&
      state.session?.reservation_history_available && state.session.nodes.includes(label.node_id) &&
      row.id && ['confirmed','active'].includes(row.status) && start<end && Date.now()<end;
    if(canLocate()){
      const epoch=state.epoch,locate=el('button','在日历中查看','quiet');
      locate.type='button';
      locate.addEventListener('click',()=>{
        if(epoch!==state.epoch || !valid() || held() || !canLocate())return;
        const changed=$('calendar-node').value!==label.node_id;
        if(!calendar.focusReservation(label.node_id,row))return;
        if(fromDialog)$('reservation-dialog').close();
        if(state.view!=='reservations')return navigate(new URL('/internal/members/ui#reservations',window.location.origin),{push:true,focus:true});
        if(changed)ownQuota.show();
        return calendar.load();
      });
      return locate;
    }
  }
  function reservationRecord(row,label) {
    const record=el('article',undefined,'reservation-record'),summary=el('div',undefined,'reservation-summary');
    const statuses={pending:'待确认',confirmed:'已预约',active:'使用时段内',cancelled:'已取消',completed:'已结束',rejected:'未获批准',reclaiming:'回收处理中'};
    const zone=state.session.actor.timezone;
    const start=Date.parse(row.start_at),end=Date.parse(row.end_at),duration=end-start;
    const date=new Intl.DateTimeFormat('zh-CN',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit'});
    const clock=new Intl.DateTimeFormat('zh-CN',{timeZone:zone,hour:'2-digit',minute:'2-digit',hourCycle:'h23',
      ...(start%60000 || end%60000?{second:'2-digit'}:{}),timeZoneName:'shortOffset'});
    const from=date.format(start),to=date.format(end);
    const offset=t=>clock.formatToParts(t).find(p=>p.type==='timeZoneName').value;
    const full=offset(start-3600000)!==offset(end+3600000);
    const time=t=>clock.formatToParts(t).filter(p=>p.type!=='timeZoneName').map(p=>p.value).join('').trim()+(full?' ('+offset(t)+')':'');
    const interval=from+' '+time(start)+' – '+(from===to?'':to+' ')+time(end);
    summary.append(el('strong',label?label.node_id+' · GPU '+label.index:'设备编号暂不可用'),
      el('span',label?.model || '设备型号暂不可用','muted small'),
      el('span',statuses[row.status] || '状态待确认','reservation-state'));
    record.append(summary,el('p',interval+' · '+reservationDuration(duration/1000),'reservation-time'));
    if(row.purpose)record.append(el('p',row.purpose,'muted reservation-purpose'));
    const version=reservationVersion;
    const actions=reservationActions(row,label,interval+' · '+timezoneLabel(zone),()=>version===reservationVersion && $('reservation-dialog').open);
    const locate=calendarLocation(row,label,()=>version===reservationVersion && $('reservation-dialog').open,true);
    if(locate)actions.append(locate);
    const canRepeat=()=>label && label.gpu_uuid===row.gpu_uuid && ['completed','cancelled'].includes(row.status) &&
      state.session?.reservation_booking?.create_nodes.includes(label.node_id) &&
      duration>0 && duration<=state.session.reservation_booking.max_duration_seconds*1000;
    if(canRepeat()){
      const epoch=state.epoch,repeat=el('button','再次预约','quiet');
      repeat.type='button';
      repeat.addEventListener('click',()=>{
        if(epoch!==state.epoch || version!==reservationVersion || !$('reservation-dialog').open || !canRepeat())return;
        return openCreateBooking({node:label.node_id,gpuIndex:label.index,checkAvailability:true,
          repeat:{duration,purpose:row.purpose,uuid:row.gpu_uuid}});
      });
      actions.append(repeat);
    }
    if(actions.children.length)record.append(actions);
    return record;
  }
  // One local calendar snapshot. No attendees, free text, calendar account or sync.
  async function bookingCalendarFile(row,label,start,end){
    const encoder=new TextEncoder();
    const digest=await crypto.subtle.digest('SHA-256',encoder.encode('aris:booking:'+row.id));
    const uid=Array.from(new Uint8Array(digest,0,16),n=>n.toString(16).padStart(2,'0')).join('');
    const stamp=ms=>new Date(ms).toISOString().slice(0,19).replace(/[-:]/g,'')+'Z';
    const node=label.node_id.replace(/[\x00-\x1f\x7f]/g,' ').replace(/[\\,;]/g,'\\$&');
    const lines=['BEGIN:VCALENDAR','VERSION:2.0','PRODID:-//A.R.I.S.//GPU Reservations//EN',
      'BEGIN:VEVENT','UID:'+uid+'@project-aris.io','DTSTAMP:'+stamp(Date.now()),'SEQUENCE:'+row.version,
      'DTSTART:'+stamp(start),'DTEND:'+stamp(end),'SUMMARY:'+node+' · GPU '+label.index,
      'CLASS:PRIVATE','END:VEVENT','END:VCALENDAR'];
    const folded=[];
    for(const line of lines){
      let part='',bytes=0;
      for(const char of line){
        const length=encoder.encode(char).length;
        if(bytes+length>75){folded.push(part);part=' ';bytes=1;}
        part+=char;bytes+=length;
      }
      folded.push(part);
    }
    return new Blob([folded.join('\r\n')+'\r\n'],{type:'text/calendar;charset=utf-8'});
  }
  function calendarDownload(row,label,start,end,valid){
    const button=el('button','导出日历','quiet'),epoch=state.epoch;
    button.type='button';
    button.title='下载 .ics 文件。预约变更后，已导出的日程不会自动更新。';
    const available=()=>epoch===state.epoch && valid() && end>Date.now();
    button.addEventListener('click',async()=>{
      if(button.disabled || !available())return;
      button.disabled=true;
      try{
        const file=await bookingCalendarFile(row,label,start,end);
        if(!available())return;
        const url=URL.createObjectURL(file),link=document.createElement('a');
        link.download='aris-gpu-'+label.index+'-'+new Date(start).toISOString().slice(0,10)+'.ics';
        link.href=url;
        try{document.body.append(link);link.click();}
        finally{link.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);}
      }catch{
        if(available())button.textContent='重新导出日历';
      }finally{button.disabled=false;}
    });
    return button;
  }
  function reservationActions(row,label,windowLabel,valid=()=>true) {
    const actions=el('div',undefined,'dialog-actions'),now=Date.now();
    const start=new Date(row.start_at).getTime(),end=new Date(row.end_at).getTime();
    if(Number.isSafeInteger(row.version) && row.version>0) {
      for(const action of state.session.reservation_actions || []) {
        const allowed=action==='cancel'?row.status==='confirmed' && now<start:action==='release' && ['confirmed','active'].includes(row.status) && start<=now && now<end;
        if(!allowed)continue;
        const button=el('button',action==='cancel'?'取消预约':'释放预约','quiet');button.type='button';button.dataset.reservationAction=action;
        button.addEventListener('click',()=>valid() && begin('reservation.'+action,{reservation_id:row.id,expected_version:row.version,reason:action==='cancel'?'Cancelled by owner from member portal.':'Released by owner from member portal.'},[],{label:label?label.node_id+' · GPU '+label.index:'本人的预约',window:windowLabel}));
        actions.append(button);
      }
    }
    if(label && Number.isSafeInteger(row.version) && row.version>0 && ['confirmed','active'].includes(row.status) && start<end && now<end){
      const access=editAccess(label);
      if(access.shorten || access.extend){
        const button=el('button','修改预约','quiet');button.type='button';button.dataset.reservationAction='edit';
        button.addEventListener('click',()=>valid() && openEditBooking(row,label));
        actions.append(button);
      }
    }
    if(typeof label?.node_id==='string' && label.node_id && Number.isSafeInteger(label.index) && label.index>=0 &&
       typeof row.id==='string' && row.id && Number.isSafeInteger(row.version) && row.version>0 &&
       ['confirmed','active'].includes(row.status) && start<end && now<end){
      actions.append(calendarDownload(row,label,start,end,valid));
    }
    if(label && state.session.reminders_available && ['confirmed','active'].includes(row.status) && end>=now+120000){
      const upcoming=row.status==='confirmed' && start>=now+120000;
      const kind=upcoming?'开始':'结束',instant=upcoming?start:end,epoch=state.epoch;
      const button=el('button',kind+'提醒','quiet');button.type='button';
      button.addEventListener('click',()=>{
        if(epoch===state.epoch && valid())reminders.fromReservation(label,instant,kind);
      });
      actions.append(button);
    }
    return actions;
  }
  async function loadReservationPage() {
    if(!state.session?.workspace_overview_available || !$('reservation-dialog').open || reservationBusy)return;
    const epoch=state.epoch,version=++reservationVersion;
    const current=()=>state.epoch===epoch && reservationVersion===version && $('reservation-dialog').open;
    const controller=reservationRead=new AbortController();
    reservationBusy=true;reservationNext=null;reservationControls();
    $('reservation-records').replaceChildren();$('reservation-message').textContent='正在读取预约…';
    try {
      const data=await request('/internal/members/general',{intent:'personal_reservations',limit:10,cursor:reservationCursor,upcoming_only:upcomingOnly,...(upcomingOnly?{by_start:true}:{})},'POST',null,'application/vnd.aris.workspace+json',controller);
      if(!current())return;
      const facts=data.facts,labels=new Map(facts.labels.map(label=>[label.gpu_uuid,label]));
      const records=facts.page.reservations.map(row=>reservationRecord(row,labels.get(row.gpu_uuid)));
      $('reservation-records').replaceChildren(...records);
      reservationNext=facts.page.next_cursor;
      $('reservation-message').textContent=records.length?(reservationBack.length || reservationNext?'第 '+(reservationBack.length+1)+' 页 · ':'')+records.length+' 条记录 · '+timezoneLabel(state.session.actor.timezone):upcomingOnly && !reservationBack.length?'目前没有进行中或即将开始的预约。':'没有更多预约记录。';
    } catch(error) {
      if(current())$('reservation-message').textContent=error.status===401?'登录已过期，请重新登录。':error.status===403?'当前账号没有本人预约查看权限。':'暂时无法读取预约，请刷新重试。';
    } finally {if(current()){reservationRead=null;reservationBusy=false;reservationControls();}}
  }
  function openReservationBrowser(filter='all') {
    resetReservationBrowser();
    upcomingOnly=filter==='upcoming';
    $('reservation-dialog').showModal();
    return loadReservationPage();
  }
  $('close-reservations').addEventListener('click',()=>$('reservation-dialog').close());
  $('reservation-dialog').addEventListener('close',()=>{if(!$('reservation-dialog').open)resetReservationBrowser();});
  $('refresh-reservations').addEventListener('click',()=>{reservationCursor=null;reservationBack=[];loadReservationPage();});
  function switchReservations(upcoming) {
    if(!$('reservation-dialog').open || upcomingOnly===upcoming)return;
    reservationRead?.abort();
    reservationVersion++;reservationBusy=false;reservationCursor=null;reservationBack=[];
    upcomingOnly=upcoming;
    return loadReservationPage();
  }
  $('reservations-upcoming').addEventListener('click',()=>switchReservations(true));
  $('reservations-all').addEventListener('click',()=>switchReservations(false));
  $('next-reservations').addEventListener('click',()=>{if(reservationBusy || !reservationNext)return;reservationBack.push(reservationCursor);reservationCursor=reservationNext;loadReservationPage();});
  $('previous-reservations').addEventListener('click',()=>{if(reservationBusy || !reservationBack.length)return;reservationCursor=reservationBack.pop();loadReservationPage();});
  const commonQueries=new Map([
    ['plugin.aris.personal_overview','个人概览'],['plugin.aris.node_status','GPU 状态'],
    ['plugin.aris.own_agenda','预约日程'],['plugin.aris.own_quota','我的额度'],['plugin.aris.personal_saved_day','日报'],
    ['plugin.aris.personal_saved_week','周报'],['plugin.aris.own_reminders','待办提醒']
  ]);
  function buildQueryNavigation(){
    const row=$('workspace-access'),menu=$('workspace-workflow'),items=workspaceCatalog || [];
    menu.replaceChildren(...items.map(({manifest})=>new Option(manifest.name,manifest.plugin_id)));
    const common=new Set(items.filter(({manifest})=>commonQueries.has(manifest.plugin_id) &&
      manifest.permissions.every(name=>!name.endsWith('_preview'))).map(({manifest})=>manifest.plugin_id));
    row.replaceChildren();row.hidden=common.size<2;
    if(row.hidden)return;
    const epoch=state.epoch;
    function choose(id){
      if(epoch!==state.epoch || items!==workspaceCatalog || $('workspace-detail').hidden ||
         !state.session?.workspace_overview_available || !items.some(item=>item.manifest.plugin_id===id) ||
         menu.value===id)return;
      menu.value=id;
      return switchWorkflow();
    }
    for(const [id,name] of commonQueries){
      if(!common.has(id))continue;
      const button=el('button',name,'quiet');
      button.type='button';button.dataset.query=id;
      button.addEventListener('click',()=>choose(id));
      row.append(button);
    }
    const extras=items.filter(({manifest})=>!common.has(manifest.plugin_id));
    if(!extras.length)return;
    const more=el('select','');
    more.setAttribute('aria-label','其他查询与操作');
    const placeholder=new Option('更多查询与操作','');placeholder.disabled=true;
    more.append(placeholder,...extras.map(({manifest})=>new Option(manifest.name,manifest.plugin_id)));
    more.addEventListener('change',()=>choose(more.value));row.append(more);
  }
  function reflectQuery(selected){
    const row=$('workspace-access');
    if(row.hidden)return;
    const id=selected?.manifest.plugin_id;
    let matched=false;
    for(const button of row.querySelectorAll('button')){
      const pressed=button.dataset.query===id;
      matched ||= pressed;
      button.setAttribute('aria-pressed',String(pressed));
    }
    const more=row.querySelector('select');
    if(more){more.value=matched?'':id || '';more.dataset.active=String(Boolean(more.value));}
  }
  function selectedWorkflow() {
    return workspaceCatalog?.find(item=>item.manifest.plugin_id===$('workspace-workflow').value);
  }
  function scheduledWorkflowSelection() {
    const selected=selectedWorkflow();if(!selected)return null;
    const inputs=Array.from($('workspace-parameters').querySelectorAll('[data-workflow-parameter]'));
    const parameters=Object.fromEntries(inputs.filter(input=>input.value).map(input=>[input.dataset.workflowParameter,input.value]));
    const error=inputs.some(input=>input.required && !input.value)?'请先填写查询参数。':window.ARISWorkflowDateError(selected.manifest,parameters);
    const labels=selected.manifest.parameters.filter(item=>Object.hasOwn(parameters,item.name)).map(item=>item.title+'：'+(item.choice_labels?.[parameters[item.name]] || ({today:'今天',week:'本周'}[parameters[item.name]]) || parameters[item.name]));
    return {...selected,parameters,labels,error};
  }
  function reportPeriods(selected,epoch,version){
    const panel=$('workspace-period');
    panel.hidden=true;panel.replaceChildren();
    const id=selected?.manifest.plugin_id;
    const weekly=id==='plugin.aris.personal_saved_week';
    if(!weekly && id!=='plugin.aris.personal_saved_day')return;
    const input=Array.from($('workspace-parameters').querySelectorAll('[data-workflow-parameter]'))
      .find(field=>field.type==='date' && field.dataset.workflowParameter===(weekly?'week':'day'));
    if(!input)return;
    const zone=state.session.actor.timezone;
    const last=()=>weekly?window.arisCalendarRange(zone,'previous_week')[0]:window.arisCalendarRange(zone,'seven')[1];
    const calendarDate=value=>{
      if(!/^\d{4}-\d{2}-\d{2}$/.test(value))return;
      const date=new Date(value+'T12:00:00Z');
      if(date.toJSON()?.slice(0,10)===value && date.getUTCFullYear()>=1)return date;
    };
    const shift=(value,steps)=>{
      const date=calendarDate(value);
      if(!date)return '';
      date.setUTCDate(date.getUTCDate()+steps*(weekly?7:1));
      return date.getUTCFullYear()>=1 && date.getUTCFullYear()<=9999?date.toISOString().slice(0,10):'';
    };
    function periodButton(label,resolve){
      const button=el('button',label,'quiet');
      button.type='button';
      button.addEventListener('click',()=>{
        if(epoch!==state.epoch || version!==workspaceFieldsVersion || $('workspace-detail').hidden ||
           !state.session?.workspace_overview_available || selectedWorkflow()!==selected)return;
        const date=resolve();
        if(!date || date>last())return;
        input.value=date;
        reflect();
        return refreshPersonalWorkspace();
      });
      return button;
    }
    const presets=(weekly?['上周','上上周']:['昨天','前天']).map((label,back)=>
      periodButton(label,()=>shift(last(),-back)));
    const previous=periodButton(weekly?'前一周':'前一天',()=>shift(input.value,-1));
    const next=periodButton(weekly?'后一周':'后一天',()=>shift(input.value,1));
    function reflect(){
      const latest=last();
      presets.forEach((button,back)=>{
        const value=shift(latest,-back);
        button.title=value+(weekly?' 当周':'');
        button.setAttribute('aria-pressed',String(input.value===value));
      });
      for(const [button,steps] of [[previous,-1],[next,1]]){
        const target=shift(input.value,steps);
        button.disabled=!target || target>latest;
        button.title=button.disabled?'':target;
      }
    }
    if(!input.value)input.value=last();
    input.oninput=reflect;
    if(weekly)input.addEventListener('change',()=>{
      // A committed date identifies its calendar week. Do not rewrite a partially typed date.
      const picked=calendarDate(input.value);
      if(!picked)return;
      picked.setUTCDate(picked.getUTCDate()-(picked.getUTCDay()+6)%7);
      if(picked.getUTCFullYear()<1)return;
      input.value=picked.toISOString().slice(0,10);
      reflect();
    });
    reflect();panel.hidden=false;
    panel.append(previous,next,...presets,el('span',timezoneLabel(zone)+(weekly?' · 选择任意一天查看所在周':''),'muted small'));
  }
  async function workflowFields() {
    stopFieldRead();
    const version=++workspaceFieldsVersion,epoch=state.epoch;
    const selected=selectedWorkflow(),id=selected?.manifest.plugin_id;
    const fields=Object.fromEntries(Array.from($('workspace-parameters').querySelectorAll('[data-workflow-parameter]')).map(input=>[input.dataset.workflowParameter,input.value]));
    // A parameter name alone does not establish that two templates use it for
    // the same purpose. Only the active node is shared by built-in reads.
    if(commonQueries.has(fieldSource?.id) && state.session.nodes.includes(fields.node_id))preferredQueryNode=fields.node_id;
    const same=id && id===fieldSource?.id && selected.fingerprint===fieldSource.fingerprint;
    const previous=same?fields:commonQueries.has(id)?{node_id:preferredQueryNode}:{};
    fieldSource=selected?{id,fingerprint:selected.fingerprint}:null;
    $('workspace-parameters').replaceChildren();subscriptions?.controls();
    reflectQuery(selected);
    $('workspace-description').textContent=commonQueries.has(selected?.manifest.plugin_id)?'':selected?.manifest.description || '';
    $('workspace-refresh').textContent=selected?.manifest.permissions.includes('nova.reservations.create_preview')?'生成预约建议':selected?.manifest.permissions.some(name=>name.startsWith('nova.reminders.') && name.endsWith('_preview'))?'生成提醒建议':commonQueries.has(selected?.manifest.plugin_id)?'刷新结果':'查询';
    const devices=[],reminderChoices=[];
    for(const parameter of selected?.manifest.parameters || []) {
      const device=parameter.input_type==='reservation-device',reminderChoice=parameter.input_type==='own-reminder';
      const weekDate=id==='plugin.aris.personal_saved_week' && parameter.name==='week' && parameter.input_type==='date';
      const label=el('label',weekDate?'选择报告周':parameter.title), input=document.createElement(device || reminderChoice || parameter.choices.length || parameter.name==='node_id'?'select':'input');
      if(parameter.input_type==='datetime-local')label.classList.add('workflow-datetime');
      input.id='workflow-parameter-'+parameter.name;label.htmlFor=input.id;input.dataset.workflowParameter=parameter.name;
      input.required=parameter.default===null;
      if(device){input.append(new Option('正在读取可预约设备…',''));input.disabled=true;devices.push({input,preferred:previous[parameter.name]});}
      else if(reminderChoice){input.append(new Option('正在读取本人待办提醒…',''));input.disabled=true;reminderChoices.push({input,preferred:previous[parameter.name]});}
      else if(input.tagName==='SELECT') {
        const choices=parameter.name==='node_id'?state.session.nodes:parameter.choices;
        const explicit=parameter.default===null && parameter.name!=='node_id';
        input.replaceChildren(...(explicit?[new Option('请选择','')]:[]),...choices.map(value=>new Option(parameter.choice_labels?.[value] || (parameter.name==='period'?({today:'今天',week:'本周'}[value] || value):value),value)));
        if(!choices.length)input.append(new Option('没有可用选项',''));
        const preferred=previous[parameter.name] || parameter.default;
        if(preferred && choices.includes(preferred))input.value=preferred;
      } else {input.type=parameter.input_type || 'text';input.maxLength=parameter.max_length;input.value=previous[parameter.name] || parameter.default || '';}
      label.append(input);$('workspace-parameters').append(label);
    }
    reportPeriods(selected,epoch,version);
    if(devices.length){
      const current=()=>epoch===state.epoch && version===workspaceFieldsVersion && !$('workspace-detail').hidden && selectedWorkflow()?.fingerprint===selected?.fingerprint;
      try{
        const result=await readWorkflowChoices({intent:'reservation_choices'});
        if(!current())return false;
        const labels=result.facts?.labels;
        if(!Array.isArray(labels) || labels.length>100)throw Error('设备目录暂时不可用。');
        for(const {input,preferred} of devices){
          input.replaceChildren(new Option(labels.length?'请选择 GPU':'当前没有已授权的可预约设备',''),...labels.map(label=>new Option(label.node_id+' · GPU '+label.index+' · '+label.model,label.gpu_uuid)));
          if(preferred && labels.some(label=>label.gpu_uuid===preferred))input.value=preferred;
          input.disabled=!labels.length;
        }
        if(!labels.length){$('workspace-status').textContent='当前没有已授权的可预约设备。';return false;}
        if(result.facts.truncated)$('workspace-status').textContent='设备目录仅显示前 100 项，完整目录请查看我的预约。';
      }catch(error){
        if(current()){$('workspace-status').textContent=error.status===401?'登录已过期，请重新登录。':'暂时无法读取可预约设备，请稍后重试。';for(const {input} of devices)input.replaceChildren(new Option('设备目录暂时不可用',''));}
        return false;
      }
    }
    if(reminderChoices.length){
      const current=()=>epoch===state.epoch && version===workspaceFieldsVersion && !$('workspace-detail').hidden && selectedWorkflow()?.fingerprint===selected?.fingerprint;
      try{
        const own=workspaceCatalog.find(item=>item.manifest.plugin_id==='plugin.aris.own_reminders');
        if(!own)throw Error('本人提醒目录暂时不可用。');
        const result=await readWorkflowChoices({intent:'read_workflow',request:{plugin_id:own.manifest.plugin_id,version:own.manifest.version,fingerprint:own.fingerprint,parameters:{}}});
        if(!current())return false;
        const facts=result.tasks?.find(task=>task.tool==='nova.reminders.mine' && task.state==='available')?.fact?.facts;
        if(!Array.isArray(facts?.reminders) || facts.reminders.length>20)throw Error('本人提醒目录暂时不可用。');
        const values=facts.reminders.filter(reminder=>reminder.state==='scheduled'),zone=state.session.actor.timezone;
        for(const {input,preferred} of reminderChoices){
          input.replaceChildren(new Option(values.length?'请选择本人提醒':'当前没有可修改的待办提醒',''),...values.map(reminder=>new Option(reminder.text.slice(0,80)+' · '+new Date(reminder.due_at).toLocaleString('zh-CN',{timeZone:reminder.repeat?.rule.timezone || zone})+(reminder.repeat?' · 重复提醒':''),reminder.id)));
          if(preferred && values.some(reminder=>reminder.id===preferred))input.value=preferred;
          input.disabled=!values.length;
        }
        if(!values.length){$('workspace-status').textContent='当前没有可修改的待办提醒。';return false;}
        if(facts.next_cursor)$('workspace-status').textContent='显示最近 20 条本人待办；更多提醒可在“我的提醒”查看。';
      }catch(error){
        if(current()){$('workspace-status').textContent=error.status===401?'登录已过期，请重新登录。':'暂时无法读取本人待办提醒，请稍后重试。';for(const {input} of reminderChoices)input.replaceChildren(new Option('本人提醒目录暂时不可用',''));}
        return false;
      }
    }
    return true;
  }
  function workspaceBooking(section,proposal,epoch,version,zone='UTC') {
    const card=workspaceCard('预约建议'),preview=proposal?.preview || section.facts,booking=preview?.proposal,label=preview?.resource_label;
    if(!booking){card.append(el('p','当前无法核对这项预约，请检查权限或稍后重试。','muted small'));return card;}
    try{new Intl.DateTimeFormat('zh-CN',{timeZone:zone});}catch{zone='UTC';}
    const start=new Date(booking.parameters.start_at).toLocaleString('zh-CN',{timeZone:zone}),end=new Date(booking.parameters.end_at).toLocaleString('zh-CN',{timeZone:zone});
    const purpose=booking.parameters.purpose?'用途：'+booking.parameters.purpose:'';
    card.append(el('p',label?label.node_id+' · GPU '+label.index+' · '+label.model:'设备尚未确认'),el('p',start+' – '+end+' · '+zone));
    if(purpose)card.append(el('p',purpose));
    const messages={AVAILABLE:'时段预检通过；保存时仍会检查权限、额度、并发和维护。',CONFLICT:'所选时段存在预约或维护冲突。',STALE_DATA:'设备状态尚未确认，请稍后重试。',NOT_EVALUATED:'当前无法核对这个时段。',NOT_FOUND:'当前设备已不可用。'};
    card.append(el('p',messages[booking.assessment.code] || '当前无法核对这个时段。','muted small'));
    if(!proposal || !label)return card;
    const button=el('button','核对并创建预约','quiet');button.type='button';card.append(button);
    let saved=false;
    const current=()=>state.epoch===epoch && workspaceVersion===version && !$('workspace-detail').hidden;
    button.addEventListener('click',()=>{
      if(!current() || saved || state.accountBusy || (state.intent && (!state.intent.terminal || state.intent.needsRefresh)))return;
      if(Date.now()>=new Date(proposal.expires_at).getTime()){$('workspace-status').textContent='预约建议已过期，请重新生成。';button.disabled=true;return;}
      begin(proposal.command,{token:proposal.token},[],null,{
        title:'确认创建预约',scope:{type:'node',id:label.node_id},
        lines:[label.node_id+' · GPU '+label.index+' · '+label.model,start+' – '+end+' · '+zone,purpose,'不会启动或停止 GPU 上的程序。'].filter(Boolean),
        onSaved:()=>{saved=true;button.hidden=true;reservationCursor=null;reservationNext=null;reservationBack=[];if(current())card.append(el('p','预约已创建，可在我的预约查看。','muted small'));},
      });
    });
    return card;
  }
  function workspaceReminder(section,proposal,epoch,version,allowConfirmation=true) {
    const card=workspaceCard('提醒建议');
    if(!section?.facts)return workspaceUnavailable(card,section);
    if(!proposal || proposal.preview.operation!=='create') {card.append(el('p','此入口只能查看建议，请在“我的提醒”创建。','muted small'));return card;}
    const preview=proposal.preview,zone=preview.parameters.repeat?.timezone || state.session.actor.timezone;
    const time=new Date(preview.parameters.due_at).toLocaleString('zh-CN',{timeZone:zone});
    card.append(el('p',preview.parameters.text),el('p',time+' · '+zone,'muted small'),el('p','确认后保存，到期时由 Slack bot 私信本人。','muted small'));
    if(preview.parameters.repeat)card.append(el('p',window.ARISReminderRuleText(preview.parameters.repeat),'muted small'));
    if(!allowConfirmation)return card;
    const button=el('button',preview.parameters.repeat?'核对并创建重复提醒':'核对并创建提醒','quiet');button.type='button';button.dataset.workflowReminder='';card.append(button);
    let saved=false;
    const current=()=>state.epoch===epoch && workspaceVersion===version && !$('workspace-detail').hidden;
    button.addEventListener('click',()=>{
      if(!current() || saved || state.accountBusy || (state.intent && (!state.intent.terminal || state.intent.needsRefresh)))return;
      if(Date.now()>=new Date(proposal.expires_at).getTime()){$('workspace-status').textContent='提醒建议已过期，请重新查询。';button.disabled=true;return;}
      begin(proposal.command,{token:proposal.token},[],null,{
        title:'确认创建提醒',scope:{type:'global',id:'*'},reminderRepeat:Boolean(preview.parameters.repeat),
        lines:[preview.parameters.text,time+' · '+zone,...(preview.parameters.repeat?[window.ARISReminderRuleText(preview.parameters.repeat)]:[]),'到期后由 Slack bot 私信本人。'],
        onSaved:()=>{reminders.refresh();saved=true;button.hidden=true;if(current())card.append(el('p',preview.parameters.repeat?'重复提醒已创建。':'提醒已创建。','muted small'));},
      });
    });
    return card;
  }
  function workspaceReminderChange(section,proposal,epoch,version) {
    const card=workspaceCard('提醒修改建议');
    if(!section?.facts)return workspaceUnavailable(card,section);
    if(!proposal){card.append(el('p','建议尚未就绪，请重新生成。','muted small'));return card;}
    const preview=proposal.preview,previous=preview.reminder,replacing=preview.operation==='replace',zone=state.session.actor.timezone;
    const describe=reminder=>[reminder.text,new Date(reminder.due_at).toLocaleString('zh-CN',{timeZone:reminder.repeat?.rule?.timezone || reminder.repeat?.timezone || zone})+' · '+(reminder.repeat?.rule?.timezone || reminder.repeat?.timezone || zone),...(reminder.repeat?[window.ARISReminderRuleText(reminder.repeat)]:[])];
    const lines=['原提醒：',...describe(previous)];
    if(replacing)lines.push('更新为：',...describe(preview.parameters.replacement),previous.repeat?'之后的重复安排将被替换，已发送记录保留。':'原待发提醒将被替换，旧记录保留。');
    else lines.push(previous.repeat?'停止本组之后的重复提醒，已发送记录保留。':'取消后不会发送这条提醒。');
    for(const line of lines)card.append(el('p',line,'reminder-body'));
    const button=el('button',replacing?'核对并修改提醒':previous.repeat?'核对停止重复提醒':'核对并取消提醒','quiet');button.type='button';button.dataset.workflowReminderChange='';card.append(button);
    let saved=false;
    const current=()=>state.epoch===epoch && workspaceVersion===version && !$('workspace-detail').hidden;
    button.addEventListener('click',()=>{
      if(!current() || saved || state.accountBusy || (state.intent && (!state.intent.terminal || state.intent.needsRefresh)))return;
      if(Date.now()>=new Date(proposal.expires_at).getTime()){$('workspace-status').textContent='提醒建议已过期，请重新生成。';button.disabled=true;return;}
      begin(proposal.command,{token:proposal.token},[],null,{title:replacing?'确认修改提醒':previous.repeat?'确认停止重复提醒':'确认取消提醒',scope:{type:'global',id:'*'},lines,reminderRepeat:Boolean(previous.repeat),onSaved:()=>{reminders.refresh();saved=true;button.hidden=true;if(current())card.append(el('p',replacing?'提醒已更新。':previous.repeat?'重复提醒已停止。':'提醒已取消。','muted small'));}});
    });
    return card;
  }
  function workspaceReminderBatch(proposals,epoch,version) {
    const card=workspaceCard('组合提醒'),button=el('button','核对并创建 '+proposals.length+' 条提醒','quiet');button.type='button';card.append(button);
    const zone=state.session.actor.timezone;
    const current=()=>state.epoch===epoch && workspaceVersion===version && !$('workspace-detail').hidden;
    let saved=false;
    button.addEventListener('click',()=>{
      if(!current() || saved || state.accountBusy || (state.intent && (!state.intent.terminal || state.intent.needsRefresh)))return;
      if(proposals.some(proposal=>Date.now()>=new Date(proposal.expires_at).getTime())){$('workspace-status').textContent='组合提醒建议已过期，请重新生成。';button.disabled=true;return;}
      begin('plugin.create_reminders',{tokens:proposals.map(proposal=>proposal.token)},[],null,{
        title:'确认 '+proposals.length+' 条提醒',scope:{type:'global',id:'*'},
        lines:[...proposals.flatMap((proposal,index)=>['第 '+(index+1)+' 条：'+proposal.preview.parameters.text,new Date(proposal.preview.parameters.due_at).toLocaleString('zh-CN',{timeZone:proposal.preview.parameters.repeat?.timezone || zone})+' · '+(proposal.preview.parameters.repeat?.timezone || zone),...(proposal.preview.parameters.repeat?[window.ARISReminderRuleText(proposal.preview.parameters.repeat)]:[])]),'一次保存全部提醒；任何一条无法保存时都不创建。'],
        onSaved:()=>{reminders.refresh();saved=true;button.hidden=true;if(current())card.append(el('p',proposals.length+' 条提醒已创建。','muted small'));},
      });
    });
    return card;
  }
  function availableTemplates(catalog) {
    return catalog.workflows.filter(item=>(state.session.reservation_history_available || item.manifest.plugin_id!=='plugin.aris.own_agenda') && (state.session.reminders_available || !item.manifest.permissions.some(name=>name.startsWith('nova.reminders.'))) && (state.session.reservation_booking?.create_nodes?.length || !item.manifest.permissions.includes('nova.reservations.create_preview')) && (state.session.own_quota_nodes?.length || !item.manifest.permissions.includes('nova.quota.mine')));
  }
  async function openUpdatedTemplate(source,active,supported) {
    const version=workspaceVersion,fields=workspaceFieldsVersion,epoch=state.epoch;
    const current=()=>active() && state.epoch===epoch && !$('shortcuts-panel').hidden && state.session?.workspace_overview_available;
    if(!current())return;
    const catalog=await request('/internal/members/general',{intent:'read_workflow_catalog'},'POST',null,'application/vnd.aris.workspace+json');
    if(!current() || workspaceVersion!==version || workspaceFieldsVersion!==fields)return;
    const items=availableTemplates(catalog),matches=items.filter(item=>item.manifest.plugin_id===source.plugin_id);
    const item=matches[0];
    if(matches.length!==1 || !supported(item.manifest) || item.fingerprint===source.fingerprint ||
      item.manifest.parameters.some(p=>['own-reminder','reservation-device'].includes(p.input_type)))return false;
    // Only select the current catalog entry. Never reuse old parameters or execute a workflow.
    stopWorkspaceRead();
    workspaceVersion++;workspaceCatalog=items;
    buildQueryNavigation();
    $('workspace-workflow').value=source.plugin_id;
    $('workspace-detail').hidden=false;
    $('workspace-facts').replaceChildren();$('workspace-facts').setAttribute('aria-busy','false');$('workspace-refresh').disabled=false;
    $('workspace-parameters').replaceChildren();
    $('workspace-status').textContent='已打开 '+item.manifest.name+' · '+item.manifest.version+'。请核对新版参数后点击“设为定时查询”。旧计划保持不变。';
    await workflowFields();
    if(current() && workspaceVersion===version+1 && workspaceFieldsVersion===fields+1){
      const more=$('workspace-access').querySelector('select');
      (more?.offsetWidth?more:$('workspace-workflow')).focus();
    }
    return true;
  }
  async function refreshPersonalWorkspace({refreshCatalog=false,generateSuggestion=false,overviewOnly=false}={}) {
    const intended=generateSuggestion?selectedWorkflow():null;
    if(refreshCatalog){workspaceCatalog=null;$('workspace-access').hidden=true;}
    if(!state.session?.workspace_overview_available || $('workspace-detail').hidden)return;
    stopWorkspaceRead();
    const controller=new AbortController();
    workspaceRead=controller;
    const epoch=state.epoch, version=++workspaceVersion;
    const current=()=>epoch===state.epoch && version===workspaceVersion && !$('workspace-detail').hidden;
    $('workspace-status').textContent='正在读取…';
    $('workspace-facts').replaceChildren();
    $('workspace-facts').setAttribute('aria-busy','true');
    $('workspace-refresh').disabled=true;
    try {
      if(workspaceCatalog===null) {
        const catalog=await request('/internal/members/general',{intent:'read_workflow_catalog'},'POST',null,'application/vnd.aris.workspace+json',controller);
        if(!current())return;
        const preferred=$('workspace-workflow').value;
        workspaceCatalog=availableTemplates(catalog);
        buildQueryNavigation();
        if(workspaceCatalog.some(item=>item.manifest.plugin_id===preferred))$('workspace-workflow').value=preferred;
        else if(workspaceCatalog.some(item=>item.manifest.plugin_id==='plugin.aris.personal_overview'))$('workspace-workflow').value='plugin.aris.personal_overview';
        if(!await workflowFields() || !current())return;
      }
      const selected=selectedWorkflow();
      if(!selected){$('workspace-status').textContent='当前没有可用的快捷查询。';return;}
      if(generateSuggestion && (!intended || intended.manifest.plugin_id!==selected.manifest.plugin_id || intended.fingerprint!==selected.fingerprint)){
        $('workspace-status').textContent='操作内容已更新，请核对当前选项后再试。';return;
      }
      if(overviewOnly && selected.manifest.plugin_id!=='plugin.aris.personal_overview'){
        $('workspace-status').textContent='选择查询模板并核对参数后即可查询。';return;
      }
      if((selected.manifest.permissions.some(name=>name.startsWith('nova.reminders.') && name.endsWith('_preview')) || selected.manifest.permissions.includes('nova.reservations.create_preview')) && !generateSuggestion){$('workspace-status').textContent='填写后点击“'+$('workspace-refresh').textContent+'”，再核对并保存。';return;}
      const inputs=Array.from($('workspace-parameters').querySelectorAll('[data-workflow-parameter]'));
      if(inputs.some(input=>input.required && !input.value)){$('workspace-status').textContent='请填写必填项并选择可用选项。';return;}
      const parameters=Object.fromEntries(inputs.filter(input=>input.value).map(input=>[input.dataset.workflowParameter,input.value]));
      const dateError=window.ARISWorkflowDateError(selected.manifest,parameters);if(dateError){$('workspace-status').textContent=dateError;return;}
      const rememberQuota=ownQuota.livePreview();
      const data=await request('/internal/members/general',{intent:'read_workflow',request:{plugin_id:selected.manifest.plugin_id,version:selected.manifest.version,fingerprint:selected.fingerprint,parameters}},'POST',null,'application/vnd.aris.workspace+json',controller);
      if(!current())return;
      const proposals=data.proposals || [],batch=data.state==='completed' && proposals.length>=2 && proposals.length<=4 && proposals.length===data.tasks.filter(task=>task.tool==='nova.reminders.create_preview').length;
      const renderers={'vega.hardware.general':workspaceHardware,'lyra.usage.mine':workspaceUsage,'lyra.reports.daily.mine':workspaceSavedReport,'lyra.reports.weekly.mine':workspaceSavedReport,'nova.reservations.mine':workspaceReservations,'nova.quota.mine':workspaceQuota,'nova.reminders.mine':workspaceReminders};
      const cards=data.tasks.filter(task=>renderers[task.tool] || ['nova.reminders.create_preview','nova.reminders.cancel_preview','nova.reminders.replace_preview','nova.reservations.create_preview'].includes(task.tool)).map(task=>{
        const section=task.fact || {tool:task.tool,reason:task.state};
        if(task.tool==='nova.reminders.create_preview')return workspaceReminder(section,proposals.find(p=>p.preview.parameters.id===task.fact?.facts?.parameters?.id),epoch,version,!batch);
        if(['nova.reminders.cancel_preview','nova.reminders.replace_preview'].includes(task.tool))return workspaceReminderChange(section,(data.reminder_change_proposals || []).find(proposal=>proposal.task_id===task.task_id),epoch,version);
        if(task.tool==='nova.reservations.create_preview')return workspaceBooking(section,(data.reservation_proposals || []).find(p=>reviewFingerprint(p.preview)===reviewFingerprint(task.fact?.facts)),epoch,version,parameters.timezone || 'UTC');
        if(task.tool==='nova.reminders.mine')return workspaceReminders(section,current);
        if(task.tool==='nova.quota.mine')return workspaceQuota(section,rememberQuota);
        if(task.tool==='vega.hardware.general'){
          const hardware=workspaceHardware(section,current);
          if(section.facts && selected.manifest.plugin_id==='plugin.aris.node_status')workspaceSlotLink(hardware,parameters.node_id,current);
          return hardware;
        }
        if(task.tool==='nova.reservations.mine'){
          const bookings=workspaceReservations(section,data.read_at,current,selected.manifest.plugin_id==='plugin.aris.own_agenda');
          if(section.facts && selected.manifest.plugin_id==='plugin.aris.personal_overview')workspaceSlotLink(bookings,parameters.node_id,current);
          return bookings;
        }
        return renderers[task.tool](section);
      });
      if(batch)cards.push(workspaceReminderBatch(proposals,epoch,version));
      $('workspace-facts').replaceChildren(...cards);
      $('workspace-status').textContent=selected.manifest.name+' · 更新于 '+new Date(data.read_at).toLocaleTimeString('zh-CN',{timeZone:state.session.actor.timezone})+(data.state==='completed'?'':' · 部分查询暂不可用');
    } catch(error) {
      if(current()) {
        if(error.status===409){workspaceCatalog=null;$('workspace-access').hidden=true;$('workspace-status').textContent='快捷查询已更新，请再次查询以读取新版本。';}
        else if(error.status===422)$('workspace-status').textContent=({PLUGIN_BOOKING_TIME_INVALID:'请核对预约日期和时区，夏令时跳变或重叠的时刻请调整后重试。',PLUGIN_TIME_INVALID:'请核对截止日期、时区和提前天数。提醒应至少晚两分钟，且截止在一年内；夏令时跳变或重叠的时刻请调整后重试。',PLUGIN_INPUT_INVALID:'请核对必填项和选项。',REMINDER_TIME_INVALID:'提醒应至少晚一分钟，且在 366 天以内。'})[error.code] || '请核对填写的内容和时间。';
        else $('workspace-status').textContent=error.status===401?'登录已过期，请重新登录。':'暂时无法读取，请刷新重试。';
      }
    } finally {
      if(workspaceRead===controller)workspaceRead=null;
      if(current()){$('workspace-facts').setAttribute('aria-busy','false');$('workspace-refresh').disabled=false;}
    }
  }
  $('workspace-filters').addEventListener('submit',event=>{
    event.preventDefault();
    const selected=selectedWorkflow();
    const readOnly=selected?.manifest.permissions.every(name=>!name.endsWith('_preview'));
    return refreshPersonalWorkspace({refreshCatalog:!readOnly,generateSuggestion:!readOnly});
  });
  async function switchWorkflow(){
    stopWorkspaceRead();
    const epoch=state.epoch,version=++workspaceVersion;
    const current=()=>state.epoch===epoch && workspaceVersion===version && !$('workspace-detail').hidden;
    if(!current())return;
    // A previous read cannot repaint the new form while it is loading its choices.
    $('workspace-facts').replaceChildren();
    $('workspace-facts').setAttribute('aria-busy','false');
    $('workspace-refresh').disabled=true;
    $('workspace-status').textContent='';
    try{
      if(await workflowFields() && current())return await refreshPersonalWorkspace();
    }finally{
      if(current())$('workspace-refresh').disabled=false;
    }
  }
  $('workspace-workflow').addEventListener('change',switchWorkflow);
  $('workspace-parameters').addEventListener('change',refreshPersonalWorkspace);
  const svgNs='http://www.w3.org/2000/svg';
  const iconPaths={
    server:'M5 4h14a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2Zm0 9h14a2 2 0 0 1 2 2v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-3a2 2 0 0 1 2-2ZM7 7.5h.01M7 16.5h.01m5-9h5m-5 9h5',
    cpu:'M8 6h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2Zm2 4h4v4h-4ZM9 3v3m6-3v3M9 18v3m6-3v3M3 9h3m-3 6h3m12-6h3m-3 6h3',
    activity:'M2 12h4l3-7 4 14 3-7h6',
    clock:'M12 3a9 9 0 1 0 0 18 9 9 0 0 0 0-18Zm0 4v5l3 2',
    search:'M17 10.5a6.5 6.5 0 1 1-13 0 6.5 6.5 0 0 1 13 0Zm-2 4.5 5 5',
  };
  function svgElement(tag,attrs,value) {
    const shape=document.createElementNS(svgNs,tag);
    for(const [key,attr] of Object.entries(attrs))shape.setAttribute(key,String(attr));
    if(value!==undefined)shape.textContent=value;
    return shape;
  }
  function overviewIcon(name) {
    const icon=svgElement('svg',{viewBox:'0 0 24 24',class:'aris-icon','aria-hidden':true});
    icon.append(svgElement('path',{d:iconPaths[name]}));
    return icon;
  }
  const gpuStates={idle:['空闲','available'],busy:['使用中','active'],unknown:['未知','offline']};
  const nodeStates={ONLINE:['在线','available'],STALE:['状态陈旧','reserved'],OFFLINE:['离线','offline']};
  const telemetryStates={CURRENT:'当前',STALE:'陈旧',MISSING:'无采样',ERROR:'采集异常'};
  function stamp(value) {
    if(!value)return '—';
    return new Intl.DateTimeFormat('zh-CN',{
      timeZone:state.session.actor.timezone,dateStyle:'short',timeStyle:'medium',
    }).format(new Date(value));
  }
  function metric(label,value,note) {
    const item=el('div',undefined,'overview-metric');
    item.append(el('span',label),el('strong',value));
    if(note)item.append(el('small',note));
    return item;
  }
  function stat(label,value,note) {
    const item=metric(label,value,note);
    item.classList.add('overview-stat');
    return item;
  }
  function badge([label,tone]) {
    return el('span',label,'status-badge '+tone);
  }
  // A live chart is scoped to one open preview, never the usage ledger.
  function trackUtilization(history,hardware) {
    const at=Date.parse(hardware.observed_at),node=hardware.node_id;
    if(hardware.status!=='ONLINE' || hardware.telemetry_status!=='CURRENT' || !Number.isFinite(at)){
      history.delete(node);return;
    }
    const previous=history.get(node),next=new Map();
    for(const gpu of hardware.gpus){
      const value=gpu.utilization_percent;
      if(!Number.isFinite(value) || value<0 || value>100)continue;
      const old=previous?.get(gpu.index);
      const points=old?.name===gpu.name?old.points:[];
      const delta=at-points.at(-1)?.at;
      if(delta>5000 || delta<0)points.length=0;
      if(delta===0)points.pop();
      points.push({at,value});
      while(points.length>61 || points[0].at<at-60000)points.shift();
      next.set(gpu.index,{name:gpu.name,points});
    }
    history.set(node,next);
  }
  function utilizationChart(points){
    const figure=el('figure',undefined,'gpu-live-plot');
    const end=points.at(-1).at,start=points[0].at;
    const duration=Math.max(1,Math.round((end-start)/1000));
    const caption=el('figcaption');
    const maximum=Math.max(...points.map(point=>point.value));
    caption.append(el('strong','最近 '+duration+' 秒利用率'),el('span','峰值 '+percent(maximum),'muted'));
    const chart=svgElement('svg',{viewBox:'0 0 320 64',preserveAspectRatio:'none',role:'img',
      'aria-label':'利用率从 '+percent(points[0].value)+' 到 '+percent(points.at(-1).value)+'，峰值 '+percent(maximum)});
    const path=points.map(({at,value},index)=>(index?'L':'M')+((at-start)*320/(end-start)).toFixed(2)+' '+(62-value*.6).toFixed(2)).join(' ');
    chart.append(svgElement('path',{d:'M0 2H320 M0 32H320 M0 62H320',stroke:'currentColor',opacity:.15}),
      svgElement('path',{d:path+' L320 62 H0 Z',fill:'currentColor',opacity:.1}),
      svgElement('path',{d:path,fill:'none',stroke:'currentColor','stroke-width':2,'stroke-linejoin':'round','vector-effect':'non-scaling-stroke'}));
    const times=el('div',undefined,'muted');
    const clock=new Intl.DateTimeFormat('zh-CN',{timeZone:state.session.actor.timezone,timeStyle:'medium'});
    times.append(el('span',clock.format(start)),el('span',clock.format(end)));
    figure.append(caption,chart,times);
    return figure;
  }
  function gpuTemperature(hardware,gpu) {
    return hardware.status==='ONLINE' && hardware.telemetry_status==='CURRENT' && Number.isFinite(gpu.temperature_c)
      ? number.format(gpu.temperature_c)+' °C' : '—';
  }
  function refreshGpuReadout(readout,hardware,gpu,history) {
    const values=el('div',undefined,'overview-metrics gpu-detail-metrics');
    values.append(
      metric('利用率',percent(gpu.utilization_percent),''),
      metric('已用显存',memory(gpu.memory_used_mib,gpu.memory_total_mib,1024),''),
      metric('温度',gpuTemperature(hardware,gpu),''),
    );
    const summary=el('p',gpu.name,'gpu-detail-name');
    summary.append(badge(gpuStates[gpu.state]));
    readout.replaceChildren(summary,values);
    const series=history?.get(hardware.node_id)?.get(gpu.index);
    if(series?.name===gpu.name && series.points.length>=2)readout.append(utilizationChart(series.points));
    readout.append(el('p','GPU 采样 '+stamp(hardware.observed_at),'muted small'));
  }
  function drawGpu(hardware,gpu) {
    $('gpu-title').textContent=hardware.node_id+' · GPU '+gpu.index;
    const detail=$('gpu-detail'),readout=el('div',undefined,'gpu-readout');
    refreshGpuReadout(readout,hardware,gpu,livePreview?.history);
    detail.replaceChildren(readout);
    const node=hardware.node_id, gpuIndex=gpu.index;
    const current=()=>state.session?.nodes.includes(node) && $('gpu-dialog').open &&
      openGpu?.node===node && openGpu.index===gpuIndex && detail.contains(actions);
    const actions=el('div',undefined,'gpu-detail-actions');
    if(state.session?.reservation_booking?.create_nodes.includes(node)){
      const book=el('button','预约这张 GPU');
      book.type='button';
      book.addEventListener('click',()=>{
        if(!current() || !state.session.reservation_booking?.create_nodes.includes(node))return;
        $('gpu-dialog').close();
        void openCreateBooking({node,gpuIndex});
      });
      actions.append(book);
    }
    if(calendar && state.session?.reservation_history_available && state.session.nodes.includes(node)){
      const show=el('button','查看预约日历','quiet');
      show.type='button';
      show.addEventListener('click',()=>{
        if(!current() || !calendar.focusDevice(node,gpuIndex))return;
        $('gpu-dialog').close();
        void navigate(new URL('/internal/members/ui#reservations',window.location.origin),{push:true,focus:true});
      });
      actions.append(show);
    }
    if(models && state.session?.model_workspace_available && state.session.nodes.includes(node)){
      const ask=el('button','询问 Aris','quiet');
      ask.type='button';
      ask.title='在助手中准备这张 GPU 的状态问题，发送前可以编辑';
      ask.addEventListener('click',()=>{
        if(!current() || !state.session.model_workspace_available)return;
        $('gpu-dialog').close();
        void navigate(new URL('/internal/members/ui#models',window.location.origin),{
          push:true,device:{node,gpuIndex},
        });
      });
      actions.append(ask);
    }
    if(actions.children.length)detail.append(actions);
    if(archiveNodes.includes(hardware.node_id)) {
      const link=el('a','查看节点历史状态','archive-link');
      link.href='/internal/usage/ui#activity?node='+encodeURIComponent(hardware.node_id);
      detail.append(link);
    }
  }
  function gpuRow(hardware,gpu) {
    const row=el('button',undefined,'gpu-row');
    row.type='button';
    row.dataset.gpuIndex=String(gpu.index);
    const identity=el('span',undefined,'gpu-identity');
    identity.append(el('strong','GPU '+gpu.index),badge(gpuStates[gpu.state]));
    const used=memory(gpu.memory_used_mib,gpu.memory_total_mib,1024);
    const utilization=percent(gpu.utilization_percent),temperature=gpuTemperature(hardware,gpu);
    const memoryCell=el('span',used,'gpu-memory');
    if(gpu.memory_used_mib!==null && gpu.memory_total_mib>0) {
      const load=gpu.memory_used_mib/gpu.memory_total_mib;
      const meter=el('meter');
      meter.value=load;
      meter.dataset.load=load>=.85?'high':load>=.55?'medium':'low';
      meter.setAttribute('aria-label','GPU '+gpu.index+' 显存使用比例');
      memoryCell.append(meter);
    }
    const next=el('span',undefined,'gpu-next');
    next.append(overviewIcon('search'));
    row.setAttribute('aria-label',[hardware.node_id+' GPU '+gpu.index,gpuStates[gpu.state][0],
      '利用率 '+utilization,'温度 '+temperature,'显存 '+used,'查看详情'].join('，'));
    row.append(identity,el('span',utilization),el('span',temperature,'gpu-temperature'),memoryCell,next);
    row.addEventListener('click',()=>showGpu(hardware,gpu));
    return row;
  }
  function showGpu(hardware,gpu) {
    openGpu={node:hardware.node_id,index:gpu.index};
    drawGpu(hardware,gpu);
    $('gpu-dialog').showModal();
  }
  function systemResources(hardware,live) {
    const content=el('div',undefined,'system-resources');
    const available=hardware.memory_available_bytes;
    const used=available===null?null:hardware.memory_total_bytes-available;
    const facts=el('dl',undefined,'system-facts');
    for(const [label,value] of [
      ['CPU',percent(hardware.cpu_percent)],
      ['内存',memory(used,hardware.memory_total_bytes,2**30)],
    ]) {
      const item=el('div');item.append(el('dt',label),el('dd',value));facts.append(item);
    }
    content.append(facts);
    const disks=el('div',undefined,'system-disks');
    for(const volume of hardware.disks || []) {
      const row=el('div',undefined,'system-disk');
      const mount=volume.mount_points.join(' · '),total=volume.total_bytes,used=volume.used_bytes;
      const known=used!==null && total>0;
      const scale=total>=2**40?2**40:2**30,unit=scale===2**40?'TB':'GB';
      const capacity=new Intl.NumberFormat('zh-CN',{maximumFractionDigits:unit==='TB'?2:1});
      const label=el('span',mount,'system-mount');label.title=mount;
      row.append(label,el('span',known?capacity.format(used/scale)+' / '+capacity.format(total/scale)+' '+unit:'暂不可用','system-disk-size'));
      if(known) {
        const meter=el('meter');meter.value=used/total;
        meter.setAttribute('aria-label',mount+' 磁盘使用比例');
        row.append(meter,el('span',percent(used/total*100),'system-disk-percent'));
      }
      disks.append(row);
    }
    if(!disks.children.length)disks.append(el('span','暂无磁盘采样','muted'));
    if(hardware.disks_truncated)disks.append(el('span','仅显示部分磁盘','muted'));
    if(hardware.disks_freshness==='STALE')disks.append(el('span','磁盘采样已过期','muted'));
    content.append(disks);
    const timing=el('p',undefined,'system-timing');
    const clock=new Intl.DateTimeFormat('zh-CN',{timeZone:state.session.actor.timezone,timeStyle:'medium'});
    const samples=[['系统采样',hardware.system_observed_at],
      [live?'归档心跳':'心跳',hardware.heartbeat_at],['磁盘采样',hardware.disks_observed_at]];
    for(const [label,at] of samples) {
      if(!at)continue;
      const sample=el('span',label+' '+clock.format(new Date(at)));sample.title=stamp(at);timing.append(sample);
    }
    if(hardware.system_freshness!=='CURRENT')timing.prepend(el('span',telemetryStates[hardware.system_freshness] || '采样状态未知'));
    content.append(timing);
    return content;
  }
  function nodeCard(hardware,live) {
    const node=el('section',undefined,'panel node-panel');
    node.dataset.nodeId=hardware.node_id;
    const heading=el('header',undefined,'node-heading');
    const identity=el('div',undefined,'node-identity'), name=el('div');
    const symbol=el('span',undefined,'node-symbol');
    symbol.append(overviewIcon('server'));
    const models=Array.from(new Set(hardware.gpus.map(gpu=>gpu.name))).join(' / ');
    name.append(el('h2',hardware.node_id,'node-name'),el('p',models || telemetryStates[hardware.telemetry_status],'muted small'));
    identity.append(symbol,name);
    const idle=hardware.gpus.filter(gpu=>gpu.state==='idle').length;
    const status=hardware.status==='ONLINE' && hardware.telemetry_status==='CURRENT' && idle
      ? [idle+' 张空闲','available'] : nodeStates[hardware.status] || ['状态未知','offline'];
    heading.append(identity,idleAlert(hardware) || badge(status));
    node.append(heading);
    if(hardware.gpus.length) {
      const columns=el('div',undefined,'gpu-columns');
      ['设备状态','利用率','温度','显存',''].forEach(label=>columns.append(el('span',label)));
      columns.setAttribute('aria-hidden','true');
      node.append(columns,...hardware.gpus.map(gpu=>gpuRow(hardware,gpu)));
    } else {
      node.append(el('p','该节点暂无 GPU 观测。','gpu-empty'));
    }
    const system=el('details',undefined,'vega-system');
    const line=el('summary');
    line.append(el('span','Vega 系统资源'),el('span',`CPU ${percent(hardware.cpu_percent)} · 内存 ${memory(
      hardware.memory_available_bytes===null?null:hardware.memory_total_bytes-hardware.memory_available_bytes,
      hardware.memory_total_bytes,2**30,
    )}`,'system-inline'));
    system.append(line);
    system.append(systemResources(hardware,live));
    node.append(system);
    return node;
  }
  function renderHardware(results,live=false,pending=[],keepExpanded=[]) {
    const signature=JSON.stringify([live,pending,...results.map(result=>result.hardware)]);
    if(signature===renderedHardware)return;
    renderedHardware=signature;
    const holder=$('general-data');
    const expanded=new Set([...holder.querySelectorAll('.node-panel')].filter(
      node=>node.querySelector('details').open,
    ).map(node=>node.dataset.nodeId));
    keepExpanded.forEach(id=>expanded.add(id));
    const active=document.activeElement;
    const focused=holder.contains(active)?active.closest('.node-panel'):null;
    const gpus=results.flatMap(result=>result.hardware.gpus);
    const known=gpus.some(gpu=>gpu.state!=='unknown');
    const count=state=>known?String(gpus.filter(gpu=>gpu.state===state).length):'—';
    const partial=results.some(({hardware})=>hardware.telemetry_status!=='CURRENT') || gpus.some(gpu=>gpu.state==='unknown');
    const stateNote=partial?'部分 GPU 状态未知':'';

    $('overview-stats').replaceChildren(
      stat('已读取节点',String(results.length),results.map(({hardware})=>hardware.node_id).join(' / ')),
      stat('空闲 GPU',count('idle'),gpus.length?'共 '+gpus.length+' 张 GPU':'暂无 GPU 采样'),
      stat('使用中',count('busy'),stateNote),
    );
    const timeZone=state.session.actor.timezone;
    const sampled=results.map(({hardware})=>hardware.telemetry_status==='CURRENT' && hardware.observed_at).filter(Boolean).map(Date.parse);
    const latest=sampled.length?new Intl.DateTimeFormat('zh-CN',{timeZone,timeStyle:'medium'}).format(Math.max(...sampled)):null;
    $('overview-sample').textContent=(latest?(live?'实时采样于 ':'快照采样于 ')+latest:'暂无当前 GPU 采样')+' · '+timezoneLabel(timeZone);
    const grid=el('div',undefined,results.length+pending.length>1?'node-grid is-multi':'node-grid');
    const cards=results.map(({hardware})=>{
      const card=nodeCard(hardware,live);
      card.querySelector('details').open=expanded.has(hardware.node_id);
      return card;
    });
    const byNode=new Map(cards.map(card=>[card.dataset.nodeId,card]));
    for(const node of pending)byNode.set(node,el('p',node+' · 正在读取 GPU 状态…','muted small overview-pending'));
    grid.append(...state.session.nodes.filter(id=>byNode.has(id)).map(id=>byNode.get(id)));
    holder.replaceChildren(grid);
    const replacement=cards.find(card=>card.dataset.nodeId===focused?.dataset.nodeId);
    if(replacement) {
      const target=active.matches('.node-watch')?replacement.querySelector('.node-watch')
        :active.matches('summary')?replacement.querySelector('summary')
        : [...replacement.querySelectorAll('.gpu-row')].find(row=>row.dataset.gpuIndex===active.dataset.gpuIndex);
      target?.focus({preventScroll:true});
    }
    if($('gpu-dialog').open && openGpu) {
      if(pending.includes(openGpu.node))return;
      const item=results.find(({hardware})=>hardware.node_id===openGpu.node)?.hardware;
      const gpu=item?.gpus.find(gpu=>gpu.index===openGpu.index);
      const readout=$('gpu-detail').querySelector('.gpu-readout');
      if(!gpu){
        $('gpu-detail').replaceChildren(el('p','暂时无法读取这张 GPU 的状态。','muted'));
      }else if(!readout)drawGpu(item,gpu);
      else refreshGpuReadout(readout,item,gpu,livePreview?.history);
    }
  }
  let retentionRead=0;
  function resetRetentionStatus() {
    retentionRead++;
    $('retention-node').replaceChildren();
    $('retention-panel').hidden=true;
    $('retention-detail').hidden=true;
    $('retention-toggle').setAttribute('aria-expanded','false');
    $('retention-toggle-hint').textContent='展开查看';
    $('retention-jobs').replaceChildren();
  }
  function appendRetentionMaintenance(row,job) {
    if(!Array.isArray(job.maintenance) || !job.maintenance.length)return;
    const names={usage_details:'用量明细',sampling_analysis:'采样分析记录',processing_details:'其它处理明细'};
    const fields=['completed_tasks','active_tasks','waiting_tasks','failed_tasks'];
    const groups=job.maintenance;
    if(groups.length>3 || new Set(groups.map(g=>g?.group)).size!==groups.length || groups.some(g=>!g || !Object.hasOwn(names,g.group)
      || !Number.isSafeInteger(g.total_tasks) || g.total_tasks<1 || g.total_tasks>6
      || fields.some(k=>!Number.isSafeInteger(g[k]) || g[k]<0 || g[k]>6)
      || fields.reduce((sum,k)=>sum+g[k],0)!==g.total_tasks)){
      row.append(el('p','后续明细进度暂时无法读取。','muted small'));return;
    }
    const total=groups.reduce((sum,g)=>sum+g.total_tasks,0),done=groups.reduce((sum,g)=>sum+g.completed_tasks,0);
    const failed=groups.some(g=>g.failed_tasks),active=groups.some(g=>g.active_tasks),waiting=groups.some(g=>g.waiting_tasks);
    const status=failed?'需要检查':active?'整理中':waiting?'等待继续':'已保存任务已完成';
    const details=el('details',undefined,'retention-maintenance'),summary=el('summary','后续明细 · '+done+' / '+total+' 项完成 · '+status);
    details.append(summary);
    const list=el('ul',undefined,'retention-maintenance-list');
    for(const group of groups){
      const item=el('li'),text=group.failed_tasks?group.failed_tasks+' 项需要检查':group.active_tasks?'正在整理':group.waiting_tasks?'等待继续':'已完成';
      item.append(el('span',names[group.group]),el('span',group.completed_tasks+' / '+group.total_tasks+' 项完成 · '+text));
      if(group.waiting_tasks && !group.active_tasks && group.next_due_at && Date.parse(group.next_due_at)>Date.now()){
        item.append(el('small',(group.failed_tasks?'等待任务下次继续 ':'下次继续 ')+stamp(group.next_due_at),'muted'));
      }
      list.append(item);
    }
    details.append(list,el('p','仅显示已生成的后续任务；日、周汇总继续保留。','muted small'));
    row.append(details);
  }
  function renderRetentionStatus(nodeId,retention) {
    const holder=$('retention-jobs');
    if(!state.session?.retention_status_available || $('retention-detail').hidden){holder.replaceChildren();return;}
    const states={ready:'待继续',running:'整理中',waiting:'等待条件满足',failed:'需要检查',completed:'原包与用量明细已整理'};
    const stages={verify:'核对日报',proofs:'整理报表构建数据',payloads:'退出原始采样',receipts:'合并去重凭据',details:'整理到期逐时段明细',done:'日、周汇总继续保留'};
    const reasons={
      WAITING_SUCCESSOR_CHECKPOINT:'保留恢复所需采样，等待后续一周核对完成。',
      WAITING_SUCCESSOR_CONTEXT:'保留跨周采样，等待后续一周核对完成。',
      WAITING_EARLIER_WEEK:'更早一周尚未整理，当前原始采样继续保留。',
      WAITING_SOURCE_PROGRESS:'仍有正在使用这些采样的任务，原始数据继续保留。',
      WAITING_RECORDING_REGISTRATION:'实时记账正在登记来源，整理将在稍后继续。',
      WAITING_SOURCE_READERS:'采样正被其他任务读取，整理将在稍后继续。',
      WAITING_DAY_LEDGER_REVIEW:'有新的记账结果，请核对本周受影响的日报。',
      WAITING_SHARED_SOURCE_SEAL:'有共享 GPU 时段需要核对并保存原始采样依据。',
      WAITING_SHARED_WEEK_REVIEW:'有共享 GPU 时段需要核对，请查看本周的报告修订。',
      WAITING_REPORT_CORRECTIONS:'本周的修订正在准备中。',
      RETRYABLE_DATABASE_ERROR:'上次整理时数据库操作未能完成，可重试整理。',
      WAITING_DETAIL_RETENTION_PERIOD:'保留当前周及前一个完整自然周的逐时段明细，到期后仅保留日、周汇总。',
      WEEK_EVIDENCE_REVIEW_REQUIRED:'发现需要复核的原始采样，暂不继续清理。',
      RETENTION_INVENTORY_INCOMPLETE:'尚未完整核对关联数据，暂不继续清理。',
    };
    const node=el('section',undefined,'retention-node');
    holder.replaceChildren(node);
    node.append(el('h3',nodeId));
    if(!retention || retention.state!=='available'){
      node.append(el('p','暂时无法读取整理进度，请刷新重试。','muted small'));return;
    }
    node.append(el('p',(retention.automatic_configured?'自动留存已配置':'只读整理记录')+' · 读取于 '+stamp(retention.read_at),'muted small'));
    if(retention.storage){
      const counts=el('dl',undefined,'retention-storage');
      for(const [label,value] of [['当前保留原包',retention.storage.retained_payloads],['累计退出原包',retention.storage.retired_payloads]]){
        const item=el('div');
        const count=typeof value==='string' && /^(0|[1-9][0-9]{0,18})$/.test(value)?BigInt(value).toLocaleString('zh-CN'):'未知';
        item.append(el('dt',label,'muted small'),el('dd',count));counts.append(item);
      }
      node.append(counts);
      const {earliest_observed_at:first,latest_observed_at:last,retained_payloads:count}=retention.storage;
      if(first && last){
        node.append(el('p','最早采样 '+stamp(first)+' · 最近采样 '+stamp(last)+'（'+state.session.actor.timezone+'）','muted small'));
      }else if(count==='0'){
        node.append(el('p','当前没有保留的原包。','muted small'));
      }
    } else node.append(el('p','原包数量暂时无法读取。','muted small'));
    if(!retention.jobs.length){node.append(el('p','暂无已闭合周的整理任务。当前周原始采样继续保留。','muted small'));return;}
    const reviews=new Map([
      ['WAITING_DAY_LEDGER_REVIEW',['ledger','核对用量补记']],
      ['WAITING_SHARED_SOURCE_SEAL',['sources','核对共享 GPU 来源']],
      ['WAITING_SHARED_WEEK_REVIEW',['shared','核对共享 GPU 用量']],
    ]);
    const automatic=new Set(['WAITING_SUCCESSOR_CHECKPOINT','WAITING_SUCCESSOR_CONTEXT','WAITING_EARLIER_WEEK','WAITING_DETAIL_RETENTION_PERIOD']);
    const canReview=state.session.report_correction_nodes?.includes(nodeId)
      && state.session.usage_access?.daily_weekly_reports_available
      && state.session.usage_access.nodes.some(node=>node.node_id===nodeId && node.node);
    const list=el('ol',undefined,'retention-list'),pending=el('ol',undefined,'retention-list');
    for(const job of retention.jobs){
      const action=job.state==='waiting' && reviews.get(job.reason);
      const row=el('li'),heading=el('div',undefined,'retention-job-heading');
      let status=states[job.state] || '状态待确认';
      if(action)status='待管理员核对';
      else if(job.state==='waiting' && automatic.has(job.reason))status='等待自动整理';
      heading.append(el('strong',job.week+' 起自然周'),el('span',status));
      row.append(heading,el('p',(stages[job.stage] || '整理进度待确认')+' · 更新于 '+stamp(job.updated_at),'muted small'));
      if(Number.isInteger(job.proof_days_completed) && job.proof_days_completed>=0 && job.proof_days_completed<=7){
        row.append(el('p','日报构建已整理 '+job.proof_days_completed+' / 7 天','muted small'));
      }
      if(Number.isInteger(job.detail_days_retired) && job.detail_days_retired>=0 && job.detail_days_retired<=7){
        row.append(el('p','到期逐时段明细已整理 '+job.detail_days_retired+' / 7 天，日、周汇总保留。','muted small'));
      }
      if(job.reason)row.append(el('p',reasons[job.reason] || '本次整理尚未完成，原始数据继续保留。','muted small'));
      if(job.report_id && canReview && job.state!=='completed'){
        const link=el('a',action?action[1]:'查看本周报告修订');
        const params=new URLSearchParams({node:nodeId,week:job.week,report:job.report_id});
        if(action)params.set('check',action[0]);
        link.href=usageUrl('weekly?'+params).href;
        row.append(link);
      }
      if(job.state==='waiting' && job.next_due_at)row.append(el('p','下次检查 '+stamp(job.next_due_at),'muted small'));
      appendRetentionMaintenance(row,job);
      if(job.can_retry===true && typeof job.work_id==='string' && Number.isSafeInteger(job.attempts) && job.attempts>0){
        const retry=el('button','重试整理','secondary');retry.type='button';
        retry.addEventListener('click',()=>begin('lyra.retry_week_retention',{
          work_id:job.work_id,node_id:nodeId,week:job.week,
          expected_updated_at:job.updated_at,expected_attempt:job.attempts,
        },new Set()));
        row.append(retry);
      }
      (action?pending:list).append(row);
    }
    if(pending.children.length){
      node.append(el('h4','待核对的周报（'+pending.children.length+'）'),pending);
      if(list.children.length)node.append(el('h4','其他整理进度'));
    }
    if(list.children.length)node.append(list);
  }
  function toggleRetention(open){
    $('retention-detail').hidden=!open;
    $('retention-toggle').setAttribute('aria-expanded',String(open));
    $('retention-toggle-hint').textContent=open?'收起':'展开查看';
    if(open)refreshRetention();
    else {retentionRead++;$('retention-jobs').replaceChildren();}
  }
  $('retention-toggle').addEventListener('click',()=>toggleRetention($('retention-detail').hidden));
  $('retention-node').addEventListener('change',refreshRetention);
  $('retention-refresh').addEventListener('click',refreshRetention);
  async function refreshRetention() {
    if (!state.session?.retention_status_available || $('retention-detail').hidden) return;
    const epoch=state.epoch, read=++retentionRead, nodeId=$('retention-node').value;
    if(!nodeId){$('retention-jobs').textContent='暂无可查看的节点。';return;}
    $('retention-jobs').textContent='正在读取整理进度…';
    let retention=null;
    try {
      const data=await request('/internal/members/general',{node_id:nodeId},'POST',null,'application/vnd.aris.retention+json');
      if(data?.node_id===nodeId)retention=data;
    } catch { /* Show the node-scoped unavailable state and keep refresh available. */ }
    if(state.epoch===epoch && read===retentionRead)renderRetentionStatus(nodeId,retention);
  }
  function previewStatus(message) {
    const status=$('overview-live-status');
    status.hidden=!message;
    if(status.textContent!==message)status.textContent=message;
  }
  function previewHardware(saved,frame,inventory) {
    const online=frame?.status==='ONLINE';
    const gpuReady=online && frame.telemetry_status==='CURRENT';
    const systemReady=online && frame.system_freshness==='CURRENT';
    const diskReady=online && frame.disks_freshness==='CURRENT';
    const previous=inventory.get(saved.node_id) || saved.gpus;
    if(gpuReady)inventory.set(saved.node_id,frame.gpus);
    return {
      node_id:saved.node_id,
      status:frame?.status || 'UNKNOWN',
      telemetry_status:online?frame.telemetry_status:'MISSING',
      observed_at:frame?.observed_at || null,
      system_freshness:online?frame.system_freshness:'MISSING',
      system_observed_at:frame?.system_observed_at || null,
      cpu_percent:systemReady?frame.cpu_percent:null,
      memory_total_bytes:systemReady?frame.memory_total_bytes:null,
      memory_available_bytes:systemReady?frame.memory_available_bytes:null,
      heartbeat_at:saved.heartbeat_at,
      disks_freshness:online?frame.disks_freshness:'MISSING',
      disks_observed_at:frame?.disks_observed_at || null,
      disks_truncated:Boolean(frame?.disks_truncated),
      disks:(frame?.disks || []).map(volume=>({
        mount_points:volume.mount_points,
        total_bytes:diskReady?volume.total_bytes:null,
        used_bytes:diskReady?volume.used_bytes:null,
      })),
      gpus:gpuReady?frame.gpus:previous.map(gpu=>({
        ...gpu,state:'unknown',memory_total_mib:null,memory_used_mib:null,
        temperature_c:null,utilization_percent:null,
      })),
    };
  }
  function liveHardware(nodes) {
    const byNode=new Map(nodes.map(node=>[node.node_id,node]));
    const results=overviewSnapshot.map(({hardware})=>({
      hardware:previewHardware(hardware,byNode.get(hardware.node_id),livePreview.inventory),
    }));
    for(const {hardware} of results)trackUtilization(livePreview.history,hardware);
    // Keep the graph up to date while hidden, without rebuilding the page every second.
    if(document.hidden && nodes.length)livePreview.pending=results;
    else {
      livePreview.pending=null;
      renderHardware(results,true);
    }
  }
  function pauseLivePreview(preview) {
    if(preview!==livePreview || preview.paused)return;
    preview.paused=true;
    clearTimeout(preview.backgroundTimer);
    clearTimeout(preview.retry);
    preview.request?.abort();
    liveHardware([]);
    previewStatus('实时预览已暂停，等待重新连接。');
  }
  function previewVisibility(preview) {
    clearTimeout(preview.backgroundTimer);
    const now=Date.now();
    if(document.hidden) {
      preview.hiddenAt=now;
      if(!preview.paused)preview.backgroundTimer=setTimeout(()=>pauseLivePreview(preview),liveBackgroundMs);
      return;
    }
    // Browser suspension can defer both the background timer and the stream watchdog.
    if(preview.hiddenAt==null)return;
    const age=now-preview.frameAt,elapsed=now-preview.hiddenAt;
    preview.hiddenAt=null;
    if(age<0 || age>3000 || elapsed<0 || elapsed>=liveBackgroundMs)pauseLivePreview(preview);
    else if(preview.pending) {
      renderHardware(preview.pending,true);
      preview.pending=null;
    }
  }
  function stopLivePreview(restore=true) {
    const preview=livePreview;
    if(!preview)return;
    livePreview=null;
    preview.request?.abort();clearTimeout(preview.retry);clearTimeout(preview.backgroundTimer);
    const toggle=$('overview-live-toggle');
    toggle.setAttribute('aria-pressed','false');toggle.textContent='开启实时预览';
    previewStatus('');
    if(restore)renderHardware(overviewSnapshot);
  }
  async function readLivePreview(preview) {
    if(livePreview!==preview || preview.paused)return;
    if(document.hidden){pauseLivePreview(preview);return;}
    const controller=new AbortController();
    preview.request=controller;
    const active=()=>livePreview===preview && preview.request===controller && !preview.paused;
    let watchdog, denied=false;
    const renew=()=>{
      clearTimeout(watchdog);
      watchdog=setTimeout(()=>controller.abort(),5000);
    };
    try {
      renew();
      const response=await fetch('/internal/members/general',{
        method:'POST',credentials:'same-origin',cache:'no-store',redirect:'error',signal:controller.signal,
        headers:{Accept:'application/x-ndjson','Content-Type':'application/json','X-CSRF-Token':state.csrf,'X-Request-ID':crypto.randomUUID()},
        body:JSON.stringify({node_ids:preview.nodeIds}),
      });
      if(!active())return;
      denied=[401,403].includes(response.status);
      if(!response.ok || !response.body || !response.headers.get('content-type')?.startsWith('application/x-ndjson'))return;
      const reader=response.body.getReader(),decoder=new TextDecoder();
      let buffer='';
      try {
        while(active()) {
          const next=await reader.read();
          if(next.done || !active() || controller.signal.aborted)break;
          buffer+=decoder.decode(next.value,{stream:true});
          const lines=buffer.split('\n');
          buffer=lines.pop();
          if(buffer.length>1048576)throw new Error('Preview frame exceeds the size limit');
          for(const line of lines) {
            if(!line)continue;
            if(line.length>1048576)throw new Error('Preview frame exceeds the size limit');
            const frame=JSON.parse(line);
            if(frame.error) {
              denied=frame.error==='PERMISSION_DENIED';
              return;
            }
            preview.frameAt=Date.now();
            if(document.hidden && preview.frameAt-preview.hiddenAt>=liveBackgroundMs){
              pauseLivePreview(preview);return;
            }
            renew();
            liveHardware(frame.nodes);
            const fresh=frame.nodes.filter(node=>node.telemetry_status==='CURRENT').length;
            previewStatus(fresh
              ? `实时预览 · ${fresh} / ${preview.nodeIds.length} 个节点有当前 GPU 采样 · 未归档`
              : '实时预览 · 等待 Vega 采样');
          }
        }
      } finally {
        reader.releaseLock();
      }
    } catch {
      // A disconnect or stale stream falls back to unknown until the next preview frame.
    } finally {
      clearTimeout(watchdog);controller.abort();
      if(active()) {
        if(document.hidden && !denied){pauseLivePreview(preview);return;}
        liveHardware([]);
        if(denied) {
          stopLivePreview(false);$('overview-live-toggle').disabled=true;
          previewStatus('实时预览已结束，请刷新页面确认当前权限。');
        } else {
          previewStatus('实时连接暂不可用，正在重连。');
          preview.retry=setTimeout(()=>readLivePreview(preview),3000);
        }
      }
    }
  }
  $('overview-live-toggle').addEventListener('click',()=>{
    if(livePreview) {stopLivePreview();refreshReturnedOverview();return;}
    if(!state.session?.live_preview_available || !overviewSnapshot.length || overviewBusy)return;
    const toggle=$('overview-live-toggle');
    livePreview={nodeIds:overviewSnapshot.map(result=>result.hardware.node_id),inventory:new Map(),history:new Map(),frameAt:Date.now()};
    toggle.setAttribute('aria-pressed','true');toggle.textContent='关闭实时预览';
    previewStatus('正在连接 Vega 实时预览…');
    liveHardware([]);
    readLivePreview(livePreview);
  });
  function refreshReturnedOverview() {
    if(document.hidden || !state.session || state.view!=='general' || overviewBusy || overviewStarted===null)return;
    if(livePreview) {
      // Only resume an explicit subscription, after the normal return-time session check.
      if(livePreview.paused) {
        livePreview.paused=false;
        livePreview.frameAt=Date.now();
        previewStatus('正在恢复实时预览…');
        readLivePreview(livePreview);
      }
      return;
    }
    const age=Date.now()-overviewStarted;
    // Two archive intervals. Returning to the tab never subscribes to a live stream.
    if(age<0 || age>=30000)void refreshOverview();
  }
  async function readOverviewNode(node_id) {
    const hardware=await request('/internal/members/general',{node_id},'POST',null,'application/vnd.aris.hardware+json');
    if(hardware.node_id!==node_id)throw Error('无法核对节点状态。');
    return {hardware};
  }
  async function refreshOverview() {
    if(overviewBusy || !state.session)return;
    const nodes=$('general-node').value?[$('general-node').value]:state.session.nodes;
    if(!nodes.length){overviewMessage('没有可查看的节点。');return;}
    const epoch=state.epoch,version=++overviewVersion;
    stopLivePreview();previewStatus('');overviewBusy=true;
    overviewStarted=Date.now();
    if($('gpu-dialog').open && openGpu){
      $('gpu-detail').replaceChildren(el('p','正在更新这张 GPU 的状态…','muted'));
    }
    $('refresh-general').disabled=$('general-node').disabled=$('overview-live-toggle').disabled=true;
    $('general-data').setAttribute('aria-busy','true');
    const expanded=[...$('general-data').querySelectorAll('.node-panel')]
      .filter(node=>node.querySelector('details').open).map(node=>node.dataset.nodeId);
    const ready=new Map(),pending=new Set(nodes),restoreOpen=new Set(expanded);
    const valid=()=>epoch===state.epoch && version===overviewVersion;
    overviewMessage('正在读取 GPU 状态…');
    overviewSnapshot=[];renderedHardware='';
    for(const id of ['overview-stats','general-data','overview-sample'])$(id).replaceChildren();
    try {
      const settled=await Promise.allSettled(nodes.map(async node=>{
        const result=await readOverviewNode(node);
        if(valid()){
          ready.set(node,result);pending.delete(node);
          if(pending.size){
            const partial=nodes.filter(id=>ready.has(id)).map(id=>ready.get(id));
            renderHardware(partial,false,[...pending],expanded.filter(id=>id===node));
            restoreOpen.delete(node);
            overviewMessage('已读取 '+ready.size+' / '+nodes.length+' 个节点');
          }
        }
        return result;
      }));
      if(!valid())return;
      const results=settled.filter(item=>item.status==='fulfilled').map(item=>item.value);
      if(results.length){
        overviewSnapshot=results;
        renderHardware(results,false,[],[...restoreOpen]);
      }
      else {
        overviewSnapshot=[];renderedHardware='';
        if($('gpu-dialog').open && openGpu){
          $('gpu-detail').replaceChildren(el('p','暂时无法读取这张 GPU 的状态。','muted'));
        }
        for(const id of ['overview-stats','general-data','overview-sample'])$(id).replaceChildren();
      }
      const missing=nodes.filter((_,i)=>settled[i].status==='rejected');
      overviewMessage(missing.length?missing.join('、')+' 的状态暂不可用，请稍后刷新。':'',Boolean(missing.length));
    } finally {
      if(epoch===state.epoch && version===overviewVersion){
        overviewBusy=false;$('refresh-general').disabled=$('general-node').disabled=false;
        $('overview-live-toggle').disabled=!overviewSnapshot.length || !state.session.live_preview_available;
        $('general-data').setAttribute('aria-busy','false');
      }
    }
  }
  $('overview-filters').addEventListener('submit',event=>{event.preventDefault();refreshOverview();});
  $('general-node').addEventListener('change',refreshOverview);
  $('refresh-general').addEventListener('click',()=>{void refreshOverview();void activity.show(true);});
  $('close-gpu').addEventListener('click',()=>$('gpu-dialog').close());
  $('gpu-dialog').addEventListener('close',()=>{openGpu=null;});
  window.addEventListener('pagehide',()=>clear({checkingSession:true}));
  window.addEventListener('pageshow',event=>{if(event.persisted)restoreSession();});
  document.addEventListener('visibilitychange',()=>{
    if(livePreview)previewVisibility(livePreview);
    if(!document.hidden && state.session)followLocation();
  });
  restoreSession();
})();
