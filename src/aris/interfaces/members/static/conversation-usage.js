"use strict";
window.ARISConversationUsage = ({$,call,session}) => {
  let identifier=null,version=0,busy=false;
  const panel=$('models-conversation-usage'),rows=$('models-conversation-usage-rows'),status=$('models-conversation-usage-status');
  const current=(epoch,token,id)=>epoch===session().epoch && Boolean(session().session) && token===version && id===identifier;
  const element=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node;};
  function message(text,error=false){status.textContent=text;status.classList.toggle('error',error);status.classList.toggle('working',busy);}
  function controls(){$('models-conversation-usage-refresh').disabled=busy || !identifier;}
  function reset(){version++;busy=false;rows.replaceChildren();$('models-conversation-usage-note').textContent='';$('models-conversation-usage-time').textContent='';panel.open=false;message('');controls();}
  function select(id){if(id===identifier)return;identifier=id;reset();panel.hidden=!id;}
  function clear(){identifier=null;reset();panel.hidden=true;}
  function pause(){version++;busy=false;message('');controls();}
  async function refresh(){
    if(!identifier || busy)return;
    const epoch=session().epoch,token=++version,id=identifier;busy=true;controls();message('正在读取本对话用量…');
    try{
      const value=await call({action:'conversation_usage',conversation_id:id});
      if(!current(epoch,token,id))return;
      if(value.conversation_id!==id)throw Error('无法核对本对话用量，请重试。');
      const totals=value.totals,format=number=>Number(number).toLocaleString('zh-CN');
      const metrics=[['已受理问题',format(value.accepted_questions)],['模型调用',format(totals.attempts)],['已知输入 Token',format(totals.known_input_tokens)],['已知输出 Token',format(totals.known_output_tokens)],['失败 / 中断',format(totals.failed)+' / '+format(totals.interrupted)],['费用估算',totals.missing_cost_reports?'未知':'$'+Number(totals.known_cost_usd).toFixed(6)]];
      rows.replaceChildren(...metrics.map(([label,value])=>{const row=element('div');row.append(element('dt',label),element('dd',value));return row;}));
      const notes=['成功 '+format(totals.completed)+' 次', '进行中 '+format(value.in_progress)+' 次'];
      if(totals.missing_input_reports || totals.missing_output_reports)notes.push('输入缺报 '+format(totals.missing_input_reports)+' 次，输出缺报 '+format(totals.missing_output_reports)+' 次；已知 Token 为已记录部分');
      if(totals.missing_cost_reports)notes.push('费用缺报 '+format(totals.missing_cost_reports)+' 次，总费用保持未知');
      if(totals.cost_basis==='configured_estimate')notes.push('按调用时保存的统一 Token 费率估算，以提供方账单为准'+(totals.missing_cost_reports?'；已知估算 $'+Number(totals.known_cost_usd).toFixed(6):''));
      $('models-conversation-usage-note').textContent=notes.join('。')+'。';
      $('models-conversation-usage-time').textContent='读取于 '+new Date(value.read_at).toLocaleString('zh-CN',{timeZone:session().session.actor.timezone || 'UTC'});
      message('');
    }catch(error){if(current(epoch,token,id))message(error.message,true);}
    finally{if(current(epoch,token,id)){busy=false;status.classList.toggle('working',false);controls();}}
  }
  const refreshVisible=()=>panel.open && identifier ? refresh() : Promise.resolve();
  panel.addEventListener('toggle',()=>{if(panel.open)refresh();});
  $('models-conversation-usage-refresh').addEventListener('click',refresh);
  return {select,clear,pause,refreshVisible};
};
