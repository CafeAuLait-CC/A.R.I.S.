"use strict";
window.createMonthlyUsage = function ({el,request,lock,message,isBusy,selection}) {
  let active=false, version=0, current=null, input=null, dayVersion=0, dayButtons=[], openDate=null, dayTrigger=null;
  const text=(tag,value,style)=>{const item=document.createElement(tag);item.textContent=value;if(style)item.className=style;return item;};
  const hours=value=>value===null?'—':(value/3600000000).toLocaleString('zh-CN',{maximumFractionDigits:3});
  const stable=value=>JSON.stringify(value,(_,item)=>item && typeof item==='object' && !Array.isArray(item)?Object.fromEntries(Object.entries(item).sort(([a],[b])=>a.localeCompare(b))):item);
  const hasDay=day=>openDate===day && !el('monthly-day-detail').hidden;
  function revealDay(){if(openDate && !el('monthly-day-detail').hidden && !el('monthly-results').hidden){el('monthly-day-title').focus();el('monthly-day-detail').scrollIntoView?.({block:'nearest'});}}
  function clearDay(restoreFocus=false){const trigger=dayTrigger;dayVersion++;openDate=dayTrigger=null;el('monthly-day-detail').hidden=true;el('monthly-day-gpus').replaceChildren();for(const id of ['monthly-day-title','monthly-day-context','monthly-day-totals','monthly-day-note'])el(id).textContent='';for(const button of dayButtons)button.setAttribute('aria-expanded','false');if(restoreFocus && trigger && !trigger.disabled)trigger.focus();}
  async function openDay(day,button){
    if(isBusy() || !current || !input || day.state!=='saved')return;
    if(openDate===day.day){clearDay(true);return;}
    clearDay();const operation=version,ticket=++dayVersion,source=current,query={...input,timezone:source.timezone,expected_day:day};
    openDate=day.day;dayTrigger=button;
    const visible=()=>operation===version && ticket===dayVersion && current===source;
    lock(true);button.setAttribute('aria-expanded','true');el('monthly-day-detail').hidden=false;el('monthly-day-title').textContent=day.day+' · 正在读取…';
    try{
      const result=await(await request('monthly/day',query)).json();if(!visible())return;
      if(result.node_id!==query.node_id || result.mode!==query.mode || result.month!==query.month || result.timezone!==query.timezone || stable(result.day)!==stable(day) || !Array.isArray(result.gpus) || result.gpus.length>128)throw Error('当天用量与本月查询不同，请重新查询本月。');
      el('monthly-day-title').textContent=day.day+' · '+(query.mode==='mine'?'我的用量':'节点用量');
      el('monthly-day-context').textContent=query.node_id+' · '+query.timezone+' · 与本月查询的统计结果一致';
      const amount=value=>value===null?'尚未核实':hours(value)+' GPU 小时';
      el('monthly-day-totals').textContent=`已记录 ${amount(day.recorded_microseconds)} · 短空档 ${amount(day.retained_gap_microseconds)} · 会话占用 ${amount(day.session_microseconds)}`;
      el('monthly-day-note').textContent=(day.coverage==='complete'?'':'当天覆盖不完整，以下为已核实的用量。')+'按 GPU 列出已记录用量；核实短空档计入上方会话占用。';
      const rows=result.gpus.map(gpu=>{const row=text('tr','');row.append(text('td',Number.isInteger(gpu.index)?'GPU '+gpu.index:'历史 GPU（编号未知）'),text('td',hours(gpu.recorded_microseconds),'number'));return row;});
      if(!rows.length){const row=text('tr',''),cell=text('td','当天没有已核实的使用。','muted');cell.colSpan=2;row.append(cell);rows.push(row);}
      el('monthly-day-gpus').replaceChildren(...rows);revealDay();message('');
    }catch(error){if(visible()){clearDay();message(error.message,true);}}
    finally{if(operation===version)lock(false);}
  }
  el('monthly-day-close').addEventListener('click',()=>{clearDay(true);message('');});
  async function openLinkedDay(day){
    if(hasDay(day))return true;
    const value=current?.days.find(value=>value.day===day && value.state==='saved'),button=dayButtons.find(button=>button.dataset.day===day);
    if(!value || !button){clearDay();message('这一天没有可查看的已保存汇总，请重新选择日期。',true);return false;}
    await openDay(value,button);return hasDay(day);
  }
  function fromLink(params,nodes){
    if(!params.has('node') && !params.has('month') && !params.has('day'))return null;
    const node=params.get('node'),month=params.get('month'),day=params.get('day');
    if(params.getAll('node').length!==1 || params.getAll('month').length!==1
      || !/^\d{4}-(?:0[1-9]|1[0-2])$/.test(month || '')
      || Number(month.slice(0,4))<1970 || Number(month.slice(0,4))>9998
      || !nodes.some(item=>item.node_id===node && item.mine))
      return {error:'这份本人月度用量链接不可用，请重新选择有权限的节点和月份。'};
    if(params.has('day') && (params.getAll('day').length!==1 || !/^\d{4}-\d{2}-\d{2}$/.test(day || '') || day.slice(0,7)!==month || Number(day.slice(8))<1 || Number(day.slice(8))>new Date(Date.UTC(Number(month.slice(0,4)),Number(month.slice(5)),0)).getUTCDate()))
      return {error:'这份本人每日用量链接不可用，请重新选择有权限的节点和日期。'};
    return {node,month,...(day?{day}:{})};
  }
  const exportButtons=['monthly-csv','monthly-report'];
  function clear(){clearDay();dayButtons=[];current=input=null;el('monthly-days').replaceChildren();for(const id of ['monthly-period','monthly-total','monthly-note','monthly-read-at'])el(id).textContent='';exportButtons.forEach(id=>el(id).disabled=true);}
  function render(result){
    el('monthly-period').textContent=`${result.node_id} · ${result.mode==='mine'?'我的用量':'节点用量'} · ${result.month.slice(0,7)} · ${result.timezone}`;
    el('monthly-total').textContent=result.recorded_microseconds===null?'暂无已保存用量':`已保存用量 ${hours(result.recorded_microseconds)} GPU 小时${result.session_microseconds!==null?` · 会话占用 ${hours(result.session_microseconds)} GPU 小时`:''}`;
    const pending=result.days.filter(day=>day.state==='not_saved').length,notClosed=result.days.filter(day=>day.state==='not_closed').length,partial=result.days.filter(day=>day.state==='saved' && day.coverage!=='complete').length;
    el('monthly-note').textContent=`已保存 ${result.saved_days} / ${result.days.length} 天${pending?` · ${pending} 天尚无汇总`:''}${notClosed?` · ${notClosed} 天尚未结束`:''}${partial?` · ${partial} 天覆盖不完整`:''}。只合计已保存的用量；没有保存结果的日期不计为零。`;
    const max=Math.max(1,...result.days.map(day=>day.recorded_microseconds || 0));
    el('monthly-days').replaceChildren(...result.days.map(day=>{
      const row=text('div','','usage-month-day'),date=text(day.state==='saved'?'button':'span',day.day.slice(5),'usage-month-date');
      if(day.state==='saved'){date.type='button';date.dataset.day=day.day;date.classList.add('usage-month-open');date.setAttribute('aria-label',day.day+' 查看当日用量');date.setAttribute('aria-controls','monthly-day-detail');date.setAttribute('aria-expanded','false');date.disabled=isBusy();date.addEventListener('click',()=>openDay(day,date));dayButtons.push(date);}
      const amount=text('span',day.state==='saved'?`${hours(day.recorded_microseconds)} GPU 小时`:day.state==='not_closed'?'尚未结束':'暂无汇总','usage-month-value');
      const ns='http://www.w3.org/2000/svg',svg=document.createElementNS(ns,'svg'),bar=document.createElementNS(ns,'rect');
      svg.setAttribute('viewBox','0 0 100 5');svg.setAttribute('preserveAspectRatio','none');svg.setAttribute('aria-hidden','true');svg.classList.add('usage-month-bar');bar.setAttribute('width',String((day.recorded_microseconds || 0)/max*100));bar.setAttribute('height','5');svg.append(bar);
      if(day.state!=='saved')row.classList.add('usage-month-missing');
      row.append(date,svg,amount);
      if(day.state==='saved' && day.coverage!=='complete')row.append(text('span','部分覆盖','usage-month-quality'));
      return row;
    }));
    const stamp=new Intl.DateTimeFormat('zh-CN',{timeZone:result.timezone,dateStyle:'short',timeStyle:'short'});
    el('monthly-read-at').textContent=`读取于 ${stamp.format(new Date(result.read_at))} · 日汇总保留当时的结果，已采用的报告修订计入本次读取。`;
    exportButtons.forEach(id=>el(id).disabled=false);
  }
  function weekLinks({node_id:node,mode,month,day},nodes,lastSunday){
    if(!['mine','node'].includes(mode) || !nodes.some(row=>row.node_id===node && row[mode]))return null;
    const date=new Date((day || month+'-01')+'T00:00:00Z');
    if(!(date.getUTCFullYear()>=1970 && date.getUTCFullYear()<=9998))return null;
    date.setUTCDate(date.getUTCDate()-(date.getUTCDay()+6)%7);
    const links=text('div','','usage-week-alternates');
    const label=iso=>iso.slice(5).replace('-','/');
    for(let i=0;i<6;i++){
      const monday=date.toISOString().slice(0,10);
      date.setUTCDate(date.getUTCDate()+6);
      const sunday=date.toISOString().slice(0,10);
      if(sunday>lastSunday || monday.slice(0,7)>month)break;
      if(monday<'1970-01-01'){date.setUTCDate(date.getUTCDate()+1);continue;}
      const link=text('a',day?'查看 '+label(day)+' 当天用量':label(monday)+' – '+label(sunday));
      link.href='/internal/usage/ui#weekly?node='+encodeURIComponent(node)+'&scope='+mode+'&week='+monday+(day?'&day='+day:'');
      links.append(link);
      if(day)break;
      date.setUTCDate(date.getUTCDate()+1);
    }
    if(!links.children.length)return null;
    links.prepend(text('span',node+(mode==='mine'?' · 查询我的周报':' · 查询节点周报')));
    return links;
  }
  async function load(day){
    if(isBusy())return false;
    const selected=selection();
    if(!/^\d{4}-\d\d$/.test(selected.month)){clear();message('请选择月份。',true);return false;}
    const operation=++version;lock(true);clear();message('正在读取每日用量…');
    try{
      const query={...selected,month:selected.month+'-01'},result=await(await request('monthly/query',query)).json();
      if(version!==operation)return false;
      if(result.node_id!==query.node_id || result.mode!==query.mode || result.month!==query.month)throw new Error('查询结果与当前选择不同，请重新查询。');
      current=result;input=query;render(result);message('');return true;
    }catch(error){if(version===operation){clear();message(error.message,true,error.monthBlocked?{...selected,day}:null);}return false;}
    finally{if(version===operation)lock(false);}
  }
  for(const [id,format] of [['monthly-csv','csv'],['monthly-report','html']])el(id).addEventListener('click',async()=>{
    if(isBusy() || !current || !input)return;
    const operation=version;lock(true);
    try{
      const response=await request('monthly/'+format,{...input,expected_fingerprint:current.fingerprint});
      const blob=await response.blob();if(version!==operation)return;
      const node=input.node_id.replace(/[^a-zA-Z0-9_-]/g,'_');
      const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;
      link.download=`aris-daily-usage-${input.month.slice(0,7)}-${node}-${input.mode}.${format}`;
      link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message(format==='csv'?'每日用量 CSV 已导出。':'每日用量报告已导出，可用浏览器阅读或打印。');
    }catch(error){if(version===operation)message(error.message,true);}
    finally{if(version===operation){lock(false);exportButtons.forEach(id=>el(id).disabled=!current);}}
  });
  return {load,weekLinks,fromLink,openLinkedDay,hasDay,revealDay,reset(){version++;clear();},setBusy(value){exportButtons.forEach(id=>el(id).disabled=value || !current);for(const button of dayButtons)button.disabled=value;},get hasResult(){return current!==null;},get active(){return active;},set active(value){active=value;}};
};
