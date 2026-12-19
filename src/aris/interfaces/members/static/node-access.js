"use strict";
window.ARISNodeReservationAccess = ({$,request,begin,session,selected,held,notice}) => {
  let generation=0,context=null,busy=false;
  const node=(tag,value,css)=>{const item=document.createElement(tag);if(value!==undefined)item.textContent=value;if(css)item.className=css;return item;};
  const dialog=$('node-access-dialog');
  const message=(text,error=false)=>{const target=$('node-access-message');target.textContent=text;target.classList.toggle('error',error);target.setAttribute('role',error?'alert':'status');};
  const active=token=>context && token===generation && context.epoch===session().epoch;
  function controls(){
    const available=session().session?.node_reservation_access_available===true;
    $('manage-node-access').hidden=!available;
    $('manage-node-access').disabled=busy || held();
    $('save-node-access').disabled=busy || held() || !context?.data;
    if(context)for(const inputs of context.inputs.values())for(const item of inputs.values())item.input.disabled=busy || held() || !item.editable;
  }
  function clear(){generation++;context=null;busy=false;dialog.close();$('node-access-head').replaceChildren();$('node-access-body').replaceChildren();message('');controls();}
  function render(data){
    const head=node('tr');head.append(node('th','成员'));for(const id of data.node_ids){const cell=node('th',id);cell.scope='col';head.append(cell);}head.append(node('th','说明'));$('node-access-head').replaceChildren(head);
    const rows=[];
    for(const member of data.members){
      const row=node('tr'),name=node('th',member.display_name);name.scope='row';if(!member.active)name.append(node('small',' · 已停用','muted'));row.append(name);
      const inputs=new Map();
      for(const permission of member.nodes){
        const cell=node('td'),input=node('input');input.type='checkbox';input.checked=permission.selected;input.indeterminate=permission.can_create!==permission.can_extend;
        input.setAttribute('aria-label',member.display_name+' · '+permission.node_id+' 预约权限');
        const editable=permission.editable && (member.active || permission.selected);
        input.disabled=!editable;cell.append(input);row.append(cell);inputs.set(permission.node_id,{input,editable});
      }
      const other=member.nodes.filter(v=>!v.editable).map(v=>v.node_id+'：'+v.other_roles.join(', '));
      row.append(node('td',other.length?'其他角色控制（保持）：'+other.join('；'):member.active?'可调整':'可撤销原有权限；新增权限需先恢复账户','muted small'));
      context.inputs.set(member.user_id,inputs);rows.push(row);
    }
    $('node-access-body').replaceChildren(...rows);message('可一次编辑这些成员的多个节点。保存前会显示变更清单。');controls();
  }
  async function open(){
    if(held() || busy || !session().session?.node_reservation_access_available)return;
    const members=selected();
    if(!members.length || members.length>8 || members.some(v=>!v?.user_id)){notice('请先勾选 1–8 位已登记的 A.R.I.S. 成员。',true);return;}
    clear();const token=generation,ids=members.map(v=>v.user_id);
    context={epoch:session().epoch,inputs:new Map(),data:null};busy=true;message('正在读取节点权限…');dialog.showModal();controls();
    try{
      const data=await request('/internal/members/general',{user_ids:ids},'POST',null,'application/vnd.aris.node-reservation-access+json');
      if(!active(token))return;
      if(!Array.isArray(data.members) || data.members.length!==ids.length || new Set(data.members.map(v=>v.user_id)).size!==ids.length || data.members.some(v=>!ids.includes(v.user_id)) || !Array.isArray(data.node_ids) || !data.node_ids.length || data.node_ids.some(v=>!session().session.nodes.includes(v)))throw new Error('成员或节点范围已变化，请重新选择。');
      context.data=data;busy=false;render(data);
    }catch(error){if(active(token))message(error.code==='PERMISSION_DENIED'?'当前账号已无权限管理节点，请刷新成员页。':error.code==='CONFIGURATION_ERROR'?'预约角色设置需要核对，当前权限保持不变。':error.message || '暂时无法读取节点权限。',true);}
    finally{if(active(token)){busy=false;controls();}}
  }
  function save(event){
    event.preventDefault();if(!context?.data || busy || held())return;
    const changes=[],lines=[];
    for(const member of context.data.members){
      const node_ids=[...context.inputs.get(member.user_id)].filter(([,v])=>v.input.checked).map(([id])=>id).sort();
      const previous=member.nodes.filter(v=>v.selected).map(v=>v.node_id).sort();
      if(JSON.stringify(node_ids)===JSON.stringify(previous))continue;
      changes.push({user_id:member.user_id,node_ids,expected_fingerprint:member.fingerprint});
      const added=node_ids.filter(v=>!previous.includes(v)),removed=previous.filter(v=>!node_ids.includes(v));
      lines.push(member.display_name+'：'+[added.length?'允许 '+added.join('、'):null,removed.length?'撤销 '+removed.join('、'):null].filter(Boolean).join('；'));
    }
    if(!changes.length){message('尚未更改节点权限。');return;}
    const parameters={expected_revision:context.data.revision,policy_fingerprint:context.data.policy_fingerprint,changes};
    const token=generation;
    const returnToForm=()=>{
      if(!active(token) || busy || held() || dialog.open || !session().session?.node_reservation_access_available)return;
      const ids=new Set(selected().map(member=>member.user_id));
      if(ids.size!==context.data.members.length || context.data.members.some(member=>!ids.has(member.user_id)))return;
      controls();dialog.showModal();
    };
    dialog.close();
    begin('identity.manage_node_reservations',parameters,[],null,{title:'确认节点预约权限',lines:[...lines,'撤销将阻止该节点上的新建和延长预约；已有预约保留，本人仍可查看、取消或释放。'],scope:{type:'global',id:'*'},returnToForm});
  }
  $('manage-node-access').addEventListener('click',open);$('node-access-form').addEventListener('submit',save);
  for(const id of ['close-node-access','cancel-node-access'])$(id).addEventListener('click',clear);
  dialog.addEventListener('cancel',event=>{event.preventDefault();clear();});
  return {controls,clear,open};
};
