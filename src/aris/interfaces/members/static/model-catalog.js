"use strict";
window.ARISModelCatalog = ({$,call,session,editor}) => {
  let version=0,loading=false,rows=[];
  const status=text=>{$('models-catalog-status').textContent=text;};
  function source(){
    const state=editor(),connection=state.connection,configuration=connection?.configuration;
    if(!session().session || session().session.actor.role!=='admin' || state.blocked || !connection?.enabled || !$('models-enabled').checked || !connection.editable || !configuration || configuration.protocol==='chatgpt_responses' || state.id!==connection.id || state.version!==connection.version || $('models-key').value || $('models-url').value.trim()!==configuration.base_url || $('models-protocol').value!==configuration.protocol || (configuration.protocol==='anthropic_messages' && $('models-anthropic-version').value!==configuration.anthropic_version))return null;
    return {connection_id:connection.id,expected_version:connection.version};
  }
  function controls(){
    const blocked=loading || !source();
    $('models-catalog-load').disabled=blocked;
    $('models-catalog-select').disabled=blocked || !rows.length;
    $('models-catalog-select').hidden=!rows.length;
    $('models-catalog-status').setAttribute('aria-busy',String(loading));
    $('models-catalog-status').classList.toggle('working',loading);
  }
  function clear(){version++;loading=false;rows=[];$('models-catalog-select').replaceChildren();status('');controls();}
  async function load(){
    const query=source();if(!query || loading)return;
    const epoch=session().epoch,token=++version,key=JSON.stringify(query);
    const current=()=>epoch===session().epoch && token===version && JSON.stringify(source())===key;
    loading=true;rows=[];$('models-catalog-select').replaceChildren();status('正在读取模型目录…');controls();
    try{
      const result=await call({action:'connection_catalog',request:query});
      if(!current())return;
      if(result.connection_id!==query.connection_id || result.connection_version!==query.expected_version || !Array.isArray(result.models) || result.models.length>128 || typeof result.truncated!=='boolean' || result.models.some(item=>typeof item.id!=='string' || !item.id || [...item.id].length>256 || /[\s\x00-\x1f]/.test(item.id) || typeof item.label!=='string' || !item.label || [...item.label].length>256))throw Error('模型目录暂时不可用。');
      rows=result.models;
      const option=(text,value)=>{const node=document.createElement('option');node.textContent=text;node.value=value;return node;};
      $('models-catalog-select').replaceChildren(option('选择模型并填入下方输入框',''),...rows.map(item=>option(item.label===item.id?item.id:item.label+' · '+item.id,item.id)));
      status(rows.length?(result.truncated?'已读取部分目录 · ':'已读取 ')+rows.length+' 个模型。选择后仍需保存更改。':'目录为空；你仍可以手动填写模型标识。');
    }catch(error){
      if(current())status(({MODEL_CATALOG_AUTHENTICATION:'提供方未接受已保存的凭据，请检查连接配置。',MODEL_CATALOG_UNSUPPORTED:'此提供方未开放模型目录，可手动填写模型标识。',MODEL_CATALOG_RATE_LIMIT:'提供方暂时限制目录读取，请稍后重试。',MODEL_CONNECTION_CHANGED:'已保存的连接已更新，请重新打开连接后读取。',PERMISSION_DENIED:'当前账号没有连接管理权限。'})[error.code] || '暂时无法读取模型目录，可手动填写模型标识。');
    }finally{if(epoch===session().epoch && token===version){if(!current()){rows=[];$('models-catalog-select').replaceChildren();status('');}loading=false;}controls();}
  }
  $('models-catalog-load').addEventListener('click',load);
  $('models-catalog-select').addEventListener('change',()=>{if(loading || !source())return;const value=$('models-catalog-select').value;if(rows.some(item=>item.id===value)){$('models-model').value=value;status('已填入模型标识。核对连接与费率后，点击保存更改。');}});
  for(const id of ['models-url','models-protocol','models-key','models-anthropic-version','models-enabled'])for(const event of ['input','change'])$(id).addEventListener(event,clear);
  return {clear,controls};
};
