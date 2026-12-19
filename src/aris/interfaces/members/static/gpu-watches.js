"use strict";
window.ARISPersonalGpuWatches=({$,request,begin,session,held})=>{
  const dialog=$('gpu-watches-dialog'),media='application/vnd.aris.gpu-watches+json';
  let version=0,busy=false,cursor=null,next=null,back=[],buttons=[];
  const until=$('gpu-watch-until'),hours=$('gpu-watch-hours'),selected=$('gpu-watch-node');
  const waiting=new Map();
  const localMinute=ms=>new Date(ms-new Date(ms).getTimezoneOffset()*60000).toISOString().slice(0,16);
  const localZone=Intl.DateTimeFormat().resolvedOptions().timeZone;
  function deadline(){
    const now=Date.now();
    if(hours.value!=='until'){
      if(![1,4,12,24].includes(Number(hours.value)))return null;
      return now+Number(hours.value)*3600000;
    }
    const ms=Date.parse(until.value);
    if(!Number.isFinite(ms) || localMinute(ms)!==until.value || ms<now+60000 || ms>now+86400000)return null;
    // datetime-local has no UTC offset. Do not silently choose one occurrence.
    if([30,60,120].some(n=>localMinute(ms+n*60000)===until.value))return null;
    return ms;
  }
  function timeFields(){
    const custom=hours.value==='until';
    $('gpu-watch-until-field').hidden=!custom;
    until.required=custom;
    if(custom && !until.value)until.value=localMinute(Date.now()+4*3600000);
    $('gpu-watch-time').textContent=custom?'按浏览器时区 '+localZone+'，请选择 1 分钟后至 24 小时内的时间。':'';
    $('gpu-watch-time').hidden=!custom;
    controls();
  }
  const node=(tag,text,css)=>{const item=document.createElement(tag);if(text!==undefined)item.textContent=text;if(css)item.className=css;return item;};
  const allowed=()=>session().session?.gpu_watch_nodes || [];
  const stamp=value=>new Date(value).toLocaleString('zh-CN',{timeZone:session().session?.actor.timezone || 'UTC'});
  const message=(value,error=false)=>{$('gpu-watch-status').textContent=value;$('gpu-watch-status').classList.toggle('error',error);};
  function controls(){
    const locked=held() || !allowed().length;
    selected.disabled=locked;
    for(const id of ['gpu-watch-filter','refresh-gpu-watches'])$(id).disabled=busy || locked;
    const existing=waiting.get(selected.value);
    const duplicate=$('gpu-watch-duplicate');
    duplicate.hidden=!existing;
    duplicate.textContent=existing?selected.value+' 已在等待，截止 '+stamp(existing.expires_at)+'。如需更改，请先取消原提醒。':'';
    $('save-gpu-watch').disabled=busy || locked || Boolean(existing);
    hours.disabled=locked || Boolean(existing);
    until.disabled=hours.disabled || hours.value!=='until';
    $('previous-gpu-watches').disabled=busy || held() || !back.length;$('next-gpu-watches').disabled=busy || held() || !next;
    $('watch-paging').hidden=!back.length && !next;
    for(const button of buttons)button.disabled=busy || held();
  }
  hours.addEventListener('change',timeFields);
  selected.addEventListener('change',controls);
  function clear(){waiting.clear();hours.value='4';until.value='';$('gpu-watch-duplicate').textContent='';version++;busy=false;cursor=next=null;back=[];buttons=[];dialog.close();$('open-gpu-watches').hidden=true;$('gpu-watch-node').replaceChildren();$('gpu-watch-list').replaceChildren();$('gpu-watch-list').setAttribute('aria-busy','false');message('');}
  function configure(nodes){clear();$('open-gpu-watches').hidden=!nodes?.length;for(const value of nodes || []){const option=node('option',value);option.value=value;$('gpu-watch-node').append(option);}controls();}
  function state(row){
    if(row.state==='waiting')return '等待 GPU 空闲';
    if(row.state==='cancelled')return '已取消';
    if(row.state==='expired')return '等待已到期';
    if(row.state==='stopped')return '访问权限已变化，已停止等待';
    return {queued:'已发现空闲，正在发送提醒',running:'已发现空闲，正在发送提醒',delivered:'已发现空闲，提醒已发送',failed:'已发现空闲，提醒未能送达',uncertain:'已发现空闲，发送结果待核实'}[row.delivery_state] || '已发现空闲，投递状态暂不可用';
  }
  function review(command,parameters,lines){
    begin(command,parameters,[],null,{title:command==='gpu_watch.create_own'?'确认开启 GPU 空闲提醒':'确认取消 GPU 空闲提醒',scope:{type:'global',id:'*'},lines,onSaved:async()=>{cursor=next=null;back=[];$('gpu-watch-filter').value='waiting';await load(true);}});
  }
  async function load(force=false){
    if(!dialog.open || !allowed().length || busy || (held() && !force))return;
    const token=++version,epoch=session().epoch,current=()=>token===version && epoch===session().epoch && dialog.open;
    busy=true;controls();$('gpu-watch-list').setAttribute('aria-busy','true');message('正在读取空闲提醒…');
    try{
      const data=await request('/internal/members/general',{state:$('gpu-watch-filter').value || 'all',limit:20,...(cursor?{before_id:cursor}:{})},'POST',null,media);
      if(!current())return;
      if(!Array.isArray(data.page?.items) || data.page.items.length>20)throw Error('空闲提醒列表暂不可用。');
      next=data.page.next_before_id;buttons=[];
      if(!cursor && !next && $('gpu-watch-filter').value!=='history')waiting.clear();
      for(const row of data.page.items){
        if(row.state==='waiting')waiting.set(row.node_id,row);
        else if(waiting.get(row.node_id)?.id===row.id)waiting.delete(row.node_id);
      }
      const cards=data.page.items.map(row=>{
        const card=node('article',undefined,'reminder-card');card.append(node('h3',row.node_id),node('p',state(row)),node('p','等待至 '+stamp(row.expires_at),'muted small'));
        if(row.fired_gpu)card.append(node('p','GPU '+row.fired_gpu.index+' · '+row.fired_gpu.model+' · 采样于 '+stamp(row.fired_gpu.observed_at),'muted small'));
        if(row.state==='waiting'){
          const cancel=node('button','取消提醒','quiet');cancel.type='button';cancel.addEventListener('click',()=>{if(!busy && !held() && current())review('gpu_watch.cancel_own',{id:row.id,expected_version:row.version},[row.node_id,'等待至 '+stamp(row.expires_at),'停止这次等待，不会影响 GPU 上的程序。']);});buttons.push(cancel);card.append(cancel);
        }
        return card;
      });
      $('gpu-watch-list').replaceChildren(...(cards.length?cards:[node('p','当前列表没有空闲提醒。','muted')]));
      message(['running','manual'].includes(data.delivery_state)?'':['starting','reconnecting','retrying'].includes(data.delivery_state)?'提醒服务正在恢复连接。':'提醒服务暂不可用，请稍后重试。');
    }catch(error){if(current()){$('gpu-watch-list').replaceChildren();message(error.status===401?'请重新登录。':error.status===403?'当前账号暂不能使用空闲提醒。':'暂时无法读取空闲提醒，请重试。',true);}}
    finally{if(current()){busy=false;$('gpu-watch-list').setAttribute('aria-busy','false');controls();}}
  }
  function open(preferred){
    if(held() || !allowed().length || (preferred && !allowed().includes(preferred)))return;
    cursor=next=null;back=[];buttons=[];
    $('gpu-watch-list').replaceChildren();
    waiting.clear();$('gpu-watch-filter').value='waiting';
    $('gpu-watch-node').value=preferred || allowed()[0];
    until.value='';hours.value='4';
    timeFields();dialog.showModal();void load();
  }
  $('open-gpu-watches').addEventListener('click',()=>{
    const selected=$('general-node').value;
    open(allowed().includes(selected)?selected:null);
  });
  $('close-gpu-watches').addEventListener('click',()=>dialog.close());dialog.addEventListener('close',()=>{version++;busy=false;controls();});
  $('gpu-watch-form').addEventListener('submit',event=>{
    event.preventDefault();if(busy || held())return;
    const nodeId=selected.value,expires=deadline();
    if(!allowed().includes(nodeId) || waiting.has(nodeId))return;
    if(!expires){message('请选择 1 分钟后至 24 小时内的有效时间，避开夏令时重复时刻。',true);return;}
    const parameters={id:crypto.randomUUID(),node_id:nodeId,expires_at:new Date(expires).toISOString().replace(/\.\d{3}Z$/,'Z')};
    review('gpu_watch.create_own',parameters,[nodeId,'等待至 '+stamp(parameters.expires_at)+' · '+(session().session.actor.timezone || 'UTC'),'节点内任意一张 GPU 持续空闲至少 30 秒后，Slack 会私信本人一次。','不会自动预约或停止 GPU 上的程序。']);
  });
  $('refresh-gpu-watches').addEventListener('click',()=>load());$('gpu-watch-filter').addEventListener('change',()=>{cursor=next=null;back=[];load();});
  $('next-gpu-watches').addEventListener('click',()=>{if(!busy && !held() && next){back.push(cursor);cursor=next;load();}});
  $('previous-gpu-watches').addEventListener('click',()=>{if(!busy && !held() && back.length){cursor=back.pop();load();}});
  return {clear,configure,controls,open,refresh:()=>load(true)};
};
