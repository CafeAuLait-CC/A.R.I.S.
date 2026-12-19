"use strict";
window.ARISModelUsage = ({$,call,session}) => {
  let version=0, busy=false, shown=null;
  const zone=()=>session().session?.actor?.timezone || Intl.DateTimeFormat().resolvedOptions().timeZone;
  let selectedZone;
  const current=epoch=>epoch===session().epoch && Boolean(session().session);
  const element=(tag,text,css)=>{const node=document.createElement(tag);if(text!==undefined)node.textContent=text;if(css)node.className=css;return node;};
  function status(text,error=false){$('models-usage-status').textContent=text;$('models-usage-status').classList.toggle('error',error);}
  function controls(){ $('models-usage-query').disabled=busy;$('models-usage-export').disabled=busy || !shown; }
  function forget(text=''){
    version++;busy=false;shown=null;$('models-usage').replaceChildren();$('models-usage-rows').replaceChildren();$('models-usage-breakdown').hidden=true;
    $('models-usage-range').textContent='';$('models-usage-note').textContent='';status(text);controls();
  }
  function dates(){
    const activeZone=zone(),today=window.arisCalendarRange(activeZone,'week')[1];
    if(selectedZone!==activeZone){
      const start=new Date(today+'T12:00:00Z');
      start.setUTCDate(start.getUTCDate()-6);
      $('models-usage-start').value=start.toISOString().slice(0,10);$('models-usage-end').value=today;
      selectedZone=activeZone;
    }
    for(const id of ['models-usage-start','models-usage-end'])$(id).max=today;
  }
  function configure(admin){
    dates();
    $('models-usage-scope-label').hidden=!admin;
    if(!admin && $('models-usage-scope').value!=='own'){$('models-usage-scope').value='own';forget();}
  }
  function clear(){
    forget();$('models-usage-period').value='all';$('models-usage-scope').value='own';$('models-usage-dates').hidden=true;
    for(const id of ['models-usage-start','models-usage-end'])$(id).required=false;
    selectedZone=null;dates();
  }
  function query(){
    const value={action:'usage',scope:$('models-usage-scope').value},kind=$('models-usage-period').value,now=new Date();
    if(kind==='all')return value;
    const activeZone=zone(),[monday,today]=window.arisCalendarRange(activeZone,'week');
    let from=kind==='week'?monday:today,to=today;
    if(kind==='previous_week')[from,to]=window.arisCalendarRange(activeZone,'previous_week');
    if(kind==='custom'){
      from=$('models-usage-start').value;to=$('models-usage-end').value;
      if(to>today)throw Error('结束日期不能晚于今天。');
    }
    const period=window.arisCalendarWindow(activeZone,from,to);
    if(Date.parse(period.start_at)>=now.getTime())throw Error('请选择今天或更早的日期。');
    if(Date.parse(period.end_at)<now.getTime())value.end_at=period.end_at;
    value.start_at=period.start_at;return value;
  }
  function renderUsage(value) {
    const totals = value.totals, format = number => Number(number).toLocaleString('zh-CN');
    const rows = [['调用尝试', format(totals.attempts)], ['已知输入 Token', format(totals.known_input_tokens)],
      ['已知输出 Token', format(totals.known_output_tokens)], ['成功', format(totals.completed)],
      ['失败 / 中断', format(totals.failed) + ' / ' + format(totals.interrupted)],
      ['费用估算', totals.missing_cost_reports ? '未知' : '$' + Number(totals.known_cost_usd).toFixed(6)]];
    $('models-usage').replaceChildren(...rows.map(([label, value]) => {
      const item = element('div'); item.append(element('dt', label), element('dd', value)); return item;
    }));
    const notes = [];
    if (totals.missing_input_reports || totals.missing_output_reports) notes.push('输入用量缺报 ' + format(totals.missing_input_reports) + ' 次，输出用量缺报 ' + format(totals.missing_output_reports) + ' 次');
    if (value.in_progress) notes.push(format(value.in_progress) + ' 次调用尚在进行');
    if (totals.missing_cost_reports) notes.push('未返回用量或没有可靠定价的调用，费用保持未知');
    if (totals.cost_basis === 'configured_estimate') notes.push('按各次调用保存的统一 Token 费率估算，实际费用以提供方账单为准'+(totals.missing_cost_reports ? '；已知估算 $'+Number(totals.known_cost_usd).toFixed(6) : ''));
    $('models-usage-note').textContent = notes.join('。');
    $('models-usage-breakdown').hidden = !value.by_model.length;
    $('models-usage-rows').replaceChildren(...value.by_model.map(group => {
      const tr = element('tr'), stats = group.totals;
      const protocol = {chat_completions:'Chat Completions API',openai_responses:'Responses API',anthropic_messages:'Anthropic API',chatgpt_responses:'ChatGPT'}[group.protocol] || group.protocol;
      const name = element('td'); name.append(element('strong',group.model),element('div',protocol,'muted small')); tr.append(name);
      for (const text of [format(stats.attempts) + (group.in_progress ? '（进行中 ' + format(group.in_progress) + '）' : ''), format(stats.known_input_tokens), format(stats.known_output_tokens), '输入 ' + format(stats.missing_input_reports) + ' / 输出 ' + format(stats.missing_output_reports), stats.missing_cost_reports ? '未知' : '$' + Number(stats.known_cost_usd).toFixed(6)]) tr.append(element('td',text));
      return tr;
    }));
    $('models-usage-more').textContent = value.groups_truncated ? '仅展开调用最多的 128 个模型；上方总量仍包含全部模型。' : '';

  }

  async function refresh(){
    let input;try{input=query();}catch(error){forget();status(error.message,true);return;}
    forget();busy=true;controls();status('正在读取用量…');const token=version,epoch=session().epoch;
    try{
      const value=await call(input);if(!current(epoch) || token!==version)return;
      shown=value;renderUsage(value);status('');
      const activeZone=zone(),clock=window.arisClockLabel(activeZone);
      const prefix=$('models-usage-period').value==='all'?'全部累计 · 截至 ':clock.format(value.start_at)+' – ';
      $('models-usage-range').textContent=prefix+clock.format(value.end_at)+' · '+activeZone;
    }catch(error){if(current(epoch) && token===version)status(error.message,true);}
    finally{if(current(epoch) && token===version){busy=false;controls();}}
  }
  async function download(){
    if(busy || !shown)return;
    const value=shown,token=version,epoch=session().epoch;busy=true;controls();status('正在准备 CSV…');
    try{
      const file=await call({action:'usage_export',scope:value.scope,start_at:value.start_at,end_at:value.end_at});
      if(!current(epoch) || token!==version)return;
      const url=URL.createObjectURL(new Blob([file.content],{type:'text/csv;charset=utf-8'})),link=element('a');
      link.href=url;link.download=file.filename;document.body.append(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);status('CSV 已准备好。');
    }catch(error){if(current(epoch) && token===version){shown=null;status(error.message,true);}}
    finally{if(current(epoch) && token===version){busy=false;controls();}}
  }
  $('models-usage-form').addEventListener('submit',event=>{event.preventDefault();refresh();});
  $('models-usage-period').addEventListener('change',()=>{
    dates();
    const custom=$('models-usage-period').value==='custom';$('models-usage-dates').hidden=!custom;
    for(const id of ['models-usage-start','models-usage-end'])$(id).required=custom;
    if(custom)forget('选择日期后点击查询。');else refresh();
  });
  $('models-usage-scope').addEventListener('change',refresh);
  for(const id of ['models-usage-start','models-usage-end'])$(id).addEventListener('change',()=>forget('日期已改变，请点击查询。'));
  $('models-usage-export').addEventListener('click',download);
  dates();return {clear,refresh,configure};
};
