/* 多第三方中转端点配置：卡片式增删 + 自动拉取模型列表 + 测试连接 */
(function () {
  'use strict';
  var PREFIX = 'custom:';
  var MAX = 8;
  var I = {
    tag: '自定义中转', endpoint: '中转端点', del: '删除', name: '名称（自定义）',
    nameHint: '仅用于区分多个中转，会显示在模型选择框里', protocol: '协议类型',
    apiUrl: 'API 地址', apiUrlHint: '可填根地址或 /v1，或完整端点；内网地址自动使用 http',
    apiKey: 'API Key', noAuth: '自建无鉴权网关可留空', authStyle: '认证方式', auto: '自动',
    both: '两者都带', model: '模型', fetchModels: '获取模型列表', fetchFirst: '请先获取模型列表',
    manualModel: '或手动填写模型 ID（网关不支持列表接口时）',
    modelHint: '点「获取模型列表」自动拉取；若网关不支持该接口，可手动填写',
    headers: '额外请求头（可选）', maxTokens: '最大输出 tokens（可选）', temp: '温度（可选）',
    testConn: '测试连接', maxEndpoints: '最多同时配置 8 个中转端点',
    confirmDel: '确定删除这个中转端点吗？', needUrl: '请先填写 API 地址',
    needModel: '请先获取并选择模型，或在下方手动填写模型 ID', fetching: '获取中...',
    testing: '测试中...', fetched: '已获取', modelsUnit: '个模型', noModels: '未获取到模型',
    connOk: '连接成功', connFail: '连接失败'
  };

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  var endpoints = [];
  try {
    var node = document.getElementById('custom_endpoints_json_data');
    endpoints = JSON.parse((node && node.textContent) || '[]');
    if (!Array.isArray(endpoints)) endpoints = [];
  } catch (e) { endpoints = []; }

  function collect() {
    return Array.from(document.querySelectorAll('.custom-endpoint-card')).map(function (card) {
      return {
        name: card.querySelector('.ep-name').value.trim(),
        protocol: card.querySelector('.ep-protocol').value,
        api_url: card.querySelector('.ep-api-url').value.trim(),
        api_key: card.querySelector('.ep-api-key').value,
        auth_style: card.querySelector('.ep-auth-style').value,
        model: card.querySelector('.ep-model-select').value || card.querySelector('.ep-model-manual').value.trim(),
        headers: card.querySelector('.ep-headers').value,
        max_tokens: card.querySelector('.ep-max-tokens').value,
        temperature: card.querySelector('.ep-temperature').value
      };
    });
  }

  function syncDropdown() {
    var sel = document.getElementById('selected_model');
    if (!sel) return;
    var prev = sel.value;
    Array.from(sel.querySelectorAll('option')).forEach(function (o) {
      if (o.value.indexOf(PREFIX) === 0) o.remove();
    });
    endpoints.forEach(function (ep) {
      var opt = document.createElement('option');
      opt.value = PREFIX + ep.name;
      opt.textContent = I.tag + ' · ' + ep.name;
      sel.appendChild(opt);
    });
    if (prev && Array.from(sel.options).some(function (o) { return o.value === prev; })) sel.value = prev;
  }

  function syncInput() {
    endpoints = collect();
    var input = document.getElementById('custom_endpoints_input');
    if (input) input.value = JSON.stringify(endpoints);
    syncDropdown();
  }

  function cardHtml(idx, ep) {
    var p = esc;
    var auth = ep.auth_style || 'auto';
    return `
    <div class="card mb-3 custom-endpoint-card" data-idx="${idx}" style="border: 1px solid #e5e7eb; border-radius: 10px;">
      <div class="card-body" style="padding: 1.25rem;">
        <div class="d-flex justify-content-between align-items-center mb-3">
          <strong style="color: #111827; font-size: 1rem;">${I.endpoint} #${idx + 1}</strong>
          <button type="button" class="btn btn-sm btn-outline-danger remove-custom-card">${I.del}</button>
        </div>
        <div class="row">
          <div class="col-md-6 form-group">
            <label style="font-weight: 600; color: #111827;">${I.name}</label>
            <input type="text" class="form-control ep-name" value="${p(ep.name)}" placeholder="MagPie / NewAPI" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
            <small class="form-text text-muted">${I.nameHint}</small>
          </div>
          <div class="col-md-6 form-group">
            <label style="font-weight: 600; color: #111827;">${I.protocol}</label>
            <select class="form-control ep-protocol" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
              <option value="openai" ${ep.protocol === 'anthropic' ? '' : 'selected'}>OpenAI 兼容（/v1/chat/completions）</option>
              <option value="anthropic" ${ep.protocol === 'anthropic' ? 'selected' : ''}>Anthropic 兼容（/v1/messages）</option>
            </select>
          </div>
        </div>
        <div class="form-group">
          <label style="font-weight: 600; color: #111827;">${I.apiUrl}</label>
          <input type="text" class="form-control ep-api-url" value="${p(ep.api_url)}" placeholder="https://your-gateway.com/v1" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
          <small class="form-text text-muted">${I.apiUrlHint}</small>
        </div>
        <div class="row">
          <div class="col-md-8 form-group">
            <label style="font-weight: 600; color: #111827;">${I.apiKey}</label>
            <input type="password" class="form-control ep-api-key" value="${p(ep.api_key)}" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
            <small class="form-text text-muted">${I.noAuth}</small>
          </div>
          <div class="col-md-4 form-group">
            <label style="font-weight: 600; color: #111827;">${I.authStyle}</label>
            <select class="form-control ep-auth-style" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
              <option value="auto" ${auth === 'auto' ? 'selected' : ''}>${I.auto}</option>
              <option value="bearer" ${auth === 'bearer' ? 'selected' : ''}>Bearer</option>
              <option value="x-api-key" ${auth === 'x-api-key' ? 'selected' : ''}>x-api-key</option>
              <option value="both" ${auth === 'both' ? 'selected' : ''}>${I.both}</option>
            </select>
          </div>
        </div>
        <div class="form-group">
          <label style="font-weight: 600; color: #111827;">${I.model}</label>
          <div class="d-flex align-items-start gap-2">
            <select class="form-control ep-model-select" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
              <option value="">${ep.model ? p(ep.model) : I.fetchFirst}</option>
              ${ep.model ? '<option value="' + p(ep.model) + '" selected>' + p(ep.model) + '</option>' : ''}
            </select>
            <button type="button" class="btn btn-outline-primary fetch-models-btn" style="border-radius: 6px; white-space: nowrap;">🔄 ${I.fetchModels}</button>
          </div>
          <input type="text" class="form-control ep-model-manual mt-2" value="${p(ep.model)}" placeholder="${I.manualModel}" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem; display: none;">
          <small class="form-text text-muted ep-models-hint">${I.modelHint}</small>
        </div>
        <div class="form-group">
          <label style="font-weight: 600; color: #111827;">${I.headers}</label>
          <textarea class="form-control ep-headers" rows="2" placeholder='{"X-Title": "QuickForm"}' style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem; font-family: monospace;">${p(ep.headers)}</textarea>
        </div>
        <div class="row">
          <div class="col-md-6 form-group">
            <label style="font-weight: 600; color: #111827;">${I.maxTokens}</label>
            <input type="number" min="1" class="form-control ep-max-tokens" value="${p(ep.max_tokens)}" placeholder="4000" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
          </div>
          <div class="col-md-6 form-group">
            <label style="font-weight: 600; color: #111827;">${I.temp}</label>
            <input type="number" step="0.1" min="0" max="2" class="form-control ep-temperature" value="${p(ep.temperature)}" placeholder="0.7" style="border: 1px solid #d1d5db; border-radius: 6px; padding: 0.625rem 0.875rem;">
          </div>
        </div>
        <button type="button" class="btn btn-info test-custom-btn" style="font-weight: 500; background-color: #c9ab84; border: none; border-radius: 6px; padding: 0.625rem 1.5rem;">${I.testConn}</button>
        <span class="ep-status ml-2" style="font-size: 0.875rem;"></span>
      </div>
    </div>`;
  }

  function render() {
    var box = document.getElementById('custom_cards');
    if (!box) return;
    box.innerHTML = endpoints.map(function (ep, i) { return cardHtml(i, ep); }).join('');
    syncInput();
  }

  function init() {
    var addBtn = document.getElementById('add_custom_card');
    var cards = document.getElementById('custom_cards');
    var form = document.getElementById('aiConfigForm');
    if (!addBtn || !cards) return;

    addBtn.addEventListener('click', function () {
      if (endpoints.length >= MAX) { alert(I.maxEndpoints); return; }
      endpoints.push({ name: '中转' + (endpoints.length + 1), protocol: 'openai', api_url: '', api_key: '', auth_style: 'auto', model: '', headers: '', max_tokens: '', temperature: '' });
      render();
    });

    cards.addEventListener('click', async function (ev) {
      var card = ev.target.closest('.custom-endpoint-card');
      if (!card) return;
      var idx = Number(card.getAttribute('data-idx'));
      var status = card.querySelector('.ep-status');

      if (ev.target.classList.contains('remove-custom-card')) {
        if (!confirm(I.confirmDel)) return;
        endpoints.splice(idx, 1);
        render();
        return;
      }
      if (!ev.target.classList.contains('fetch-models-btn') && !ev.target.classList.contains('test-custom-btn')) return;

      var ep = collect()[idx];
      if (!ep.api_url) { alert(I.needUrl); return; }
      var isFetch = ev.target.classList.contains('fetch-models-btn');
      var original = ev.target.textContent;
      ev.target.textContent = isFetch ? I.fetching : I.testing;
      ev.target.disabled = true;
      status.textContent = '';
      try {
        var payload = { api_key: ep.api_key, api_url: ep.api_url, protocol: ep.protocol, auth_style: ep.auth_style, headers: ep.headers };
        if (!isFetch) {
          if (!ep.model) { alert(I.needModel); return; }
          payload.model = PREFIX + ep.name;
          payload.model_name = ep.model;
          payload.max_tokens = ep.max_tokens;
          payload.temperature = ep.temperature;
        }
        var resp = await fetch(isFetch ? '/ai/models' : '/test_api_key', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload)
        });
        var result = await resp.json();
        if (isFetch) {
          if (result.success && result.models && result.models.length) {
            var sel = card.querySelector('.ep-model-select');
            var keep = sel.value || ep.model;
            sel.innerHTML = result.models.map(function (m) { return '<option value="' + m + '">' + m + '</option>'; }).join('');
            if (keep && result.models.indexOf(keep) >= 0) sel.value = keep;
            status.textContent = '✅ ' + I.fetched + ' ' + result.count + ' ' + I.modelsUnit;
            status.style.color = '#059669';
            card.querySelector('.ep-model-manual').style.display = 'block';
            syncInput();
          } else {
            status.textContent = '⚠ ' + (result.error || I.noModels);
            status.style.color = '#b45309';
            card.querySelector('.ep-model-manual').style.display = 'block';
          }
        } else {
          status.textContent = result.success ? '✅ ' + (result.message || I.connOk) : '❌ ' + (result.error || I.connFail);
          status.style.color = result.success ? '#059669' : '#dc2626';
        }
      } catch (e) {
        status.textContent = '❌ ' + e.message;
        status.style.color = '#dc2626';
      } finally {
        ev.target.textContent = original;
        ev.target.disabled = false;
      }
    });

    cards.addEventListener('input', syncInput);
    cards.addEventListener('change', syncInput);
    if (form) form.addEventListener('submit', syncInput);
    render();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();