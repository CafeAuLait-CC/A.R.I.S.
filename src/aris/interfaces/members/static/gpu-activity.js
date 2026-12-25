"use strict";
window.arisGpuActivity = ({$,el,request}) => {
  const panel=$('gpu-activity'), chart=$('activity-chart'), range=$('activity-range');
  const years=$('activity-years');
  let pending=null, loaded=0, selectedYear=null, recent=null;
  function markYear(){
    for(const button of years.children)button.setAttribute('aria-pressed',String(button.value===String(selectedYear)));
  }
  function yearButtons(options){
    const choices=[null,...options];
    if(years.children.length!==choices.length || choices.some((y,i)=>years.children[i].value!==String(y))){
      years.replaceChildren(...choices.map(y=>{
        const button=el('button',y===null?'最近一年':String(y));
        button.type='button';
        button.value=String(y);
        button.addEventListener('click',()=>show(false,y));
        return button;
      }));
    }
    years.hidden=!options.length;
    markYear();
  }
  const hour=3600000000;
  const amount=n=>n>0 && n<hour/100 ? '不足 0.01' : (n/hour).toLocaleString('zh-CN',{maximumFractionDigits:2});
  function render({days,timezone,node_count}) {
    const last=days.at(-1).day;
    const amounts=days.map(d=>d.recorded_microseconds).filter(n=>n>0).sort((a,b)=>a-b);
    const maximum=amounts.at(-1), active=amounts.length;
    // Use the same rank for equal days. Missing and zero days do not shift the quartiles.
    const levels=new Map();
    amounts.forEach((n,i)=>{
      if(!levels.has(n))levels.set(n,n===maximum?4:1+Math.floor(4*i/active));
    });
    const recorded=days.filter(d=>d.recorded_microseconds!==null).length;
    const period=selectedYear===null?'最近一年':selectedYear+' 年';
    range.textContent=node_count+' 个节点合计 · '+period+(last.endsWith('-12-31') && selectedYear?'':' · 截至 '+last);
    const start=new Date(days[0].day+'T00:00:00Z');
    const slots=selectedYear===null?days.length:(Date.UTC(selectedYear+1,0,1)-start.getTime())/86400000;
    // A leap year starting on Saturday needs an extra column for its last Sunday.
    chart.dataset.weeks=String(Math.ceil((start.getUTCDay()+slots)/7));
    range.title=timezone;
    const frame=el('div',undefined,'activity-frame');
    const grid=el('div',undefined,'activity-grid');
    const labels=el('div',undefined,'activity-week activity-axis');
    labels.setAttribute('aria-hidden','true');
    const names=['周日','周一','周二','周三','周四','周五','周六'];
    for(const label of ['',...names.map((day,i)=>i%2?day:'')])labels.append(el('span',label));
    grid.append(labels);
    const summary=recorded ? active+' 天有用量'+(maximum?' · 单日最高 '+amount(maximum)+' GPU 小时':'') : '暂无每日汇总';
    const detail=el('span',summary,'activity-detail');
    const cells=[];
    let week, latestWeek, selected=days.length-1, lastMonth=-14;
    function showDay(i){
      cells[selected].tabIndex=-1;
      selected=i;
      cells[i].tabIndex=0;
      detail.textContent=cells[i].title;
    }
    for(let i=0;i<slots;i++){
      // These are already report-local calendar dates. Do not shift them to browser time.
      const date=new Date(start.getTime()+i*86400000), weekday=date.getUTCDay();
      if(!i || !weekday){
        week=el('div',undefined,'activity-week');
        const month=el('span','','activity-month');
        if(((!i && date.getUTCDate()<=16) || date.getUTCDate()<=7) && i-lastMonth>=14 && slots-i>=12){
          month.textContent=(date.getUTCMonth()+1)+'月';
          lastMonth=i;
        }
        week.append(month);
        for(let j=0;j<weekday;j++)week.append(el('span'));
        grid.append(week);
      }
      if(i>=days.length){
        week.append(el('span',undefined,'activity-future'));
        continue;
      }
      latestWeek=week;
      const {day,recorded_microseconds:n,partial}=days[i];
      const level=n===null?'missing':n===0?0:levels.get(n);
      const cell=el('button',undefined,'activity-tile');
      cell.type='button';
      cell.dataset.level=String(level);
      cell.tabIndex=i===selected?0:-1;
      const value=n===null?'暂无完整数据':amount(n)+' GPU 小时'+(partial?'（已记录部分）':'');
      cell.title=day+' '+names[weekday]+' · '+value;
      cell.setAttribute('aria-label',cell.title);
      cell.addEventListener('mouseenter',()=>{detail.textContent=cell.title;});
      cell.addEventListener('focus',()=>showDay(i));
      cell.addEventListener('click',()=>showDay(i));
      cell.addEventListener('keydown',event=>{
        const jump={ArrowUp:i-1,ArrowDown:i+1,ArrowLeft:i-7,ArrowRight:i+7,Home:0,End:days.length-1}[event.key];
        if(typeof jump!=='number')return;
        event.preventDefault();
        cells[Math.max(0,Math.min(days.length-1,jump))].focus();
      });
      cells.push(cell);
      week.append(cell);
    }
    grid.addEventListener('mouseleave',()=>{detail.textContent=summary;});
    grid.addEventListener('focusout',event=>{if(!grid.contains(event.relatedTarget))detail.textContent=summary;});
    frame.append(grid);
    const foot=el('div',undefined,'activity-foot muted small');
    const legend=el('div',undefined,'activity-legend');
    const swatch=level=>{
      const tile=el('span',undefined,'activity-tile');
      tile.dataset.level=String(level);
      tile.setAttribute('aria-hidden','true');
      return tile;
    };
    legend.append(swatch('missing'),el('span','无数据'),el('span','0 小时'),...[0,1,2,3,4].map(swatch),el('span','多'));
    foot.append(detail,legend);
    chart.replaceChildren(frame,foot);
    frame.scrollLeft=latestWeek.offsetLeft+latestWeek.offsetWidth+6-frame.clientWidth;
  }
  async function show(force=false,year=selectedYear){
    const changed=year!==selectedYear;
    if(!changed && (pending || (!force && loaded && Date.now()-loaded<300000)))return;
    pending?.abort();
    pending=null;
    selectedYear=year;
    panel.hidden=false;
    if(changed)markYear();
    // The rolling response already contains every closed day of the current year.
    if(!force && recent && Date.now()-loaded<300000){
      const days=year===null?recent.days:recent.days.filter(d=>d.day.startsWith(year+'-'));
      if(year===null || (days[0]?.day===year+'-01-01' && days.at(-1)===recent.days.at(-1))){
        render({...recent,days});
        chart.setAttribute('aria-busy','false');
        return;
      }
    }
    const controller=new AbortController();
    pending=controller;
    chart.setAttribute('aria-busy','true');
    if(!loaded || changed){
      range.textContent='';
      chart.replaceChildren(el('p','正在读取每日用量…','muted small'));
    }
    try {
      const body=year===null?{}:{year};
      const result=await request('/internal/members/general',body,'POST',null,'application/vnd.aris.gpu-activity+json',controller);
      if(pending!==controller)return;
      recent=year===null?result:null;
      yearButtons(result.years);
      render(result);
      loaded=Date.now();
    }catch(error){
      if(pending!==controller)return;
      recent=null;
      loaded=0;
      range.textContent='';
      chart.replaceChildren();
      if([403,404].includes(error.status)){clear();return;}
      if(error.status===422 && year!==null)return show(true,null);
      const retry=el('button','重试','quiet');
      retry.type='button';
      retry.addEventListener('click',()=>show(true));
      chart.append(el('span','每日用量暂时无法读取。','muted small'),retry);
    }finally{
      if(pending===controller){
        pending=null;
        chart.setAttribute('aria-busy','false');
      }
    }
  }
  function clear(){
    pending?.abort();
    pending=null; loaded=0; selectedYear=null; recent=null;
    years.replaceChildren();years.hidden=true;
    chart.setAttribute('aria-busy','false');
    panel.hidden=true;
    range.textContent='';
    chart.replaceChildren();
  }
  return {show,clear};
};
