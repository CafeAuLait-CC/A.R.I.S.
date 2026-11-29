"use strict";
window.ARISModels = ({ $, request, session }) => {
  const media = 'application/vnd.aris.models+json';
  const endpoint = '/internal/members/general';
  let version = 0, visible = false, busy = false, timer = null, run = null;
  let connections = [], editId = null, editVersion = 0, proposed = null, saving = false;
  let pendingAsk = null;
  let recent = [];
  const active = value => value && ['pending', 'running'].includes(value.state);
  const call = body => request(endpoint, body, 'POST', null, media);
  const chatgpt = window.ARISChatGPT({ $, call, session, reload: () => open() });
  const current = epoch => epoch === session().epoch && Boolean(session().session);
  const element = (tag, text, css) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (css) node.className = css;
    return node;
  };
  function message(text, error = false, working = false) {
    $('models-message').textContent = text;
    $('models-message').hidden = !text;
    $('models-message').classList.toggle('error', error);
    $('models-message').classList.toggle('working', working);
  }
  function controls() {
    $('models-send').disabled = busy || active(run) || !connections.some(item => item.enabled);
    $('models-connection').disabled = busy || active(run);
    $('models-question').disabled = busy || active(run);
    $('models-cancel').hidden = !active(run);
    $('models-cancel').disabled = busy;
    document.querySelectorAll('#models-history-list button').forEach(node => node.disabled = busy || active(run));
    for (const id of ['models-save', 'models-new', 'models-edit']) $(id).disabled = saving;
    for (const id of ['models-confirm-save', 'models-confirm-cancel', 'models-confirm-close']) $(id).disabled = saving;
  }
  function clearTimer() { clearTimeout(timer); timer = null; }
  function clear() {
    version++; visible = false; busy = saving = false; run = null; connections = [];
    editId = null; proposed = null; pendingAsk = null; recent = []; clearTimer(); chatgpt.clear();
    $('models-key').value = ''; $('models-question').value = '';
    $('models-answer-text').textContent = ''; $('models-answer').hidden = true;
    $('models-history-list').replaceChildren(); $('models-history').hidden = true;
    $('models-usage').replaceChildren(); $('models-usage-rows').replaceChildren(); $('models-usage-breakdown').hidden = true; $('models-confirm').close(); message(''); controls();
  }
  function configureConnection(value = null) {
    editId = value?.id || crypto.randomUUID(); editVersion = value?.version || 0;
    $('models-label').value = value?.label || '';
    $('models-protocol').value = value?.configuration?.protocol || 'chat_completions';
    $('models-url').value = value?.configuration?.base_url || 'https://api.openai.com/v1';
    $('models-model').value = value?.model || '';
    $('models-chat-limit').value = value?.configuration?.chat_token_parameter || 'max_tokens';
    $('models-chat-role').value = value?.configuration?.chat_instructions_role || 'system';
    $('models-anthropic-version').value = value?.configuration?.anthropic_version || '2026-10-21';
    $('models-key').value = ''; $('models-key').required = !value;
    $('models-key').placeholder = value ? '留空保留原密钥' : '';
    $('models-shared').checked = value?.shared === true;
    $('models-enabled').checked = value?.enabled !== false;
  }
  function renderConnections(value) {
    connections = value.connections;
    chatgpt.render(value.chatgpt, connections);
    const previous = $('models-connection').value;
    const usable = connections.filter(item => item.enabled && (item.owned || item.shared));
    $('models-connection').replaceChildren(...usable.map(item => new Option(item.label + ' · ' + item.model, item.id)));
    if (!usable.length) $('models-connection').append(new Option('尚未配置可用的模型连接', ''));
    else if (usable.some(item => item.id === previous)) $('models-connection').value = previous;
    $('models-settings').hidden = !value.can_manage_shared;
    $('models-usage-scope-label').hidden = !value.can_manage_shared;
    if (!value.can_manage_shared) $('models-usage-scope').value = 'own';
    const editable = connections.filter(item => item.editable && item.protocol !== 'chatgpt_responses');
    $('models-edit').replaceChildren(new Option('新增连接', ''), ...editable.map(item => new Option(item.label, item.id)));
    if (!editId || !connections.some(item => item.id === editId)) configureConnection();
    else $('models-edit').value = editId;
    recent = value.recent_runs; renderHistory();
    if (value.active_run) { run = value.active_run; renderRun(); }
    controls();
  }
  function renderHistory() {
    $('models-history-list').replaceChildren();
    $('models-history').hidden = !recent.length;
    for (const item of recent) {
      const button = element('button', item.prompt_excerpt, 'quiet model-history-item');
      button.type = 'button'; button.addEventListener('click', () => readHistory(item.id));
      $('models-history-list').append(button);
    }
  }
  function renderUsage(value) {
    const totals = value.totals, format = number => Number(number).toLocaleString('zh-CN');
    const rows = [['调用尝试', format(totals.attempts)], ['已知输入 Token', format(totals.known_input_tokens)],
      ['已知输出 Token', format(totals.known_output_tokens)], ['成功', format(totals.completed)],
      ['失败 / 中断', format(totals.failed) + ' / ' + format(totals.interrupted)],
      ['累计费用', totals.missing_cost_reports ? '未知' : '$' + Number(totals.known_cost_usd).toFixed(6)]];
    $('models-usage').replaceChildren(...rows.map(([label, value]) => {
      const item = element('div'); item.append(element('dt', label), element('dd', value)); return item;
    }));
    const notes = [];
    if (totals.missing_input_reports || totals.missing_output_reports) notes.push('输入用量缺报 ' + format(totals.missing_input_reports) + ' 次，输出用量缺报 ' + format(totals.missing_output_reports) + ' 次');
    if (value.in_progress) notes.push(format(value.in_progress) + ' 次调用尚在进行');
    if (totals.missing_cost_reports) notes.push('未返回用量或没有可靠定价的调用，费用保持未知');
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
  async function refreshUsage() {
    const epoch = session().epoch;
    const value = await call({ action: 'usage', scope: $('models-usage-scope').value });
    if (current(epoch)) renderUsage(value);
  }
  async function open() {
    const epoch = session().epoch, token = ++version;
    message('正在读取模型连接…', false, true);
    const value = await call({ action: 'connections' });
    if (!current(epoch) || token !== version) return;
    renderConnections(value);
    if (!run && recent.length) await readHistory(recent[0].id);
    await refreshUsage();
    if (current(epoch) && token === version) message(active(run) ? '正在思考…' : '', false, active(run));
  }
  function renderRun() {
    if (!run) return;
    const errors = { MODEL_OAUTH_REQUIRED: 'ChatGPT 授权已失效，请在个人连接中重新授权。', authentication: '模型认证失败，请管理员检查连接密钥。', rate_limit: '提供方暂时限制了调用，请稍后重试。',
      invalid_request: '提供方不支持当前模型名称或协议参数，请检查模型连接。',
      timeout: '回答超时，已停止等待。', process_restarted: '服务重启中断了这次回答，可以重新提问。',
      output_limit: '回答超过大小限制，请缩小问题范围。', cancelled: '已停止回答。' };
    $('models-answer').hidden = active(run) || !run.answer;
    if (run.answer_html !== undefined) $('models-answer-text').innerHTML = run.answer_html;
    else $('models-answer-text').textContent = run.answer || '';
    if (active(run)) message('正在思考…', false, true);
    else if (run.state === 'completed') message('');
    else if (run.state === 'cancelled') message('已停止回答。');
    else message(errors[run.error_code] || '暂时无法完成这次回答，请检查连接后重试。', true);
    controls();
  }
  function schedule() {
    clearTimer(); if (!visible || !active(run)) return;
    timer = setTimeout(poll, 1500);
  }
  async function poll() {
    timer = null;
    if (!visible || !active(run)) return;
    const epoch = session().epoch, id = run.id;
    try {
      const value = await call({ action: 'run', run_id: id });
      if (!current(epoch) || !run || run.id !== id) return;
      run = value; renderRun();
      if (active(run)) schedule(); else {
        recent = [{ id: run.id, prompt_excerpt: run.prompt.slice(0,160), state:run.state }, ...recent.filter(item => item.id !== run.id)].slice(0,20);
        renderHistory(); await refreshUsage();
      }
    } catch (error) { if (current(epoch)) message('暂时无法读取回答状态；刷新连接与用量后可继续查看。', true); }
  }
  async function readHistory(id) {
    if (busy) return;
    const epoch = session().epoch;
    try {
      const value = await call({ action: 'run', run_id: id });
      if (!current(epoch)) return;
      clearTimer(); run = value; $('models-question').value = value.prompt;
      renderRun(); schedule();
    } catch (error) { if (current(epoch)) message(error.message, true); }
  }
  $('models-question-form').addEventListener('submit', async event => {
    event.preventDefault(); if (busy || active(run)) return;
    const epoch = session().epoch, prompt = $('models-question').value.trim(), id = $('models-connection').value;
    if (!prompt || !id) return;
    if (!pendingAsk || pendingAsk.prompt !== prompt || pendingAsk.connection_id !== id) pendingAsk = { connection_id: id, client_request_id: crypto.randomUUID(), prompt };
    busy = true; controls(); message('正在思考…', false, true);
    $('models-answer').hidden = true;
    try {
      const value = await call({ action: 'ask', request: pendingAsk });
      if (!current(epoch)) return;
      pendingAsk = null;
      run = value; renderRun(); schedule();
    } catch (error) { if (current(epoch)) message(error.message, true); }
    finally { if (current(epoch)) { busy = false; controls(); } }
  });
  $('models-cancel').addEventListener('click', async () => {
    if (!active(run) || busy) return;
    const epoch = session().epoch; busy = true; controls();
    try { const value = await call({ action: 'cancel', run_id: run.id }); if (current(epoch)) { run = value; clearTimer(); renderRun(); await refreshUsage(); } }
    catch (error) { if (current(epoch)) message(error.message, true); }
    finally { if (current(epoch)) { busy = false; controls(); } }
  });
  $('models-refresh').addEventListener('click', () => open().then(schedule).catch(error => message(error.message, true)));
  $('models-usage-scope').addEventListener('change', () => refreshUsage().catch(error => message(error.message, true)));
  $('models-new').addEventListener('click', () => { $('models-edit').value = ''; configureConnection(); });
  $('models-edit').addEventListener('change', () => configureConnection(connections.find(item => item.id === $('models-edit').value)));
  $('models-protocol').addEventListener('change', () => {
    if (['', 'https://api.openai.com/v1', 'https://api.anthropic.com/v1'].includes($('models-url').value)) $('models-url').value = $('models-protocol').value === 'anthropic_messages' ? 'https://api.anthropic.com/v1' : 'https://api.openai.com/v1';
  });
  $('models-config-form').addEventListener('submit', event => {
    event.preventDefault(); if (saving) return;
    proposed = { connection_id: editId, expected_version: editVersion, label: $('models-label').value.trim(),
      configuration: { ...(connections.find(item => item.id === editId)?.configuration || {}), protocol: $('models-protocol').value, base_url: $('models-url').value.trim(), model: $('models-model').value.trim(), chat_token_parameter: $('models-chat-limit').value, chat_instructions_role: $('models-chat-role').value, anthropic_version: $('models-anthropic-version').value },
      shared: $('models-shared').checked, enabled: $('models-enabled').checked };
    if ($('models-key').value) proposed.credential = $('models-key').value;
    const rows = [['连接名称', proposed.label], ['API Base URL', proposed.configuration.base_url], ['模型', proposed.configuration.model],
      ['共享给工作区', proposed.shared ? '是' : '否'], ['连接状态', proposed.enabled ? '启用' : '停用'], ['API key', proposed.credential ? '更新密钥' : '保留原密钥']];
    $('models-confirm-content').replaceChildren(...rows.flatMap(([label, value]) => [element('dt', label), element('dd', value)]));
    $('models-confirm-status').textContent = ''; $('models-confirm').showModal();
  });
  function cancelConfirm() { if (!saving) { proposed = null; $('models-confirm').close(); } }
  $('models-confirm-close').addEventListener('click', cancelConfirm);
  $('models-confirm-cancel').addEventListener('click', cancelConfirm);
  $('models-confirm').addEventListener('cancel', event => { if (saving) event.preventDefault(); else proposed = null; });
  $('models-confirm-save').addEventListener('click', async () => {
    if (!proposed || saving) return;
    const epoch = session().epoch, body = proposed; proposed = null; saving = true;
    $('models-key').value = ''; $('models-confirm-status').textContent = 'Saving…'; controls();
    try {
      const value = await call({ action: 'save_connection', request: body });
      if (!current(epoch)) return;
      configureConnection(value); $('models-confirm').close(); await open();
      if (current(epoch)) message('模型连接已保存。');
    } catch (error) { if (current(epoch)) { $('models-confirm').close(); message(error.name === 'AbortError' ? '保存结果尚未确认，请刷新连接后查看。' : error.message, true); } }
    finally { delete body.credential; if (current(epoch)) { saving = false; controls(); } }
  });
  return { clear, open, present() { visible = true; schedule(); chatgpt.present(); }, leave() { visible = false; clearTimer(); chatgpt.leave(); } };
};
