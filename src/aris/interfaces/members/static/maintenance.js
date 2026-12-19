"use strict";
window.ARISMaintenanceCalendar = ({$,request,begin,session,held}) => {
  let generation=0,context=null,busy=false;
  const dialog=$('maintenance-dialog');
  const node=(tag,text,css)=>{const item=document.createElement(tag);if(text!==undefined)item.textContent=text;if(css)item.className=css;return item;};
  const message=(text,error=false)=>{const item=$('maintenance-message');item.textContent=text;item.classList.toggle('error',error);item.setAttribute('role',error?'alert':'status');};
  const active=token=>context && generation===token && context.epoch===session().epoch;
  const stamp=value=>context.label.format(value);
  const localDateInput=value=>context.clock.format(new Date(value));
  function setTime(input,value){
    input.value=value?localDateInput(value):'';
    if(value)context.originals.set(input,value);
  }
  // A shortcut may change the end only. Do not round a stored instant or
  // silently reinterpret a repeated or skipped local time.
  function weekExtension(){
    const snapshot=context?.common;
    if(!snapshot)return null;
    const {start_at,end_at}=snapshot.coverage,now=Date.now();
    if(!(Date.parse(start_at)<=now && now<Date.parse(end_at)))return null;
    const exact=value=>!(/\.\d*[1-9]/.test(value)) && context.clock.candidates(localDateInput(value)).includes(Date.parse(value));
    if(![snapshot.coverage,...snapshot.windows].every(w=>exact(w.start_at) && exact(w.end_at)))return null;
    const wall=new Date(localDateInput(end_at)+'Z');
    wall.setUTCDate(wall.getUTCDate()+7);
    if(wall.getUTCFullYear()>9999)return null;
    const choices=context.clock.candidates(wall.toISOString().slice(0,19));
    return choices.length===1?new Date(choices[0]):null;
  }
  function extendWeek(){
    if(!context?.data || held() || busy || !session().session?.maintenance_calendar_available ||
       !active(context.token) || $('maintenance-node').value!==context.node)return;
    const later=weekExtension();
    if(!later || $('maintenance-end').value!==context.originalEnd || $('maintenance-start').value!==context.originalStart){
      message('当前时间范围已变化，请手动核对结束时间。',true);return;
    }
    $('maintenance-end').value=localDateInput(later);
    $('maintenance-reviewed').checked=false;
    message('拟延长至 '+stamp(later)+'，尚未保存。请核对新增日期内的维护时段。');
    controls();
  }
  function controls(){
    $('open-maintenance').hidden=!session().session?.maintenance_calendar_available;
    $('open-maintenance').disabled=busy || held();
    $('maintenance-node').disabled=busy || held();
    for(const input of document.querySelectorAll('#maintenance-form input, #maintenance-form button'))input.disabled=busy || held() || !context?.data;
    $('add-maintenance-window').disabled=busy || held() || !context?.data || context.rows.length>=32;
    $('maintenance-extend-week').hidden=!context?.extension || $('maintenance-end').value!==context.originalEnd || $('maintenance-start').value!==context.originalStart;
  }
  function clear(){generation++;context=null;busy=false;dialog.close();$('maintenance-form').hidden=true;$('maintenance-windows').replaceChildren();$('maintenance-current').replaceChildren();$('maintenance-history-content').replaceChildren();$('maintenance-history').hidden=true;$('maintenance-reviewed').checked=false;message('');controls();}
  function addWindow(window=null){
    if(!context || context.rows.length>=32)return;
    const row=node('div',undefined,'maintenance-window'),start=node('input'),end=node('input'),remove=node('button','移除','quiet');
    start.type=end.type='datetime-local';start.step=end.step='1';start.required=end.required=true;remove.type='button';
    const a=node('label','维护开始'),b=node('label','维护结束');a.append(start);b.append(end);row.append(a,b,remove);
    if(window){setTime(start,window.start_at);setTime(end,window.end_at);}
    const value={row,start,end};context.rows.push(value);remove.addEventListener('click',()=>{context.rows=context.rows.filter(v=>v!==value);row.remove();$('maintenance-reviewed').checked=false;controls();});
    $('maintenance-windows').append(row);controls();
  }
  function render(data){
    const body=data.devices.map(d=>d.snapshot && JSON.stringify({coverage:d.snapshot.coverage,windows:d.snapshot.windows}));
    const first=data.devices[0];
    const common=body[0] && body.every(v=>v===body[0])?first.snapshot:null;
    const current=$('maintenance-current');
    if(common && data.devices.every(d=>d.model===first.model && d.source===first.source && d.reference.revision===first.reference.revision)){
      const card=node('p');
      const gpus=data.devices.map(d=>d.index).join('、');
      const version=first.source==='saved'?'版本 '+first.reference.revision:'已确认配置';
      const count=common.windows.length;
      card.append(node('strong','GPU '+gpus+' · '+first.model),
        node('span',' · '+version+' · '+(count?count+' 个维护时段':'无已知维护'),'muted small'));
      current.replaceChildren(card);
    }else{
      current.replaceChildren(...data.devices.map(d=>{
        const item=node('p');item.append(node('strong','GPU '+d.index+' · '+d.model));
        item.append(node('span',d.snapshot?' · '+(d.source==='saved'?'版本 '+d.reference.revision:'已确认配置')+' · '+stamp(d.snapshot.coverage.start_at)+' – '+stamp(d.snapshot.coverage.end_at):' · 尚未登记','muted small'));
        for(const w of d.snapshot?.windows || [])item.append(node('span','维护 · '+stamp(w.start_at)+' – '+stamp(w.end_at),'maintenance-existing small'));
        return item;
      }));
    }
    setTime($('maintenance-start'),common?.coverage.start_at);
    setTime($('maintenance-end'),common?.coverage.end_at);
    context.common=common;context.originalStart=$('maintenance-start').value;context.originalEnd=$('maintenance-end').value;
    context.extension=Boolean(weekExtension());
    context.rows=[];$('maintenance-windows').replaceChildren();for(const window of common?.windows || [])addWindow(window);
    $('maintenance-reviewed').checked=false;$('maintenance-form').hidden=false;
    $('maintenance-timezone').textContent='与预约日历一致 · '+context.zone;
    const history=data.history.map(v=>node('p',stamp(v.published_at)+' · '+v.gpu_count+' 张 GPU','muted small'));
    $('maintenance-history-content').replaceChildren(...history);$('maintenance-history').hidden=!history.length;
    if(!common)message('各 GPU 的范围不同或尚未登记，请明确填写共同的范围和时段。');
    else if(Date.parse(common.coverage.end_at)<=Date.now())message('日历已到期。请重新核对时间范围和维护时段。');
    else message('维护安排已核对至 '+stamp(common.coverage.end_at)+'。之后的时段暂不能新建或延长预约。');
    controls();
  }
  async function load(){
    if(held() || busy || !session().session?.maintenance_calendar_available)return;
    const id=$('maintenance-node').value;if(!session().session.nodes.includes(id))return;
    const zone=session().session.actor.timezone;
    const token=++generation;
    context={token,epoch:session().epoch,node:id,data:null,rows:[],zone,clock:window.arisZonedClock(zone),label:window.arisClockLabel(zone),originals:new WeakMap()};
    busy=true;$('maintenance-form').hidden=true;$('maintenance-current').replaceChildren();$('maintenance-history').hidden=true;message('正在读取维护日历…');controls();
    try{
      const data=await request('/internal/members/general',{node_id:id},'POST',null,'application/vnd.aris.maintenance-calendar+json');
      if(!active(token))return;
      if(data.node_id!==id || !Array.isArray(data.devices) || !data.devices.length || data.devices.length>16 || new Set(data.devices.map(v=>v.gpu_uuid)).size!==data.devices.length)throw Error('节点设备已变化，请重新打开日历。');
      if(data.devices.some(v=>(v.snapshot?.windows?.length || 0)>32))throw Error('原日历包含较多时段，需要先核对后再编辑。');
      context.data=data;busy=false;render(data);
    }catch(error){if(active(token))message(error.code==='PERMISSION_DENIED'?'当前账号无权管理维护日历，请刷新页面。':error.message || '维护日历暂不可用。',true);}
    finally{if(active(token)){busy=false;controls();}}
  }
  function open(){
    if(held() || busy || !session().session?.maintenance_calendar_available)return;
    clear();const nodes=session().session.nodes;
    $('maintenance-node').replaceChildren(...nodes.map(id=>new Option(id,id)));
    $('maintenance-node').value=nodes.includes($('calendar-node').value)?$('calendar-node').value:nodes[0];
    dialog.showModal();load();
  }
  function range(a,b){
    const parse=input=>{
      const original=context.originals.get(input);
      const text=input.value.length===16?input.value+':00':input.value;
      if(original && localDateInput(original)===text && /\.\d*[1-9]/.test(original))
        throw Error('原记录含不足一秒的时间，请明确填写新的整秒时间后再确认。');
      const value=context.clock.resolve(text,original?Date.parse(original):null);
      if(value.getUTCFullYear()<1 || value.getUTCFullYear()>9999)throw Error('请选择有效的日期。');
      return value.toISOString().replace('.000Z','Z');
    };
    const start_at=parse(a),end_at=parse(b);if(end_at<=start_at)throw Error('结束时间需要晚于开始时间。');return {start_at,end_at};
  }
  function save(event){
    event.preventDefault();if(!context?.data || busy || held() || !active(context.token) ||
      !session().session?.maintenance_calendar_available || context.node!==$('maintenance-node').value)return;
    try{
      if(!$('maintenance-reviewed').checked)throw Error('请先核对并勾选维护安排确认。');
      const coverage=range($('maintenance-start'),$('maintenance-end'));
      const windows=context.rows.map(v=>range(v.start,v.end)).sort((a,b)=>a.start_at.localeCompare(b.start_at));
      for(let i=0;i<windows.length;i++)if(windows[i].start_at<coverage.start_at || windows[i].end_at>coverage.end_at || (i && windows[i].start_at<windows[i-1].end_at))throw Error('维护时段需要位于已核对范围内，且互不重叠。');
      const parameters={node_id:context.node,targets:context.data.devices.map(v=>({gpu_uuid:v.gpu_uuid,expected:v.reference})),coverage,windows,confirmed_review:true};
      const lines=[context.node+' · '+context.data.devices.length+' 张 GPU · '+context.zone,'已核对：'+stamp(coverage.start_at)+' – '+stamp(coverage.end_at),...windows.map(v=>'维护：'+stamp(v.start_at)+' – '+stamp(v.end_at)),windows.length?'覆盖范围内其他时段无已知维护。':'上述范围内无已知维护。','已有预约保持不变；保存后会显示与维护冲突的已有预约数量。'];
      if(context.common && Date.parse(coverage.end_at)>Date.parse(context.common.coverage.end_at))
        lines.splice(1,0,'原截止时间 '+stamp(context.common.coverage.end_at)+' → '+stamp(coverage.end_at));
      const {token,node:id}=context;
      const returnToCalendar=()=>{
        if(!active(token) || held() || busy || dialog.open || $('maintenance-node').value!==id ||
           !session().session?.maintenance_calendar_available)return;
        $('maintenance-reviewed').checked=false;
        message('修改已保留在表单中，尚未保存。');
        controls();dialog.showModal();
      };
      dialog.close();begin('maintenance.publish_calendar',parameters,[],null,{title:'确认维护日历',lines,scope:{type:'node',id},returnToCalendar,onSaved:async()=>clear()});
    }catch(error){message(error.message,true);}
  }
  $('open-maintenance').addEventListener('click',open);$('maintenance-node').addEventListener('change',load);$('maintenance-form').addEventListener('submit',save);$('add-maintenance-window').addEventListener('click',()=>{addWindow();$('maintenance-reviewed').checked=false;});
  $('maintenance-extend-week').addEventListener('click',extendWeek);
  $('maintenance-form').addEventListener('input',event=>{
    if(event.target!==$('maintenance-reviewed'))$('maintenance-reviewed').checked=false;
    if(event.target===$('maintenance-start') || event.target===$('maintenance-end')){
      message('时间范围已编辑，尚未保存。请核对维护时段。');controls();
    }
  });
  for(const id of ['close-maintenance','cancel-maintenance'])$(id).addEventListener('click',clear);
  dialog.addEventListener('cancel',event=>{event.preventDefault();clear();});
  return {controls,clear,open};
};
