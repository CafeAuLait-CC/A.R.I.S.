"use strict";
window.ARISReminderRuleText=repeat=>{
  const rule=repeat?.rule || repeat;if(!rule)return '';
  return ({daily:'每天',weekdays:'每周一至周五',weekly:'每周'}[rule.frequency] || '重复提醒')+' · '+rule.timezone+(rule.until?' · 至 '+rule.until+'（含当天）':' · 持续至停止');
};
window.ARISPersonalReminders=({$,request,begin,session,held,localDateInput})=>{
  const dialog=$('reminders-dialog');let version=0,busy=false,cursor=null,next=null,back=[],buttons=[],editing=null;
  const node=(tag,value,css)=>{const e=document.createElement(tag);if(value!==undefined)e.textContent=value;if(css)e.className=css;return e;};
  const stamp=(value,zone)=>new Date(value).toLocaleString('zh-CN',zone?{timeZone:zone}:undefined);
  function message(value,error=false){$('reminder-status').textContent=value;$('reminder-status').classList.toggle('error',error);}
  const browserZone=()=>Intl.DateTimeFormat().resolvedOptions().timeZone;
  const repeatZone=()=>editing?.repeat?.rule.timezone || browserZone();
  function calendarDate(date,zone){const parts=Object.fromEntries(new Intl.DateTimeFormat('en-CA',{timeZone:zone,year:'numeric',month:'2-digit',day:'2-digit'}).formatToParts(date).map(p=>[p.type,p.value]));return parts.year+'-'+parts.month+'-'+parts.day;}
  function repeatFields(){const repeated=Boolean($('reminder-repeat').value),date=new Date($('reminder-due').value);$('reminder-until-label').hidden=!repeated;$('reminder-until').min=Number.isFinite(date.getTime())?calendarDate(date,repeatZone()):'';$('reminder-timezone').textContent='时间采用浏览器时区 '+browserZone()+'。'+(repeated?'重复安排和结束日期采用 '+repeatZone()+'。':'');}
  let bookingTime=null;
  function resetEditor(){bookingTime=null;$('reminder-booking-note').hidden=true;editing=null;$('reminder-form').reset();$('reminder-editor-title').textContent='新建提醒';$('save-reminder').textContent='创建提醒';$('cancel-reminder-edit').hidden=true;repeatFields();}
  const shortcuts=['reminder-in-10','reminder-in-60','reminder-tomorrow'];
  function controls(){
    const locked=held();
    for(const id of ['reminder-due','reminder-repeat','reminder-until','reminder-text',...shortcuts])$(id).disabled=locked;
    for(const id of ['save-reminder','cancel-reminder-edit','reminder-filter','refresh-reminders'])$(id).disabled=busy || locked;
    $('reminder-pages').hidden=!back.length && !next;
    $('previous-reminders').disabled=busy || locked || !back.length;
    $('next-reminders').disabled=busy || locked || !next;
    for(const b of buttons)b.disabled=busy || locked;
  }
  function setDue(minutes){
    bookingTime=null;
    const time=new Date();
    if(minutes===null){time.setDate(time.getDate()+1);time.setHours(9,0,0,0);}
    else time.setTime(Math.ceil(time.getTime()/60000)*60000+minutes*60000);
    $('reminder-due').value=localDateInput(time);
    repeatFields();
  }
  shortcuts.forEach((id,i)=>$(id).addEventListener('click',()=>{if(dialog.open && !held())setDue([10,60,null][i]);}));
  function clear(){version++;busy=false;cursor=next=null;back=[];buttons=[];$('shortcuts-reminders').hidden=$('open-reminders').hidden=true;dialog.close();resetEditor();$('reminder-list').replaceChildren();$('reminder-list').setAttribute('aria-busy','false');message('');}
  function configure(available){clear();$('shortcuts-reminders').hidden=$('open-reminders').hidden=!available;}
  function state(row){if(row.state==='cancelled')return '已取消';if(row.state==='expired')return '已过期，未发送';if(row.state==='scheduled')return new Date(row.due_at).getTime()<Date.now()?'尚未发送':'待提醒';return {queued:'等待投递',running:'正在发送',delivered:'已发送',failed:'发送失败',uncertain:'投递结果待确认，不会自动重复'}[row.delivery] || '投递状态暂不可用';}
  function review(command,parameters,lines){const repeated=Boolean(parameters.repeat || parameters.expected_series_version);begin(command,parameters,[],null,{title:command==='reminder.replace_own'?'确认修改提醒':command==='reminder.create_own'?(repeated?'确认创建重复提醒':'确认创建提醒'):(repeated?'确认停止重复提醒':'确认取消提醒'),lines,scope:{type:'global',id:'*'},onSaved:async()=>{if(command==='reminder.create_own' || command==='reminder.replace_own' || editing?.id===parameters.id)resetEditor();cursor=next=null;back=[];await load(true);}});}
  function edit(row){
    if(held() || busy)return;
    if(!editing && $('reminder-text').value.trim()){message('请先完成或清空新提醒草稿，再修改已有提醒。',true);return;}
    bookingTime=null;$('reminder-booking-note').hidden=true;editing=structuredClone(row);$('reminder-editor-title').textContent=row.repeat?'修改本组后续提醒':'修改提醒';$('save-reminder').textContent='保存修改';$('cancel-reminder-edit').hidden=false;$('reminder-due').value=localDateInput(row.due_at);$('reminder-text').value=row.text;$('reminder-repeat').value=row.repeat?.rule.frequency || '';$('reminder-until').value=row.repeat?.rule.until || '';repeatFields();message(row.repeat?'保存后将替换本组之后的重复提醒，已发送记录保留。':'保存后将替换这条待发提醒，旧记录保留。');$('reminder-text').focus();}
  async function load(force=false){
    if((held() && !force) || !dialog.open || !session().session?.reminders_available)return;
    const token=++version,epoch=session().epoch,current=()=>token===version && epoch===session().epoch && dialog.open;
    next=null;buttons=[];$('reminder-list').replaceChildren();
    busy=true;controls();$('reminder-list').setAttribute('aria-busy','true');message('正在读取提醒…');
    try{
      const data=await request('/internal/members/general',{state:$('reminder-filter').value,after:cursor,limit:20},'POST',null,'application/vnd.aris.reminders+json');
      if(!current())return;next=data.page.next_cursor;
      buttons=[];const cards=data.page.reminders.map(row=>{
        const zone=row.repeat?.rule.timezone,card=node('article',undefined,'reminder-record');card.append(node('p',row.text,'reminder-body'),node('p',stamp(row.due_at,zone)+' · '+state(row),'muted small'));
        if(row.repeat){card.append(node('p',window.ARISReminderRuleText(row.repeat),'muted small'));if(row.repeat.skipped)card.append(node('p','已跳过 '+row.repeat.skipped+' 次提醒。','muted small'));}
        if(row.state==='scheduled'){const actions=node('div',undefined,'dialog-actions'),change=node('button','修改','quiet'),cancel=node('button',row.repeat?'停止重复':'取消提醒','quiet');change.type=cancel.type='button';change.addEventListener('click',()=>{if(current())edit(row);});cancel.addEventListener('click',()=>{if(current() && !held() && !busy){const parameters={id:row.id,expected_version:row.version},lines=[row.text,stamp(row.due_at,zone)+' · '+(zone || browserZone())];if(row.repeat){parameters.expected_series_version=row.repeat.series_version;lines.push(window.ARISReminderRuleText(row.repeat),'停止本组之后的重复提醒。');}else lines.push('取消后不会发送这条提醒。');review('reminder.cancel_own',parameters,lines);}});buttons.push(change,cancel);actions.append(change,cancel);card.append(actions);}
        else if(['cancelled','expired'].includes(row.state) || ['failed','delivered'].includes(row.delivery)){
          const copy=node('button','用相同内容新建','quiet');copy.type='button';
          copy.addEventListener('click',()=>{
            if(!current() || busy || held())return;
            if(editing || $('reminder-text').value.trim()){message('输入框已有内容，请先完成或清空草稿。',true);return;}
            resetEditor();setDue(10);$('reminder-text').value=row.text;
            $('reminder-due').focus();message('只复制了文字，请核对新时间。默认只提醒一次。');
          });
          buttons.push(copy);card.append(copy);
        }
        return card;
      });
      $('reminder-list').replaceChildren(...(cards.length?cards:[node('p','当前列表没有提醒。','muted')]));
      const status=data.delivery_state==='running'?'':data.delivery_state==='starting' || data.delivery_state==='reconnecting'?' · 投递服务正在连接':' · 投递服务暂不可用';
      message('更新于 '+stamp(data.page.read_at)+status);
    }catch(error){if(current()){$('reminder-list').replaceChildren();message(error.status===401?'请重新登录。':error.status===403?'当前账号暂不能使用个人提醒。':'暂时无法读取提醒，请重试。',true);}}
    finally{if(current()){busy=false;$('reminder-list').setAttribute('aria-busy','false');controls();}}
  }
  function open(){if(held() || !session().session?.reminders_available)return;resetEditor();cursor=next=null;back=[];$('reminder-filter').value='upcoming';setDue(10);dialog.showModal();load();}
  function fromReservation(label,instant,kind){
    if(dialog.open || held() || !session().session?.reminders_available || !Number.isFinite(instant) ||
        !label?.node_id || !Number.isInteger(label.index))return;
    const now=Date.now();
    if(instant<now+120000){
      open();message('距预约时间不足两分钟，请重新选择提醒时间。',true);return;
    }
    const lead=[10,5,1,0].find(minutes=>instant-now>=(minutes+2)*60000);
    const due=Math.floor((instant-lead*60000)/1000)*1000;
    open();
    bookingTime={value:localDateInput(due),instant:due};
    $('reminder-due').value=bookingTime.value;
    const zone=session().session.actor?.timezone || browserZone();
    const when=new Date(instant).toLocaleString('zh-CN',{timeZone:zone,timeZoneName:'shortOffset'});
    $('reminder-text').value=label.node_id+' · GPU '+label.index+' 的预约'+kind+'时间为 '+when+'。';
    $('reminder-booking-note').hidden=false;
    $('reminder-editor-title').textContent='预约'+kind+'提醒';
    repeatFields();
  }
  $('reminder-due').addEventListener('input',()=>{bookingTime=null;});
  $('reminder-form').addEventListener('submit',event=>{
    event.preventDefault();if(held() || busy)return;
    try{const entered=$('reminder-due').value,text=$('reminder-text').value.trim(),value=entered.length===16?entered+':00':entered,date=new Date(bookingTime?.value===value?bookingTime.instant:value);if(!value || !Number.isFinite(date.getTime()) || localDateInput(date)!==value)throw Error('请选择有效的本地日期和时间。');if(date.getTime()<Date.now()+60000 || date.getTime()>Date.now()+366*86400000)throw Error('请选择至少一分钟后、366 天以内的时间。');if(!text || Array.from(text).length>1000)throw Error('请输入 1–1000 字的提醒内容。');const zone=repeatZone(),frequency=$('reminder-repeat').value,parameters={id:crypto.randomUUID(),due_at:date.toISOString().replace('.000Z','Z'),text},lines=[text,stamp(date)+' · '+browserZone()];if(frequency){if(frequency==='weekdays' && ['Sat','Sun'].includes(new Intl.DateTimeFormat('en-US',{timeZone:zone,weekday:'short'}).format(date)))throw Error('工作日提醒的首次时间请选择周一至周五。');const until=$('reminder-until').value;if(until && until<calendarDate(date,zone))throw Error('结束日期不能早于首次提醒日期。');parameters.repeat={frequency,timezone:zone,until:until || null};lines.push(window.ARISReminderRuleText(parameters.repeat));}else lines.push('仅此一次，不重复。');if(!$('reminder-booking-note').hidden)lines.push('独立提醒，不会随预约变更或取消。');lines.push('到期后由 Slack bot 私信本人。');if(editing){const previous={id:editing.id,expected_version:editing.version};if(editing.repeat)previous.expected_series_version=editing.repeat.series_version;const before=[editing.text,stamp(editing.due_at,editing.repeat?.rule.timezone)+' · '+(editing.repeat?.rule.timezone || browserZone())];if(editing.repeat)before.push(window.ARISReminderRuleText(editing.repeat));review('reminder.replace_own',{previous,replacement:parameters},['原提醒：',...before,'更新为：',...lines,editing.repeat?'本组之后的重复提醒将被以上安排替代，已发送记录保留。':'原待发提醒将被以上安排替代，旧记录保留。']);}else review('reminder.create_own',parameters,lines);}catch(error){message(error.message,true);}
  });
  $('shortcuts-reminders').addEventListener('click',open);
  $('open-reminders').addEventListener('click',open);$('close-reminders').addEventListener('click',()=>dialog.close());
  $('reminder-repeat').addEventListener('change',repeatFields);$('reminder-due').addEventListener('change',repeatFields);
  $('cancel-reminder-edit').addEventListener('click',()=>{if(!held() && !busy){resetEditor();message('已取消修改，原提醒保持。');}});
  dialog.addEventListener('close',()=>{version++;busy=false;resetEditor();controls();});
  $('refresh-reminders').addEventListener('click',()=>load());$('reminder-filter').addEventListener('change',()=>{cursor=next=null;back=[];load();});
  $('next-reminders').addEventListener('click',()=>{if(!busy && !held() && next){back.push(cursor);cursor=next;load();}});$('previous-reminders').addEventListener('click',()=>{if(!busy && !held() && back.length){cursor=back.pop();load();}});
  return {clear,configure,controls,fromReservation,refresh:()=>load(true)};
};
