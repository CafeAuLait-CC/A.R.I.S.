"use strict";
window.ARISReminderRuleText=repeat=>{
  const rule=repeat?.rule || repeat;if(!rule)return '';
  return ({daily:'每天',weekdays:'每周一至周五',weekly:'每周'}[rule.frequency] || '重复提醒')+' · '+rule.timezone+(rule.until?' · 至 '+rule.until+'（含当天）':' · 持续至停止');
};
window.ARISPersonalReminders=({$,request,begin,session,held,localDateInput})=>{
  const dialog=$('reminders-dialog');let version=0,busy=false,cursor=null,next=null,back=[],buttons=[];
  const node=(tag,value,css)=>{const e=document.createElement(tag);if(value!==undefined)e.textContent=value;if(css)e.className=css;return e;};
  const stamp=(value,zone)=>new Date(value).toLocaleString('zh-CN',zone?{timeZone:zone}:undefined);
  function message(value,error=false){$('reminder-status').textContent=value;$('reminder-status').classList.toggle('error',error);}
  function repeatFields(){$('reminder-until-label').hidden=!$('reminder-repeat').value;$('reminder-until').min=$('reminder-due').value.slice(0,10);}
  function controls(){for(const id of ['reminder-due','reminder-repeat','reminder-until','reminder-text','save-reminder','reminder-filter','refresh-reminders'])$(id).disabled=busy || held();$('previous-reminders').disabled=busy || held() || !back.length;$('next-reminders').disabled=busy || held() || !next;for(const b of buttons)b.disabled=busy || held();}
  function clear(){version++;busy=false;cursor=next=null;back=[];buttons=[];$('open-reminders').hidden=true;dialog.close();$('reminder-form').reset();repeatFields();$('reminder-list').replaceChildren();$('reminder-list').setAttribute('aria-busy','false');message('');}
  function configure(available){clear();$('open-reminders').hidden=!available;}
  function state(row){if(row.state==='cancelled')return '已取消';if(row.state==='expired')return '已过期，未发送';if(row.state==='scheduled')return new Date(row.due_at).getTime()<Date.now()?'尚未发送':'待提醒';return {queued:'等待投递',running:'正在发送',delivered:'已发送',failed:'发送失败',uncertain:'投递结果待确认，不会自动重复'}[row.delivery] || '投递状态暂不可用';}
  function review(command,parameters,lines){const repeated=Boolean(parameters.repeat || parameters.expected_series_version);begin(command,parameters,[],null,{title:command==='reminder.create_own'?(repeated?'确认创建重复提醒':'确认创建提醒'):(repeated?'确认停止重复提醒':'确认取消提醒'),lines,scope:{type:'global',id:'*'},onSaved:async()=>{if(command==='reminder.create_own'){$('reminder-form').reset();repeatFields();}cursor=next=null;back=[];await load(true);}});}
  async function load(force=false){
    if((held() && !force) || !dialog.open || !session().session?.reminders_available)return;
    const token=++version,epoch=session().epoch,current=()=>token===version && epoch===session().epoch && dialog.open;
    busy=true;controls();$('reminder-list').setAttribute('aria-busy','true');message('正在读取提醒…');
    try{
      const data=await request('/internal/members/general',{state:$('reminder-filter').value,after:cursor,limit:20},'POST',null,'application/vnd.aris.reminders+json');
      if(!current())return;next=data.page.next_cursor;
      buttons=[];const cards=data.page.reminders.map(row=>{
        const zone=row.repeat?.rule.timezone,card=node('article',undefined,'reminder-record');card.append(node('p',row.text,'reminder-body'),node('p',stamp(row.due_at,zone)+' · '+state(row),'muted small'));
        if(row.repeat){card.append(node('p',window.ARISReminderRuleText(row.repeat),'muted small'));if(row.repeat.skipped)card.append(node('p','已跳过 '+row.repeat.skipped+' 次提醒。','muted small'));}
        if(row.state==='scheduled'){const cancel=node('button',row.repeat?'停止重复':'取消提醒','quiet');cancel.type='button';cancel.addEventListener('click',()=>{if(!held() && !busy){const parameters={id:row.id,expected_version:row.version},lines=[row.text,stamp(row.due_at,zone)+' · '+(zone || Intl.DateTimeFormat().resolvedOptions().timeZone)];if(row.repeat){parameters.expected_series_version=row.repeat.series_version;lines.push(window.ARISReminderRuleText(row.repeat),'停止本组之后的重复提醒。');}else lines.push('取消后不会发送这条提醒。');review('reminder.cancel_own',parameters,lines);}});buttons.push(cancel);card.append(cancel);}return card;
      });
      $('reminder-list').replaceChildren(...(cards.length?cards:[node('p','当前列表没有提醒。','muted')]));
      const status=data.delivery_state==='running'?'':data.delivery_state==='starting' || data.delivery_state==='reconnecting'?' · 投递服务正在连接':' · 投递服务暂不可用';
      message('更新于 '+stamp(data.page.read_at)+status);
    }catch(error){if(current()){$('reminder-list').replaceChildren();message(error.status===401?'请重新登录。':error.status===403?'当前账号暂不能使用个人提醒。':'暂时无法读取提醒，请重试。',true);}}
    finally{if(current()){busy=false;$('reminder-list').setAttribute('aria-busy','false');controls();}}
  }
  function open(){if(held() || !session().session?.reminders_available)return;cursor=next=null;back=[];$('reminder-filter').value='upcoming';$('reminder-due').value=localDateInput(new Date(Date.now()+10*60000));repeatFields();$('reminder-timezone').textContent='时间采用浏览器时区 '+Intl.DateTimeFormat().resolvedOptions().timeZone+'。';dialog.showModal();load();}
  $('reminder-form').addEventListener('submit',event=>{
    event.preventDefault();if(held() || busy)return;
    try{const entered=$('reminder-due').value,text=$('reminder-text').value.trim(),value=entered.length===16?entered+':00':entered,date=new Date(value);if(!value || !Number.isFinite(date.getTime()) || localDateInput(date)!==value)throw Error('请选择有效的本地日期和时间。');if(date.getTime()<Date.now()+60000 || date.getTime()>Date.now()+30*86400000)throw Error('请选择至少一分钟后、三十天以内的时间。');if(!text || Array.from(text).length>1000)throw Error('请输入 1–1000 字的提醒内容。');const zone=Intl.DateTimeFormat().resolvedOptions().timeZone,frequency=$('reminder-repeat').value,parameters={id:crypto.randomUUID(),due_at:date.toISOString().replace('.000Z','Z'),text},lines=[text,stamp(date)+' · '+zone];if(frequency){if(frequency==='weekdays' && [0,6].includes(date.getDay()))throw Error('工作日提醒的首次时间请选择周一至周五。');const until=$('reminder-until').value;if(until && until<value.slice(0,10))throw Error('结束日期不能早于首次提醒日期。');parameters.repeat={frequency,timezone:zone,until:until || null};lines.push(window.ARISReminderRuleText(parameters.repeat));}lines.push('到期后由 Slack bot 私信本人。');review('reminder.create_own',parameters,lines);}catch(error){message(error.message,true);}
  });
  $('open-reminders').addEventListener('click',open);$('close-reminders').addEventListener('click',()=>dialog.close());
  $('reminder-repeat').addEventListener('change',repeatFields);$('reminder-due').addEventListener('change',repeatFields);
  dialog.addEventListener('close',()=>{version++;busy=false;controls();});
  $('refresh-reminders').addEventListener('click',()=>load());$('reminder-filter').addEventListener('change',()=>{cursor=next=null;back=[];load();});
  $('next-reminders').addEventListener('click',()=>{if(!busy && !held() && next){back.push(cursor);cursor=next;load();}});$('previous-reminders').addEventListener('click',()=>{if(!busy && !held() && back.length){cursor=back.pop();load();}});
  return {clear,configure,controls,refresh:()=>load(true)};
};
