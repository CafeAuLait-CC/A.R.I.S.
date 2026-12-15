"use strict";
window.createMonthlyUsage = function ({el,request,lock,message,isBusy,selection}) {
  let active=false, version=0, current=null, input=null;
  const text=(tag,value,style)=>{const item=document.createElement(tag);item.textContent=value;if(style)item.className=style;return item;};
  const hours=value=>value===null?'—':(value/3600000000).toLocaleString('zh-CN',{maximumFractionDigits:3});
  function fromLink(params,nodes){
    if(!params.has('node') && !params.has('month'))return null;
    const node=params.get('node'),month=params.get('month');
    if(params.getAll('node').length!==1 || params.getAll('month').length!==1
      || !/^\d{4}-(?:0[1-9]|1[0-2])$/.test(month || '')
      || Number(month.slice(0,4))<1970 || Number(month.slice(0,4))>9998
      || !nodes.some(item=>item.node_id===node && item.mine))
      return {error:'这份本人月度用量链接不可用，请重新选择有权限的节点和月份。'};
    return {node,month};
  }
  const exportButtons=['monthly-csv','monthly-report'];
  function clear(){current=input=null;el('monthly-days').replaceChildren();for(const id of ['monthly-period','monthly-total','monthly-note','monthly-read-at'])el(id).textContent='';exportButtons.forEach(id=>el(id).disabled=true);}
  function render(result){
    el('monthly-period').textContent=`${result.node_id} · ${result.mode==='mine'?'我的用量':'节点用量'} · ${result.month.slice(0,7)} · ${result.timezone}`;
    el('monthly-total').textContent=result.recorded_microseconds===null?'暂无已保存用量':`已保存用量 ${hours(result.recorded_microseconds)} GPU 小时${result.session_microseconds!==null?` · 会话占用 ${hours(result.session_microseconds)} GPU 小时`:''}`;
    const pending=result.days.filter(day=>day.state==='not_saved').length,notClosed=result.days.filter(day=>day.state==='not_closed').length,partial=result.days.filter(day=>day.state==='saved' && day.coverage!=='complete').length;
    el('monthly-note').textContent=`已保存 ${result.saved_days} / ${result.days.length} 天${pending?` · ${pending} 天尚无汇总`:''}${notClosed?` · ${notClosed} 天尚未结束`:''}${partial?` · ${partial} 天覆盖不完整`:''}。只合计已保存的用量；没有保存结果的日期不计为零。`;
    const max=Math.max(1,...result.days.map(day=>day.recorded_microseconds || 0));
    el('monthly-days').replaceChildren(...result.days.map(day=>{
      const row=text('div','','usage-month-day'),date=text('span',day.day.slice(5),'usage-month-date');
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
  async function load(){
    if(isBusy())return false;
    const selected=selection();
    if(!/^\d{4}-\d\d$/.test(selected.month)){clear();message('请选择月份。',true);return false;}
    const operation=++version;lock(true);clear();message('正在读取每日用量…');
    try{
      const query={...selected,month:selected.month+'-01'},result=await(await request('monthly/query',query)).json();
      if(version!==operation)return false;
      if(result.node_id!==query.node_id || result.mode!==query.mode || result.month!==query.month)throw new Error('查询结果与当前选择不同，请重新查询。');
      current=result;input=query;render(result);message('');return true;
    }catch(error){if(version===operation){clear();message(error.message,true);}return false;}
    finally{if(version===operation)lock(false);}
  }
  for(const [id,format] of [['monthly-csv','csv'],['monthly-report','html']])el(id).addEventListener('click',async()=>{
    if(isBusy() || !current || !input)return;
    const operation=version;lock(true);
    try{
      const response=await request('monthly/'+format,{...input,expected_fingerprint:current.fingerprint});
      const blob=await response.blob();if(version!==operation)return;
      const url=URL.createObjectURL(blob),link=document.createElement('a');link.href=url;link.download=`aris-daily-usage-${input.month.slice(0,7)}.${format}`;link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);message(format==='csv'?'每日用量 CSV 已导出。':'每日用量报告已导出，可用浏览器阅读或打印。');
    }catch(error){if(version===operation)message(error.message,true);}
    finally{if(version===operation){lock(false);exportButtons.forEach(id=>el(id).disabled=!current);}}
  });
  return {load,fromLink,reset(){version++;clear();},setBusy(value){exportButtons.forEach(id=>el(id).disabled=value || !current);},get hasResult(){return current!==null;},get active(){return active;},set active(value){active=value;}};
};
