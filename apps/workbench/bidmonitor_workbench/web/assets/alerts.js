'use strict';

const workbenchAlerts = (() => {
  const element = id => document.getElementById(id);
  const dialog = element('alertDialog');
  const form = element('alertForm');
  const channels = {email:'邮件', wechat:'企业微信', sms:'短信', voice:'语音电话'};
  const services = {ai:'AI 复核', ...channels};
  const statuses = {pending:'等待处理', processing:'处理中', retrying:'等待重试', sent:'渠道已接收', matched:'复核通过',
    filtered:'复核排除', failed:'处理失败', uncertain:'送达待核实', cancelled:'已取消'};
  let config = null;
  let editing = null;
  let createKey = null;
  let saving = false;
  let refreshSeq = 0;
  let previewSeq = 0;

  function parseWords(field) {
    const existing = editing?.[field.name] || [];
    if (field.value === existing.join('\n')) return existing;
    // Preserve an existing literal phrase when another line or contact setting is edited.
    const words = field.value.split('\n').flatMap(line => {
      const phrase = line.trim();
      return existing.includes(phrase) ? [phrase] : phrase.split(/[,，、;；]+/u);
    });
    return [...new Set(words.map(word => word.trim()).filter(Boolean))];
  }
  function rules() {
    return {
      include_words:parseWords(form.elements.include_words),
      exclude_words:parseWords(form.elements.exclude_words),
      ai_prompt:form.elements.ai_prompt.value.trim()
    };
  }
  function validKeywords() {
    for (const [name, label] of [['include_words', '关注词'], ['exclude_words', '排除词']]) {
      const field = form.elements[name];
      const words = parseWords(field);
      let error = '';
      if (words.length > 40) error = label + '最多可填写 40 个。';
      else if (words.some(word => [...word].length > 80)) error = '每个' + label + '最多 80 个字。';
      field.setCustomValidity(error);
      if (!field.reportValidity()) return false;
    }
    return true;
  }
  function showFormError(message = '') {
    const node = element('alertFormError');
    node.hidden = !message;
    node.textContent = message;
  }

  function render() {
    const ready = Object.keys(services).filter(key => config.channels[key]);
    const inactive = Object.keys(services).filter(key => !config.channels[key]);
    const summary = element('alertServices');
    const serviceList = keys => keys.map(key => services[key]).join('、');
    if (!config.outbound_enabled) {
      summary.textContent = '服务器外发已关闭。可以保存停用的配置，并用已收录公告预览关键词。';
    } else {
      summary.textContent = [
        ready.length ? '服务端已配置：' + serviceList(ready) : '',
        inactive.length ? '待配置：' + serviceList(inactive) : ''
      ].filter(Boolean).join('　');
    }
    element('alertContacts').innerHTML = config.contacts.length ? config.contacts.map(contact => {
      const selected = Object.keys(channels).filter(key => contact.channels[key]).map(key => channels[key]).join('、');
      const includes = contact.include_words.join('、');
      const excludes = contact.exclude_words.join('、');
      return `<div class="alert-contact">
        <div><strong>${esc(contact.name)}</strong> ${tag(contact.enabled ? '已启用' : '已停用', contact.enabled ? 'green' : '')}
        <small>${esc(includes ? '关注：' + includes : '尚未设置关注词')}${excludes ? ' · 排除：' + esc(excludes) : ''}</small>
        <small>${esc(selected || '尚未设置渠道')}${contact.ai_prompt ? ' · AI 复核' : ''}</small></div>
        <button class="button" type="button" data-edit-alert="${esc(contact.id)}" aria-label="编辑联系人 ${esc(contact.name)}">编辑</button></div>`;
    }).join('') : '<p class="alert-empty">暂无预警联系人。</p>';

    element('alertEvents').innerHTML = config.events.length ? config.events.map(event => {
      const status = statuses[event.status] || '状态待确认';
      const tone = ['sent','matched'].includes(event.status) ? 'green' : ['uncertain','failed','retrying'].includes(event.status) ? 'orange' : '';
      const byline = [event.contact_name, services[event.channel], event.updated_at && prettyTime(event.updated_at)].filter(Boolean);
      return `<div class="alert-event"><div><strong>${esc(event.title)}</strong>
        <small>${esc(byline.join(' · '))}</small>${event.reason ? `<small>${esc(event.reason)}</small>` : ''}</div>${tag(status,tone)}</div>`;
    }).join('') : '<p class="alert-empty">暂无预警记录。</p>';
  }

  async function refresh() {
    if (currentAccount?.role !== 'admin') return;
    const seq = ++refreshSeq;
    const error = element('alertLoadError');
    try {
      const data = await api('/api/admin/alerts');
      if (seq !== refreshSeq) return;
      config = data;
      error.hidden = true;
      element('alertAdd').disabled = false;
      render();
    } catch (failure) {
      if (seq !== refreshSeq) return;
      if (!config) element('alertServices').textContent = '';
      error.textContent = failure.message + '。请刷新预警配置重试。';
      error.hidden = false;
    }
  }

  function open(contact = null) {
    if (saving || !config || currentAccount?.role !== 'admin') return;
    previewSeq++;
    form.reset();
    for (const name of ['include_words', 'exclude_words']) form.elements[name].setCustomValidity('');
    editing = contact;
    createKey = contact ? null : crypto.randomUUID();
    if (contact) {
      form.elements.name.value = contact.name;
      form.elements.enabled.checked = contact.enabled;
      form.elements.include_words.value = contact.include_words.join('\n');
      form.elements.exclude_words.value = contact.exclude_words.join('\n');
      form.elements.ai_prompt.value = contact.ai_prompt;
      for (const key of Object.keys(channels)) form.elements[key].value = contact.channels[key] || '';
    }
    element('alertDialogTitle').textContent = contact ? '编辑预警联系人' : '添加预警联系人';
    element('alertDelete').hidden = !contact;
    element('alertActivationHint').textContent = config.outbound_enabled
      ? '启用或修改后，按新配置筛选此后入库的公告。停用或修改时，已开始处理的通知仍可能送达。'
      : '服务器外发已关闭，目前可将联系人保存为停用状态。';
    element('alertPreviewResults').replaceChildren();
    showFormError();
    dialog.showModal();
    form.elements.name.focus();
  }

  async function preview() {
    if (!validKeywords()) return;
    const values = rules();
    const result = element('alertPreviewResults');
    if (!values.include_words.length) {
      result.textContent = '请先填写至少一个关注词。';
      form.elements.include_words.focus();
      return;
    }
    const seq = ++previewSeq;
    result.textContent = '正在筛选近期入库公告…';
    try {
      const data = await api('/api/admin/alerts/preview', 'POST', values);
      if (seq !== previewSeq || !dialog.open) return;
      const canReview = config.outbound_enabled && config.channels.ai;
      const details = data.items.map(item => `<li>
        <div class="alert-preview-item"><span>${esc(item.title)}<small>命中：${esc(item.matched_words.join('、'))}</small></span>
          ${data.ai_requested ? `<button type="button" class="button" data-review-project="${esc(item.project_id)}" aria-label="AI 试筛：${esc(item.title)}" ${canReview ? '' : 'disabled'}>AI 试筛</button>` : ''}
        </div><div class="alert-review-result"></div></li>`).join('');
      let aiNote = '';
      if (details && data.ai_requested) {
        aiNote = canReview ? '点击「AI 试筛」会将复核要求和已隐藏来源的单条公告文本发送到配置的模型，不会通知联系人。' :
          '启用服务器外发并配置 AI 服务后，可对单条公告试筛。';
      }
      result.innerHTML = `<p>检查近期 ${esc(data.scanned)} 条公告，关键词命中 ${esc(data.matched)} 条。${aiNote}</p>${details ? `<ul>${details}</ul>` : ''}`;
    } catch (error) {
      if (seq === previewSeq && dialog.open) result.textContent = error.message;
    }
  }

  async function review(button) {
    if (button.disabled || !config?.outbound_enabled || !config.channels.ai) return;
    const seq = previewSeq;
    const result = button.closest('li').querySelector('.alert-review-result');
    button.disabled = true;
    result.textContent = '正在等待模型判断…';
    try {
      const decision = await api('/api/admin/alerts/review', 'POST', {...rules(), project_id:button.dataset.reviewProject});
      if (seq !== previewSeq || !dialog.open) return;
      const stage = decision.stage === 'keywords' ? '关键词' : 'AI';
      result.textContent = stage + (decision.matched ? '通过' : '排除') + ' · ' + decision.reason;
    } catch (error) {
      if (seq !== previewSeq || !dialog.open) return;
      result.textContent = error.message + '。可点击「AI 试筛」重试。';
      button.disabled = false;
    }
  }

  function payload() {
    const selected = {};
    for (const key of Object.keys(channels)) {
      const target = form.elements[key].value.trim();
      if (target) selected[key] = target;
    }
    const values = {name:form.elements.name.value.trim(), enabled:form.elements.enabled.checked, ...rules(), channels:selected};
    if (!values.name) throw new Error('请填写联系人名称。');
    if (values.enabled) {
      if (!values.include_words.length) throw new Error('启用前请填写至少一个关注词。');
      if (!Object.keys(selected).length) throw new Error('启用前请填写至少一个接收渠道。');
      if (!config.outbound_enabled) throw new Error('服务器外发已关闭。请取消勾选“启用”后保存配置。');
      const required = Object.keys(selected);
      if (values.ai_prompt) required.push('ai');
      const missing = required.filter(key => !config.channels[key]);
      if (missing.length) throw new Error('请先配置以下服务：' + missing.map(key => services[key]).join('、'));
    }
    return values;
  }

  async function persist(method, values, button, successMessage) {
    if (saving || currentAccount?.role !== 'admin') return;
    showFormError();
    const contactPath = '/api/admin/alerts/contacts' + (editing ? '/' + encodeURIComponent(editing.id) : '');
    const path = method === 'DELETE' ? contactPath + '?revision=' + encodeURIComponent(editing.revision) : contactPath;
    saving = true;
    form.inert = true;
    const label = button.textContent;
    button.textContent = '处理中…';
    try {
      await api(path, method, values);
      dialog.close();
      await refresh();
      toast(successMessage);
    } catch (error) {
      if (error.status === 409 || (editing && error.status === 404)) {
        dialog.close();
        config = null;
        element('alertAdd').disabled = true;
        element('alertContacts').replaceChildren();
        await refresh();
        const message = method === 'POST' ? '这次创建请求已处理。请在最新列表中核对联系人。' :
          '联系人配置已被修改或删除。请从刷新后的列表重新打开。';
        toast(message, true);
      } else {
        showFormError(error.message);
      }
    } finally {
      saving = false;
      form.inert = false;
      button.textContent = label;
    }
  }

  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (!validKeywords()) return;
    try {
      const values = payload();
      if (editing) values.revision = editing.revision;
      else values.create_key = createKey;
      await persist(editing ? 'PUT' : 'POST', values, element('alertSave'), '预警联系人配置已保存');
    } catch (error) {
      showFormError(error.message);
    }
  });
  element('alertDelete').addEventListener('click', async event => {
    if (!editing || saving) return;
    if (window.confirm('删除预警联系人「' + editing.name + '」及其规则和记录？已开始处理的通知仍可能送达。')) {
      await persist('DELETE', undefined, event.currentTarget, '已删除预警联系人');
    }
  });

  for (const field of ['include_words', 'exclude_words', 'ai_prompt']) {
    form.elements[field].addEventListener('input', () => {
      form.elements[field].setCustomValidity('');
      previewSeq++;
      element('alertPreviewResults').replaceChildren();
    });
  }
  dialog.addEventListener('cancel', event => { if (saving) event.preventDefault(); });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    previewSeq++;
    form.reset();
    editing = null;
    createKey = null;
    element('alertPreviewResults').replaceChildren();
  });
  element('alertAdd').addEventListener('click', () => open());
  element('alertContacts').addEventListener('click', event => {
    const button = event.target.closest('[data-edit-alert]');
    if (!button) return;
    const contact = config?.contacts.find(row => String(row.id) === button.dataset.editAlert);
    if (contact) open(contact);
  });
  element('alertClose').addEventListener('click', () => dialog.close());
  element('alertCancel').addEventListener('click', () => dialog.close());
  element('alertPreview').addEventListener('click', event => busy(event.currentTarget, preview));
  element('alertPreviewResults').addEventListener('click', event => {
    const button = event.target.closest('[data-review-project]');
    if (button) review(button);
  });
  element('alertRefresh').addEventListener('click', event => busy(event.currentTarget, refresh));
  return {refresh};
})();
