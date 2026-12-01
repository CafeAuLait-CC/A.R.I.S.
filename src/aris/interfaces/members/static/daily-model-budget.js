"use strict";
window.ARISDailyModelBudget = ({$,call,session,held=()=>false}) => {
  let version=0, busy=false, saving=false, shown=null, proposed=null, admin=false, dirty=false;
  const current=epoch=>epoch===session().epoch && Boolean(session().session);
  const element=(tag,text)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;return node;};
  const labels={unlimited:'不限额',available:'可以继续提问',token_limit:'今日 Token 已达到阈值',cost_limit:'今日估算费用已达到阈值',usage_unverified:'部分 Token 用量缺报，暂时无法核对预算',cost_unverified:'部分费用未知，暂时无法核对预算'};
  function status(text,error=false,working=false){const node=$('models-budget-status');node.textContent=text;node.classList.toggle('error',error);node.classList.toggle('working',working);}
  function controls(){
    $('models-budget-refresh').disabled=busy || saving || Boolean(proposed);
    $('models-budget-save').disabled=!admin || !shown || busy || saving || Boolean(proposed) || held();
    for(const id of ['models-budget-zone','models-budget-tokens','models-budget-cost'])$(id).disabled=!admin || busy || saving || Boolean(proposed);
    for(const id of ['models-budget-confirm','models-budget-cancel','models-budget-close'])$(id).disabled=saving;
  }
  function close(){if(saving)return;proposed=null;$('models-budget-dialog').close();$('models-budget-saving').textContent='';controls();}
  function pause(){version++;busy=saving=false;proposed=null;$('models-budget-dialog').close();controls();}
  function clear(){
    pause();shown=null;dirty=false;admin=false;$('models-daily-budget').open=false;$('models-budget-form').hidden=true;
    $('models-budget-summary').textContent='';$('models-budget-period').textContent='';$('models-budget-totals').replaceChildren();
    $('models-budget-zone').value='America/Vancouver';$('models-budget-tokens').value='0';$('models-budget-cost').value='0';status('');controls();
  }
  function configure(value){if(admin!==value){clear();admin=value;}$('models-budget-form').hidden=!admin;controls();}
  function render(value){
    shown=value;admin=value.can_manage;dirty=false;$('models-budget-form').hidden=!admin;
    $('models-budget-summary').textContent=labels[value.state] || '暂时无法核对预算';
    const settings=value.settings;
    $('models-budget-period').textContent='按 '+settings.timezone+' 的自然日核对，午夜重置。Token：'+(settings.daily_limit_tokens?Number(settings.daily_limit_tokens).toLocaleString('zh-CN'):'不限')+'；费用估算：'+(Number(settings.daily_limit_usd)?'$'+settings.daily_limit_usd:'不限')+'。';
    if(!Array.from($('models-budget-zone').options).some(option=>option.value===settings.timezone))$('models-budget-zone').append(new Option(settings.timezone,settings.timezone));
    $('models-budget-zone').value=settings.timezone;$('models-budget-tokens').value=String(settings.daily_limit_tokens);$('models-budget-cost').value=settings.daily_limit_usd;
    const rows=[];
    if(admin && value.totals){const totals=value.totals;
      rows.push(['今日已知 Token',Number(totals.known_input_tokens+totals.known_output_tokens).toLocaleString('zh-CN')]);
      rows.push(['今日费用估算',(totals.missing_cost_reports?'已知 ':'')+'$'+Number(totals.known_cost_usd).toFixed(6)]);
      if(totals.missing_input_reports || totals.missing_output_reports || totals.missing_cost_reports)rows.push(['缺报次数','输入 '+totals.missing_input_reports+' / 输出 '+totals.missing_output_reports+' / 费用 '+totals.missing_cost_reports]);
      if(value.in_progress)rows.push(['进行中',String(value.in_progress)]);
    }
    $('models-budget-totals').replaceChildren(...rows.map(([name,text])=>{const node=element('div');node.append(element('dt',name),element('dd',text));return node;}));controls();
  }
  async function refresh(){
    if(busy || saving || proposed)return;const epoch=session().epoch,token=++version;busy=true;controls();status('正在读取预算…',false,true);
    try{const value=await call({action:'daily_budget'});if(!current(epoch) || token!==version)return;render(value);status('');}
    catch(error){if(current(epoch) && token===version){shown=null;status(error.message,true);}}
    finally{if(current(epoch) && token===version){busy=false;controls();}}
  }
  async function refreshVisible(){if($('models-daily-budget').open && !dirty)await refresh();}
  function review(event){
    event.preventDefault();if(!admin || !shown || busy || saving || proposed || held())return;
    try{
      const tokens=Number($('models-budget-tokens').value || 0),cost=$('models-budget-cost').value.trim() || '0',timezone=$('models-budget-zone').value;
      if(!Number.isInteger(tokens) || tokens<0 || tokens>1000000000000)throw Error('Token 阈值须为 0 至 1,000,000,000,000 的整数。');
      if(!/^\d{1,7}(?:\.\d{1,6})?$/.test(cost) || Number(cost)>1000000)throw Error('费用阈值须为 0 至 1,000,000 USD，最多六位小数。');
      if(!timezone)throw Error('请选择预算时区。');
      proposed={expected_version:shown.version,settings:{timezone,daily_limit_tokens:tokens,daily_limit_usd:cost}};
      const rows=[['范围','整个工作区的全部模型，包括个人连接'],['自然日时区',timezone],['每日 Token',tokens?tokens.toLocaleString('zh-CN'):'不限'],['每日费用估算',Number(cost)?'$'+cost:'不限']];
      $('models-budget-review').replaceChildren(...rows.flatMap(([name,text])=>[element('dt',name),element('dd',text)]));
      $('models-budget-saving').textContent='';$('models-budget-dialog').showModal();controls();
    }catch(error){status(error.message,true);}
  }
  async function confirm(){
    if(!proposed || saving || !admin)return;const request=proposed,epoch=session().epoch,token=++version;saving=true;controls();
    $('models-budget-saving').textContent='正在保存…';$('models-budget-saving').classList.add('working');
    try{
      const value=await call({action:'save_daily_budget',request});if(!current(epoch) || token!==version)return;
      render(value);proposed=null;$('models-budget-dialog').close();status('预算已保存。');
    }catch(error){if(current(epoch) && token===version){proposed=null;$('models-budget-dialog').close();status(error.name==='AbortError'?'暂时无法确认保存结果，请重新读取预算后核对。':error.message,true);}}
    finally{if(current(epoch) && token===version){saving=false;$('models-budget-saving').classList.remove('working');controls();}}
  }
  $('models-daily-budget').addEventListener('toggle',()=>{if($('models-daily-budget').open)refreshVisible();});
  $('models-budget-refresh').addEventListener('click',refresh);
  $('models-budget-form').addEventListener('submit',review);
  for(const id of ['models-budget-zone','models-budget-tokens','models-budget-cost'])$(id).addEventListener('input',()=>{dirty=true;});
  for(const id of ['models-budget-cancel','models-budget-close'])$(id).addEventListener('click',close);
  $('models-budget-dialog').addEventListener('cancel',event=>{if(saving)event.preventDefault();else close();});
  $('models-budget-confirm').addEventListener('click',confirm);
  return {clear,configure,refreshVisible,pause,controls};
};
