"use strict";
window.ARISReservationAdministration = ({$,request,begin,session,held}) => {
  let generation=0,context=null,busy=false;
  const dialog=$('reservation-admin-dialog');
  const node=(tag,text,css)=>{const item=document.createElement(tag);if(text!==undefined)item.textContent=text;if(css)item.className=css;return item;};
  const message=(text,error=false)=>{const item=$('reservation-admin-message');item.textContent=text;item.classList.toggle('error',error);item.setAttribute('role',error?'alert':'status');};
  const active=token=>context && generation===token && context.epoch===session().epoch;
  const stamp=value=>context.label.format(value);
  function controls(){
    $('open-reservation-admin').hidden=!session().session?.reservation_administration_available;
    $('open-reservation-admin').disabled=busy || held();
    for(const id of ['reservation-admin-node','reservation-admin-filter','refresh-reservation-admin'])$(id).disabled=busy || held();
    $('previous-reservation-admin').disabled=busy || held() || !context?.previous.length;
    $('next-reservation-admin').disabled=busy || held() || !context?.next;
    for(const button of document.querySelectorAll('#reservation-admin-records button'))button.disabled=busy || held();
  }
  function clear(){generation++;context=null;busy=false;dialog.close();$('reservation-admin-records').replaceChildren();message('');controls();}
  function change(row,operation,trigger){
    if(busy || held() || !context || !session().session?.reservation_administration_available)return;
    if(!row[operation==='cancel'?'can_cancel':'can_release'])return;
    const reservation=row.reservation,title=operation==='cancel'?'取消预约':'释放预约';
    const parameters={reservation_id:reservation.id,expected_owner_id:row.owner_id,expected_version:reservation.version,boundary_fingerprint:context.boundary,reason:operation==='cancel'?'Cancelled by administrator from member portal.':'Released by administrator from member portal.'};
    const lines=[row.owner_name+' · '+row.device.node_id+' · GPU '+row.device.index,
      stamp(reservation.start_at)+' – '+stamp(reservation.end_at),
      reservation.purpose?'用途：'+reservation.purpose:'',
      '由管理员'+(operation==='cancel'?'取消尚未开始的时段。':'释放剩余预约时段。'),
      '保留原所有者、原计划时段及历史，不会停止 GPU 程序。'].filter(Boolean);
    const token=generation;
    const returnToForm=()=>{
      if(!active(token) || busy || held() || dialog.open || !session().session?.reservation_administration_available)return;
      controls();dialog.showModal();trigger?.focus?.({preventScroll:true});
    };
    dialog.close();begin('reservation.admin_'+operation,parameters,[],null,{title:'确认管理员'+title,lines,scope:{type:'global',id:'*'},returnToForm,onSaved:()=>load(true)});
  }
  function render(data){
    const states={pending:'等待确认',confirmed:'已预约',active:'进行中',completed:'已结束',cancelled:'已取消',rejected:'未通过',reclaiming:'正在回收预约'};
    const cards=data.items.map(row=>{
      const article=node('article',undefined,'reservation-admin-card'),header=node('header');
      header.append(node('h3',row.owner_name+' · GPU '+row.device.index),node('span',states[row.reservation.status] || row.reservation.status,'status-badge'));
      article.append(header,node('p',row.device.node_id+' · '+row.device.model,'muted small'),node('p',stamp(row.reservation.start_at)+' – '+stamp(row.reservation.end_at)));
      if(row.reservation.purpose)article.append(node('p',row.reservation.purpose,'reservation-admin-purpose'));
      if(row.maintenance_conflict===true)article.append(node('p','与已登记的维护时段相交','reservation-admin-warning'));
      const actions=node('div',undefined,'dialog-actions');
      for(const operation of ['cancel','release'])if(row[operation==='cancel'?'can_cancel':'can_release']){
        const button=node('button',operation==='cancel'?'取消预约':'释放预约','quiet danger');button.type='button';button.addEventListener('click',()=>change(row,operation,button));actions.append(button);
      }
      if(actions.children.length)article.append(actions);return article;
    });
    $('reservation-admin-records').replaceChildren(...cards);
    message((cards.length?cards.length+' 条预约':'当前范围没有可显示的预约')+' · 核对于 '+stamp(data.generated_at));controls();
  }
  async function load(afterSave=false){
    if((held() && !afterSave) || busy || !context || !session().session?.reservation_administration_available)return;
    const token=++generation,query={node_id:context.node,upcoming_only:context.upcoming,limit:20,cursor:context.cursor};
    busy=true;message('正在读取预约…');controls();
    try{
      const data=await request('/internal/members/general',query,'POST',null,'application/vnd.aris.administrative-reservations+json');
      if(!active(token))return;
      if(data.node_id!==context.node || !Array.isArray(data.items) || data.items.length>20 || data.items.some(v=>v.device.node_id!==context.node))throw Error('预约节点范围已变化，请重新打开。');
      if(!/^[0-9a-f]{64}$/.test(data.boundary_fingerprint))throw Error('管理范围已变化，请重新打开。');
      context.boundary=data.boundary_fingerprint;context.next=data.next_cursor;render(data);
    }catch(error){if(active(token)){$('reservation-admin-records').replaceChildren();message(error.code==='PERMISSION_DENIED'?'当前账号无权管理这些预约，请刷新页面。':error.message || '预约暂不可用。',true);}}
    finally{if(active(token)){busy=false;controls();}}
  }
  function reset(){
    if(busy || held() || !context)return;
    context.node=$('reservation-admin-node').value;context.upcoming=$('reservation-admin-filter').value==='upcoming';context.cursor=null;context.next=null;context.previous=[];load();
  }
  function open(){
    if(held() || busy || !session().session?.reservation_administration_available)return;
    const prior=context?.node;clear();$('reservation-admin-node').replaceChildren(...session().session.nodes.map(id=>new Option(id,id)));
    const chosen=$('calendar-node').value;
    const preferred=session().session.nodes.includes(chosen)?chosen:prior;
    if(preferred && session().session.nodes.includes(preferred))$('reservation-admin-node').value=preferred;
    $('reservation-admin-filter').value='upcoming';context={epoch:session().epoch,label:window.arisClockLabel(session().session.actor.timezone),node:$('reservation-admin-node').value,upcoming:true,cursor:null,next:null,previous:[]};dialog.showModal();load();
  }
  $('open-reservation-admin').addEventListener('click',open);$('refresh-reservation-admin').addEventListener('click',()=>load());
  for(const id of ['reservation-admin-node','reservation-admin-filter'])$(id).addEventListener('change',reset);
  $('next-reservation-admin').addEventListener('click',()=>{if(busy || held() || !context?.next)return;context.previous.push(context.cursor);context.cursor=context.next;context.next=null;load();});
  $('previous-reservation-admin').addEventListener('click',()=>{if(busy || held() || !context?.previous.length)return;context.cursor=context.previous.pop();context.next=null;load();});
  $('close-reservation-admin').addEventListener('click',clear);dialog.addEventListener('cancel',event=>{event.preventDefault();clear();});
  return {controls,clear,open};
};
