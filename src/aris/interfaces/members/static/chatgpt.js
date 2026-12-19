"use strict";
window.ARISChatGPT = ({ $, call, session, reload }) => {
  let value = null, connection = null, timer = null, visible = false, busy = false, proposed = null;
  const current = epoch => epoch === session().epoch && Boolean(session().session);
  const active = () => value?.flow && ['waiting', 'authorizing'].includes(value.flow.state);
  const stop = () => { clearTimeout(timer); timer = null; };
  function notice(text, error = false, working = false) {
    $('chatgpt-message').textContent = text;
    $('chatgpt-message').classList.toggle('error', error);
    $('chatgpt-message').classList.toggle('working', working);
  }
  let reconnect=false;
  function resetCatalog(){
    $('chatgpt-model').replaceChildren();
    $('chatgpt-model-form').hidden=true;
  }
  function controls() {
    const login=!value?.connected || reconnect || Boolean(active());
    $('chatgpt-login').hidden=!login;
    $('chatgpt-reconnect').hidden=!value?.connected || Boolean(active());
    $('chatgpt-reconnect').disabled=busy;
    $('chatgpt-reconnect').textContent=reconnect?'收起授权':'重新授权';
    $('chatgpt-reconnect').setAttribute('aria-expanded',String(login));
    $('chatgpt-local').disabled=busy || Boolean(active());
    $('chatgpt-start').disabled = busy || !login || Boolean(active()) || !$('chatgpt-local').checked;
    $('chatgpt-cancel').hidden = !active();
    $('chatgpt-cancel').disabled = busy || value?.flow?.state === 'authorizing';
    $('chatgpt-disconnect').hidden = !value?.connected;
    $('chatgpt-disconnect').disabled = busy || Boolean(active());
    $('chatgpt-catalog').hidden = !value?.connected;
    $('chatgpt-catalog').disabled = busy || Boolean(active());
    $('chatgpt-catalog').textContent=connection?.enabled?'更换模型':'读取可用模型';
    $('chatgpt-select').disabled = busy || !$('chatgpt-model').value;
    $('chatgpt-model').disabled = busy;
    for (const id of ['chatgpt-confirm-save','chatgpt-confirm-cancel']) $(id).disabled = busy;
  }
  function render(next, connections = null) {
    const transitioned=active() && !['waiting','authorizing'].includes(next?.flow?.state);
    if(!next?.connected || next.connection_id!==value?.connection_id || transitioned || ['waiting','authorizing'].includes(next.flow?.state)){
      resetCatalog();
      reconnect=false;
      $('chatgpt-local').checked=false;
    }
    if(next?.flow?.state!=='waiting'){
      $('chatgpt-link').hidden=true;
      $('chatgpt-link').removeAttribute('href');
    }
    value = next;
    $('chatgpt-panel').hidden = !value;
    if (!value) {connection=null;$('chatgpt-account').textContent='';notice('');return;}
    if(connection?.id!==value.connection_id)connection=null;
    if (connections) connection = connections.find(item => item.id === value.connection_id) || null;
    $('chatgpt-account').textContent = value.connected ? '已连接' + (value.email ? ' · ' + value.email : '') +
      (connection?.enabled?' · 当前模型 '+connection.model:' · 未选择模型') : '尚未连接';
    const states = { waiting:'请在打开的 ChatGPT 页面完成授权。', authorizing:'正在完成授权…',
      connected:'授权成功，请读取并选择账号可用的模型。', failed:'授权未完成，请重新连接。',
      cancelled:'已取消授权。', expired:'授权已超时，请重新连接。' };
    const errors = { token_network:'ARIS 暂时无法连接 OpenAI，请稍后重新授权。', identity_verification:'无法核对 OpenAI 返回的账号身份，请重新授权；若再次失败请联系管理员。', plan_permission_missing:'本次授权没有启用 ChatGPT 计划用量，请在 ChatGPT 中检查此连接的使用权限。', invalid_grant:'授权码或登录已过期，请重新授权。', invalid_client:'OpenAI 未接受此应用注册，请联系管理员。', login_changed:'ARIS 登录已变化，请重新登录后再授权。' };
    if(!busy && (!value.flow || (value.flow.state==='connected' && connection?.enabled)))notice('');
    else if (value.flow && !busy) notice(errors[value.flow.error_code] || states[value.flow.state] || '', value.flow.state === 'failed', value.flow.state === 'authorizing');
    controls(); schedule();
  }
  function schedule() {
    stop(); if (!visible || !active()) return;
    timer = setTimeout(async () => {
      const epoch = session().epoch;
      try { const next = await call({action:'chatgpt_status'}); if (current(epoch)) render(next); }
      catch (error) { if (current(epoch)) notice(error.message, true); }
    },2000);
  }
  $('chatgpt-reconnect').addEventListener('click',()=>{
    if(!value?.connected || busy || active())return;
    reconnect=!reconnect;$('chatgpt-local').checked=false;controls();
    if(reconnect)$('chatgpt-local').focus();
  });
  async function catalog() {
    if(busy || active() || !value?.connected)return;
    resetCatalog();
    const epoch = session().epoch; busy = true; controls(); notice('正在读取模型…', false, true);
    try {
      const result = await call({action:'chatgpt_catalog'});
      if (!current(epoch)) return;
      if(!value?.connected || active() || result.connection_id!==value.connection_id){
        notice('连接已变化，请重新读取模型。',true);return;
      }
      if(!result.models.length){notice('当前账号没有可选模型。',true);return;}
      $('chatgpt-model').replaceChildren(...result.models.map(item => new Option(item.display_name, item.slug)));
      if (connection && result.models.some(item => item.slug === connection.model)) $('chatgpt-model').value = connection.model;
      $('chatgpt-model-form').hidden = false; notice('请选择一个模型并保存。');
    } catch (error) { if (current(epoch)) notice(error.message, true); }
    finally { if (current(epoch)) { busy = false; controls(); } }
  }
  $('chatgpt-local').addEventListener('change', controls);
  $('chatgpt-model').addEventListener('change', controls);
  $('chatgpt-start').addEventListener('click', async () => {
    if (busy || active() || $('chatgpt-login').hidden || !$('chatgpt-local').checked) return;
    const popup = window.open('about:blank','_blank');
    if (popup) popup.opener = null;
    const epoch = session().epoch; busy = true; controls(); notice('正在准备授权…',false,true);
    try {
      const flow = await call({action:'chatgpt_start',local_browser:true});
      if (!current(epoch)) { popup?.close(); return; }
      render({...value,flow});
      if (flow.authorization_url) {
        const url = new URL(flow.authorization_url);
        if (url.origin !== 'https://auth.openai.com' || url.pathname !== '/api/accounts/authorize') throw new Error('授权地址无效。');
        $('chatgpt-link').href = url.href; $('chatgpt-link').hidden = false;
        if (popup) popup.location.replace(url.href);
      } else popup?.close();
      notice('请在 ChatGPT 页面完成授权；完成后本页会自动更新。');
    } catch (error) { popup?.close(); if (current(epoch)) notice(error.message,true); }
    finally { if (current(epoch)) { busy = false; controls(); schedule(); } }
  });
  $('chatgpt-cancel').addEventListener('click', async () => {
    if (busy || !active()) return;
    const epoch = session().epoch; busy = true; controls();
    try { const flow = await call({action:'chatgpt_cancel',flow_id:value.flow.flow_id}); if (current(epoch)) { render({...value,flow}); notice('已取消授权。'); $('chatgpt-link').hidden = true; } }
    catch (error) { if (current(epoch)) notice(error.message,true); }
    finally { if (current(epoch)) { busy = false; controls(); } }
  });
  $('chatgpt-catalog').addEventListener('click', catalog);
  function confirm(action) {
    if (busy) return;
    proposed = action;
    $('chatgpt-confirm-text').textContent = action === 'disconnect' ? '断开本人的 ChatGPT 连接，并清除本机保存的访问凭据？' : '将本人 ChatGPT 连接使用的模型设为 ' + $('chatgpt-model').selectedOptions[0].textContent + '？';
    $('chatgpt-confirm-status').textContent = ''; $('chatgpt-confirm').showModal();
  }
  $('chatgpt-disconnect').addEventListener('click', () => confirm('disconnect'));
  $('chatgpt-model-form').addEventListener('submit', event => { event.preventDefault(); if ($('chatgpt-model').value) confirm('select'); });
  $('chatgpt-confirm-cancel').addEventListener('click', () => { if (!busy) { proposed = null; $('chatgpt-confirm').close(); } });
  $('chatgpt-confirm').addEventListener('cancel', event => { if (busy) event.preventDefault(); else proposed = null; });
  $('chatgpt-confirm-save').addEventListener('click', async () => {
    if (!proposed || busy) return;
    const action = proposed, epoch = session().epoch; proposed = null; busy = true;
    $('chatgpt-confirm-status').textContent = 'Saving…'; controls();
    const body = action === 'disconnect' ? {action:'chatgpt_disconnect'} : {action:'chatgpt_select',request:{
      expected_version:connection?.version || 0,model:$('chatgpt-model').value,label:connection?.label || 'My ChatGPT'}};
    try {
      const result = await call(body);
      if (!current(epoch)) return;
      $('chatgpt-confirm').close();
      await reload();
      if (!current(epoch)) return;
      if (action === 'disconnect') {
        $('chatgpt-model-form').hidden = true; $('chatgpt-model').replaceChildren(); $('chatgpt-link').hidden = true;
        notice(result.remote_revocation_confirmed ? '已断开连接。' : '本机凭据已清除；远端撤销尚未确认，可到 ChatGPT Settings → Usage 检查连接。');
      } else {resetCatalog();notice('模型已保存，可以开始提问。');}
    } catch (error) { if (current(epoch)) { $('chatgpt-confirm').close(); notice(error.message,true); } }
    finally { if (current(epoch)) { busy = false; controls(); } }
  });
  return {render, clear() { stop(); value = connection = proposed = null; busy = visible = false;
    $('chatgpt-model').replaceChildren(); $('chatgpt-model-form').hidden = true; $('chatgpt-link').hidden = true;
    reconnect=false;$('chatgpt-account').textContent='';$('chatgpt-link').removeAttribute('href'); $('chatgpt-local').checked = false; $('chatgpt-confirm').close(); notice(''); },
    present() { visible = true; schedule(); }, leave() { visible = false; stop(); }};
};
