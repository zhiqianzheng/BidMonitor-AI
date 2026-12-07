'use strict';
const $ = (s, root = document) => root.querySelector(s);
const $$ = (s, root = document) => [...root.querySelectorAll(s)];
const esc = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const safeURL = value => { try { const u = new URL(value); return ['https:', 'http:'].includes(u.protocol) ? u.href : ''; } catch { return ''; } };
const prettyTime = value => value ? new Date(value).toLocaleString('zh-CN', {hour12:false}) : '未设置';
const state = {meta:null, page:'search', offset:0, total:0, project:null, tab:'article', searchSeq:0, detailSeq:0, leadSeq:0, running:false};
const selectedNoticeTypes = new Set();
let toastTimer, currentAccount=null, csrfToken='', catalogueLoadedAt=0, sourceDetailsLoading=false;
const sourceDetails=new Map();
function hasSourceAccess() {
  return currentAccount?.role === 'admin' || currentAccount?.source_access === true;
}
function sourceLocked(item) {
  return item.source_locked ?? !hasSourceAccess();
}
function unlockButton(item) {
  if (item.has_original === false) return '<span class="muted">暂无原文链接</span>';
  const label = item.source_access_status === 'pending' ? '查看核款进度' : '解锁本条原文';
  return `<button type="button" class="text-button source-lock" data-source-unlock="${esc(item.project_id || item.id)}">${label}</button>`;
}
function sourceLink(url, text) {
  const href = safeURL(url);
  return href ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(text || url)}</a>` : '暂无原文链接';
}
function toast(message, error = false) {
  const el = $('#toast'); el.textContent = message; el.classList.toggle('error', error); el.hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => el.hidden = true, error ? 8000 : 4000);
}
async function api(path, method = 'GET', body) {
  let response;
  const timeout = method === 'POST' && path === '/api/admin/alerts/review' ? 110000 : 30000;
  for (let attempt = 0; ; attempt++) {
    try {
      response = await fetch(path, {method, signal:AbortSignal.timeout(timeout), headers:{...(body === undefined ? {} : {'Content-Type':'application/json'}), ...(method !== 'GET' ? {'X-CSRF-Token':csrfToken} : {})}, body:body === undefined ? undefined : JSON.stringify(body)});
      break;
    } catch (error) {
      if (method !== 'GET' || attempt >= 1) throw new Error('连接暂时中断，请稍后重试');
      await new Promise(resolve => setTimeout(resolve, 500));
    }
  }
  if (response.status === 401) { location.replace('/login' + location.hash); throw new Error('登录已过期'); }
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = Array.isArray(data.detail) ? data.detail.map(e => `${e.loc.at(-1)}：${e.msg}`).join('；') : data.detail;
    const error = new Error(message || `请求失败（${response.status}），请检查服务后重试`); error.status = response.status; throw error;
  }
  if (method !== 'GET' && path.startsWith('/api/sources') && response.ok) { catalogueLoadedAt=0; sourceDetails.clear(); await loadCatalogue(true); }
  return data;
}
async function busy(button, action) {
  if (button?.disabled) return;
  const label = button?.textContent;
  if (button) { button.disabled = true; button.textContent = '处理中…'; }
  try { await action(); } catch (error) { toast(error.message || '连接失败，请重试', true); }
  finally { if (button?.isConnected) { button.disabled = false; button.textContent = label; } }
}
function selectOptions(element, values, placeholder, selected = element.value) {
  const key = JSON.stringify([placeholder, values]);
  if (element.dataset.optionValues !== key) {
    element.innerHTML = (placeholder === null ? '' : `<option value="">${esc(placeholder)}</option>`) + values.map(v => `<option value="${esc(v)}">${esc(v)}</option>`).join('');
    element.dataset.optionValues = key;
  }
  if ([...element.options].some(o => o.value === selected)) element.value = selected;
}
function matchesSourceIndustry(source, industry = '') {
  if (!industry) return true;
  const wanted = state.meta?.source_industry_sectors?.[industry] || [industry];
  return (source.sectors || []).some(sector => wanted.includes(sector));
}
function industrySourceCandidates() {
  return (state.meta?.source_configs || []).filter(source => matchesSourceIndustry(source, $('#industry').value));
}
function industrySources() {
  return industrySourceCandidates().filter(source => matchesSourceIndustry(source, $('#sourceSector').value));
}
function sourceHasName(source, name) {
  return !name || [source.name, source.search_name, source.id === 'ccgp' ? '中国政府采购网' : ''].includes(name);
}
function updateSourceOptions() {
  if (!state.meta) return;
  const industry = $('#industry').value, sector = $('#sourceSector').value;
  if ($('#activeSourceScope')) $('#activeSourceScope').textContent = industry || sector || '全部行业';
  if (!hasSourceAccess()) {
    selectOptions($('#source'), [], '全部来源', '');
    sourcePicker.sync(false);
    $('#sourceScopeHint').textContent = '';
    return;
  }
  const sources = industrySources();
  const allowed = new Set(sources.flatMap(s => [s.name, s.search_name]).filter(Boolean));
  if (sources.some(s => s.id === 'ccgp')) allowed.add('中国政府采购网');
  const names = (state.meta.sources || []).filter(name => (!industry && !sector) || allowed.has(name) || (industry && name === '手动录入'));
  selectOptions($('#source'), names, (industry || sector) ? '全部相关来源' : '全部来源');
  sourcePicker.sync(true);
  const sites = new Set(sources.map(s => new URL(s.url).hostname.replace(/^www\./,''))).size;
  const eligible = sources.filter(s => s.enabled && sourceHasName(s, $('#source').value));
  $('#sourceScopeHint').textContent = (industry || sector)
    ? `当前行业：${[industry, sector].filter(Boolean).join(' / ')} · 来源已收紧为 ${sites} 个相关网站；搜索、导出与新发起采集使用同一行业范围，包含这些网站发布的各类采购公告。`
    : '当前为全部行业；选择行业后，来源选项、来源列表和新发起采集会同步缩小范围。';
  if (state.running) $('#sourceScopeHint').textContent += ` 后台现有任务：${state.meta.collection.scope_label || '全部行业'}。`;
  $('#collectButton').disabled = state.running || eligible.length === 0;
  $('#collectButton').title = eligible.length ? `采集当前范围内 ${eligible.length} 个已启用来源` : '当前范围内没有可采集的已启用网站';
}
function collectionParams(settings = false) {
  const params = new URLSearchParams();
  if ($('#industry').value) params.set('industry', $('#industry').value);
  if ($('#sourceSector').value) params.set('sector', $('#sourceSector').value);
  if (!settings && $('#source').value) params.set('source', $('#source').value);
  return params;
}

function tag(value, extra = '') { return `<span class="tag ${extra}">${esc(value)}</span>`; }
function typeTag(value) { return tag(value, value === '中标结果' ? 'green' : value === '变更公告' ? 'orange' : value === '采购意向' ? 'purple' : ''); }
function empty(title, description, button = '') { return `<div class="empty"><h3>${esc(title)}</h3><p>${esc(description)}</p>${button}</div>`; }

function updateNoticeTypeSummary() {
  const values = [...selectedNoticeTypes];
  const summary = $('#noticeTypeSummary');
  summary.textContent = values.length ? (values.length <= 2 ? values.join('、') : `已选 ${values.length} 种类型`) : '全部类型';
  summary.title = values.join('、') || '不限公告类型';
}
function renderNoticeTypes(types) {
  const options = $('#noticeTypeOptions');
  if (options.dataset.types !== JSON.stringify(types)) {
    options.innerHTML = types.map(type => `<label><input type="checkbox" value="${esc(type)}"><span>${esc(type)}</span></label>`).join('');
    options.dataset.types = JSON.stringify(types);
  }
  for (const input of $$('input', options)) input.checked = selectedNoticeTypes.has(input.value);
  updateNoticeTypeSummary();
}
function noticeTypesChanged() { updateNoticeTypeSummary(); state.offset = 0; search(); }
$('#noticeTypeOptions').addEventListener('change', e => {
  const input = e.target;
  if (!input.matches('input[type=checkbox]')) return;
  if (input.checked) selectedNoticeTypes.add(input.value); else selectedNoticeTypes.delete(input.value);
  noticeTypesChanged();
});
$('#noticeTypeAll').addEventListener('click', () => {
  for (const type of state.meta?.notice_types || []) selectedNoticeTypes.add(type);
  renderNoticeTypes(state.meta?.notice_types || []); noticeTypesChanged();
});
$('#noticeTypeClear').addEventListener('click', () => {
  selectedNoticeTypes.clear(); renderNoticeTypes(state.meta?.notice_types || []); noticeTypesChanged();
});
document.addEventListener('click', e => { if (!$('#noticeType').contains(e.target)) $('#noticeType').open = false; });
$('#noticeType').addEventListener('keydown', e => {
  if (e.key === 'Escape') { $('#noticeType').open = false; $('#noticeType summary').focus(); }
});

let lastMetaRefresh = 0;
let serviceUptimeTimer;
function syncServiceUptime(seconds) {
  clearInterval(serviceUptimeTimer);
  const label = $('#serviceUptime');
  label.hidden = !Number.isFinite(seconds) || seconds < 0;
  if (label.hidden) return;
  const receivedAt = performance.now();
  const value = $('#serviceUptimeValue');
  function render() {
    const total = Math.floor(seconds + (performance.now() - receivedAt) / 1000);
    const days = Math.floor(total / 86400);
    const hours = Math.floor(total / 3600) % 24;
    const minutes = Math.floor(total / 60) % 60;
    value.textContent = (days ? `${days} 天 ` : '') + `${hours} 小时 ${minutes} 分 ${total % 60} 秒`;
  }
  render();
  serviceUptimeTimer = setInterval(render, 1000);
}
async function refreshMeta() {
  const {uptime_seconds, ...meta} = await api('/api/meta?compact=true&include_sources=false');
  const previousRevision = currentAccount.source_access_revision;
  const grantsChanged = previousRevision !== undefined && meta.source_access_revision !== undefined && meta.source_access_revision !== previousRevision;
  if (meta.source_access_revision !== undefined) currentAccount.source_access_revision = meta.source_access_revision;
  const drafts = grantsChanged ? followDrafts() : null;
  const accessChanged = updateAccess(meta.source_access);
  document.body.dataset.libraryReadOnly = String(!!meta.library_read_only);
  syncServiceUptime(meta.library_read_only ? null : uptime_seconds);
  meta.source_configs = hasSourceAccess() ? state.meta?.source_configs || [] : [];
  lastMetaRefresh = Date.now();
  const unchanged = JSON.stringify(meta) === JSON.stringify(state.meta);
  state.meta = meta; state.running = meta.collection.running;
  if (unchanged && !accessChanged && !grantsChanged) return meta;
  $('#navProjects').textContent = meta.projects; $('#navLeads').textContent = meta.leads;
  const stats = [ ['全库已收录公告', meta.projects, '仅展示招采信息，排除中标成交公告', '▤'], ['当前来源行业', $('#industry').value || $('#sourceSector').value || '全部行业', '网站范围随行业同步收紧', '≡'], ['团队跟进中', meta.leads - ['成交','失标','放弃'].reduce((n,s) => n + (meta.stages[s] || 0),0), '从发现到投标统一管理', '↗'], ['到期未完成', meta.due, '已到下次跟进时间的线索', '◷'] ];
  $('#stats').innerHTML = stats.map(([label,count,foot,symbol],index) => `<div class="stat"><div class="stat-label">${label}</div><span class="stat-symbol">${symbol}</span><div class="stat-number" ${index === 1 ? 'id="activeSourceScope"' : ''}>${esc(count.toLocaleString())}</div><div class="stat-foot">${foot}</div></div>`).join('');
  selectOptions($('#industry'), Object.keys(meta.source_industry_sectors || {}).length ? Object.keys(meta.source_industry_sectors) : meta.industries, '全部行业');
  selectOptions($('#sourceIndustry'), Object.keys(meta.source_industry_sectors || {}), '全部行业', $('#industry').value);
  selectOptions($('#category'), meta.categories, '全部采购类别');
  $('#industryOptions').innerHTML = meta.industries.map(v => `<option value="${esc(v)}"></option>`).join('');
  selectOptions($('#region'), meta.regions, '全部地区'); renderNoticeTypes(meta.notice_types); updateSourceOptions();
  selectOptions($('#leadStage'), meta.stage_options, '全部阶段');
  const owner = $('#leadOwner').value;
  selectOptions($('#leadOwner'), meta.members, '所有负责人');
  if (!$('#leadOwner option[value="__unassigned"]')) $('#leadOwner').insertAdjacentHTML('beforeend','<option value="__unassigned">待分配</option>');
  $('#leadOwner').value = owner;
  selectOptions($('#newNoticeType'), meta.notice_types, null, $('#newNoticeType').value || '招标公告');
  $('#memberList').innerHTML = meta.members.length ? meta.members.map(m => `<span class="member-pill">${esc(m)}</span>`).join('') : '<span class="muted">尚无团队成员。</span>';
  $('#timezoneInfo').textContent = `本机时区：${meta.timezone}。下次跟进时间按本机时间判断，不会自动发送通知。`;
  $('#collectionStatus').textContent = (meta.collection.scope_label && !meta.collection.message.includes('范围：') ? '范围：'+meta.collection.scope_label+'；' : '') + meta.collection.message;
  for (const id of ['collectButton','settingsCollect']) { const el = $('#' + id); el.disabled = meta.collection.running; el.textContent = meta.collection.running ? '正在采集…' : id === 'collectButton' ? '↻ 采集最新公告' : '开始采集'; }
  $('#stopCollect').disabled = !meta.collection.running;
  if (hasSourceAccess()) $('#runList').innerHTML = meta.runs.length ? meta.runs.map(r => `<div class="run-row">${tag({success:'采集完成',error:'采集失败',stopped:'已停止',empty:'窗口内无公告',partial:'部分失败',needs_adapter:'待适配',blocked:'访问受限',interrupted:'上次中断'}[r.status] || r.status, r.status === 'success' ? 'green' : 'orange')}<div>${esc(r.source)}<small>${esc(r.message)}</small></div><span class="muted">${esc(prettyTime(r.created_at))}</span></div>`).join('') : '<div class="notice">暂无采集记录。</div>';
  if (state.page === 'settings') renderSources();
  renderSchedule();
  updateSourceOptions();
  renderStages();
  applyPermissions();
  if (accessChanged || grantsChanged) {
    state.searchSeq++;
    state.leadSeq++;
    $('#projectResults').replaceChildren();
    $('#leadRows').replaceChildren();
    workbenchPersonal.clearResults();
    await route();
    if ($('#projectDialog').open && $('#projectForm').dataset.editing) clearProjectEdit();
    if (drafts && drafts.project === state.project?.id) {
      drafts.fields.forEach(([id, name, value]) => { const field = document.getElementById(id)?.elements.namedItem(name); if (field) field.value = value; });
    }
    if ($('#sourceAccessDialog').open) await checkSourceRequest();
  }
  return meta;
}
function searchParams(paging = true) {
  const params = new URLSearchParams();
  for (const [key,id] of Object.entries({q:'query',scope:'scope',industry:'industry',category:'category',region:'region',source:'source',date_from:'dateFrom',date_to:'dateTo',availability:'availability',refine:'refineQuery',exclude:'excludeQuery'})) if ($('#'+id).value) params.set(key, $('#'+id).value.trim());
  const recentDays = Number($('#recentDays').value);
  if (recentDays > 0) params.set('recent_days', recentDays);
  if (!hasSourceAccess()) params.delete('source');
  if (hasSourceAccess() && $('#sourceSector').value) params.set('source_sector', $('#sourceSector').value);
  for (const type of selectedNoticeTypes) params.append('notice_type', type);
  if ($('#tracked').checked) params.set('tracked','true');
  if (paging) { params.set('offset', state.offset); params.set('limit', searchPageSize); }
  return params;
}
function projectCard(p, favorite) {
  const locked = sourceLocked(p);
  const link = locked ? unlockButton(p) : sourceLink(p.url);
  const direction = p.industry && p.industry !== '待分类' ? tag('项目方向 · ' + p.industry) : '';
  const category = p.category && p.category !== '待分类' ? tag(p.category, 'purple') : '';
  const stage = p.lead_id ? tag('已跟进 · ' + p.stage, 'green') : '';
  return `<article class="project-card">
    <div class="project-main">
      <div class="card-top">${typeTag(p.notice_type)}${direction}${category}${p.region ? tag(p.region) : ''}${stage}</div>
      <button class="project-title" data-open="${esc(p.id)}">${esc(p.title)}</button>
      <div class="project-meta"><span>发布 <b>${esc(p.published_at || '日期待补全')}</b></span><span>${link}</span></div>
    </div>
    <div class="card-actions">${locked ? '' : `<span class="muted">${esc(p.source || '来源待补全')}</span>`}
      ${workbenchPersonal.favoriteButton(p.id, favorite)}
      <button class="button ${p.lead_id ? '' : 'primary'}" ${p.lead_id ? 'data-follow' : 'data-convert'}="${esc(p.id)}">${p.lead_id ? '查看跟进 →' : '＋ 加入线索'}</button>
    </div>
  </article>`;
}

const searchPageSize = 20;
let appliedSearchParams = '';
let memberRequest = 0;

function searchCard(item) {
  const card = projectCard(item);
  if (!(item.record_count > 1)) return card;
  const id = esc(item.id);
  return `<div class="same-title-group" data-representative="${id}">
    ${card}
    <button type="button" class="text-button group-toggle" aria-expanded="false" aria-controls="group-${id}">同名发布记录（${esc(item.record_count)} 条）</button>
    <div class="group-members" id="group-${id}" hidden></div>
  </div>`;
}

async function loadGroupMembers(group, offset) {
  const panel = $('.group-members', group);
  const token = String(++memberRequest);
  panel.dataset.request = token;
  const current = () => panel.isConnected && !panel.hidden && panel.dataset.request === token;
  const params = new URLSearchParams(appliedSearchParams);
  const representative = group.dataset.representative;
  params.set('group_member_of', representative);
  params.set('offset', offset);
  params.set('limit', searchPageSize);
  panel.innerHTML = '<span role="status" class="muted">正在加载同名记录…</span>';
  try {
    const data = await api('/api/projects?' + params);
    if (!current()) return;
    const others = data.items.filter(item => item.id !== representative);
    const memberCards = others.map(item => projectCard(item)).join('');
    let pager = '';
    if (offset || data.has_more) {
      pager = `<div class="pagination"><span>同名记录 · 第 ${Math.floor(offset / searchPageSize) + 1} 页</span><div>
        <button type="button" class="button" data-member-offset="${offset - searchPageSize}" ${offset ? '' : 'disabled'}>上一页</button>
        <button type="button" class="button" data-member-offset="${offset + searchPageSize}" ${data.has_more ? '' : 'disabled'}>下一页</button>
      </div></div>`;
    }
    panel.innerHTML = (memberCards || '<span class="muted">本页没有其他同名记录。</span>') + pager;
    workbenchPersonal.loadFavoriteStatus(panel);
  } catch (error) {
    if (current()) panel.innerHTML = `<div class="error-box">${esc(error.message)} <button type="button" class="text-button" data-member-offset="${offset}">重试</button></div>`;
  }
}

$('#projectResults').addEventListener('click', event => {
  const button = event.target.closest('.group-toggle,[data-member-offset]');
  if (!button) return;
  const group = button.closest('.same-title-group');
  const panel = $('.group-members', group);
  if (button.hasAttribute('data-member-offset')) {
    loadGroupMembers(group, Number(button.dataset.memberOffset));
    return;
  }
  panel.hidden = !panel.hidden;
  button.setAttribute('aria-expanded', String(!panel.hidden));
  if (panel.hidden) panel.replaceChildren();
  else loadGroupMembers(group, 0);
});

async function search(params = searchParams()) {
  const sequence = ++state.searchSeq;
  params.set('offset', state.offset);
  params.set('group_titles', 'true');
  $('#prevPage').disabled = true;
  $('#nextPage').disabled = true;
  $('#projectResults').innerHTML = '<div class="loading">正在查询公告库…</div>';
  try {
    const data = await api('/api/projects?' + params);
    if (sequence !== state.searchSeq) return;
    if (Number.isSafeInteger(data.group_snapshot)) params.set('group_snapshot', data.group_snapshot);
    appliedSearchParams = params.toString();
    state.total = data.total;
    const grouped = typeof data.has_more === 'boolean';
    $('#resultHint').textContent = (params.has('industry') ? `当前仅搜索${params.get('industry')}相关来源 · ` : '') + '按发布日期排序' + (grouped ? ' · 同名发布记录可展开查看' : '');
    $('#resultCount').textContent = `${data.total.toLocaleString()} 条原始记录`;
    if (data.items.length) {
      $('#projectResults').innerHTML = data.items.map(searchCard).join('');
      workbenchPersonal.loadFavoriteStatus($('#projectResults'));
    } else if (state.meta?.projects) {
      $('#projectResults').innerHTML = empty('暂无符合条件的公告', '试试减少筛选条件，或使用更简短的关键词。');
    } else {
      const hint = currentAccount.role === 'admin' && !state.meta?.library_read_only ? '可以采集最新公告，也可以录入已有项目。' : '服务器收录公告后，就可以在这里检索。';
      $('#projectResults').innerHTML = empty('公告库暂无数据', hint);
    }
    $('#pageInfo').textContent = data.total ? `第 ${Math.floor(state.offset / searchPageSize) + 1} 页 · 本页 ${data.items.length} ${grouped ? '组' : '条'}` : '暂无结果';
    $('#prevPage').disabled = state.offset === 0;
    $('#nextPage').disabled = grouped ? !data.has_more : state.offset + searchPageSize >= data.total;
  } catch (error) { if (sequence === state.searchSeq) { $('#projectResults').innerHTML = `<div class="error-box">${esc(error.message)}。可再次点击搜索重试。</div>`; $('#prevPage').disabled = true; $('#nextPage').disabled = true; } }
}
function renderStages() {
  if (!state.meta) return;
  $('#stageSummary').innerHTML = state.meta.stage_options.map(stage => `<button class="stage-chip ${$('#leadStage').value === stage ? 'active' : ''}" data-stage="${esc(stage)}">${esc(stage)}<b>${state.meta.stages[stage] || 0}</b></button>`).join('');
}
function overdue(lead) { return lead.next_followup && new Date(lead.next_followup) <= new Date() && !['成交','失标','放弃'].includes(lead.stage); }
async function loadLeads() {
  const sequence = ++state.leadSeq;
  const params = new URLSearchParams({owner:$('#leadOwner').value, stage:$('#leadStage').value, q:$('#leadQuery').value.trim(), due:$('#dueOnly').checked});
  try {
    const data = await api('/api/leads?' + params);
    if (sequence !== state.leadSeq) return;
    $('#leadCount').textContent = `${data.total} 条`;
    $('#leadRows').innerHTML = data.items.map(l => `<tr><td><button class="project-title" data-follow="${esc(l.project_id)}">${esc(l.title)}</button><small>${sourceLocked(l) ? unlockButton(l) : esc(l.source || '来源待补全')}</small></td><td>${tag(l.stage, ['成交','已投标'].includes(l.stage) ? 'green' : '')}</td><td>${esc(l.owner || '待分配')}</td><td>${tag(l.priority, l.priority === '紧急' ? 'red' : l.priority === '重要' ? 'orange' : '')}</td><td class="${overdue(l) ? 'overdue' : ''}">${l.next_followup ? esc(l.next_followup.replace('T',' ')) : '未安排'}${overdue(l) ? '<small class="overdue">待跟进</small>' : ''}</td><td><button class="text-button" data-follow="${esc(l.project_id)}">跟进 →</button></td></tr>`).join('');
    $('#leadEmpty').innerHTML = data.items.length ? '' : empty('这里还没有待处理的线索', '从公告库加入线索，或调整负责人、阶段和到期筛选。', '<a class="button" href="#search">前往公告库</a>');
    renderStages();
  } catch (error) { if (sequence === state.leadSeq) { $('#leadRows').innerHTML = ''; $('#leadEmpty').innerHTML = `<div class="error-box">${esc(error.message)}</div>`; } }
}
async function route() {
  const hash = location.hash.slice(1);
  if (hash.startsWith('project/')) {
    await openProject(hash.slice(8)); return;
  }
  state.detailSeq++;
  if ($('#detailDialog').open) $('#detailDialog').close();
  const showAlerts = (hash === 'alerts' || hash === 'settings/alerts') && currentAccount?.role === 'admin';
  const previousPage = state.page;
  const valid = ['search','leads','settings'].includes(hash) || workbenchPersonal.isPersonalPage(hash);
  state.page = showAlerts ? 'settings' : valid ? hash : 'search';
  const section = workbenchPersonal.isPersonalPage(state.page) ? 'personal' : state.page;
  $$('.page').forEach(el => el.classList.toggle('active', el.id === 'page-'+section));
  $$('[data-page]').forEach(el => el.classList.toggle('active', el.dataset.page === state.page));
  $('#breadcrumb').textContent = {search:'标讯搜索',subscriptions:'我的订阅',favorites:'我的收藏',leads:'线索跟进',settings:'数据与成员'}[state.page];
  if (workbenchPersonal.isPersonalPage(state.page)) await workbenchPersonal.loadPage({reloadList:true, reset:previousPage !== state.page});
  if (state.page === 'search') await search();
  if (state.page === 'leads') await loadLeads();
  if (state.page === 'settings' && state.meta) {
    if (showAlerts) $('#alertsPanel').scrollIntoView({block:'start'});
    await Promise.all([
      workbenchAlerts.refresh(),
      loadAccounts(),
      loadRequests(),
      loadCatalogue(true).then(() => { if (state.page === 'settings') renderSources(); })
        .catch(error => { $('#sourceList').textContent = error.message; })
    ]);
  }
}
function navigateProject(key, tab = 'article') { state.tab = tab; if (location.hash === '#project/'+key) openProject(key); else location.hash = 'project/'+key; }
async function openProject(key) {
  const sequence = ++state.detailSeq;
  const dialog = $('#detailDialog'); if (!dialog.open) dialog.showModal();
  $('#detailBody').innerHTML = '<div class="loading">正在打开项目…</div>';
  try { const p = await api('/api/projects/'+encodeURIComponent(key)); if (sequence !== state.detailSeq) return; state.project = p; renderDetail(); dialog.scrollTop = 0; }
  catch (error) { if (sequence === state.detailSeq) $('#detailBody').innerHTML = `<div class="error-box">${esc(error.message)}</div>`; }
}

function noticeArticle(project) {
  const fields = [
    ['项目编号', project.project_no], ['采购人', project.purchaser], ['代理机构', project.agency],
    ['地区', project.region], ['项目方向', project.industry], ['采购类别', project.category],
    ['预算', project.budget], ['截止时间', project.deadline],
  ].filter(([, value]) => value && value !== '待分类');
  const facts = fields.map(([label, value]) =>
    `<div class="info-item"><dt>${label}</dt><dd>${esc(value)}</dd></div>`).join('');
  const text = project.content?.trim();
  return `${facts ? `<dl class="info-grid notice-facts">${facts}</dl>` : ''}
    <h3>公告正文</h3>${text ? `<p class="article-content">${esc(text)}</p>` : sourceLocked(project) ? '<p class="muted">解锁后可查看完整标题及原文链接。</p>' : '<p class="muted">暂未收录正文。</p>'}`;
}

function renderDetail() {
  const p = state.project, lead = p.lead, locked = sourceLocked(p);
  const url = locked ? '' : safeURL(p.url);
  const ownerOptions = [''].concat(state.meta?.members || []).map(m => `<option value="${esc(m)}" ${lead?.owner === m ? 'selected' : ''}>${esc(m || '待分配')}</option>`).join('');
  $('#detailBody').innerHTML = `<div class="detail-head"><div class="card-top">${typeTag(p.notice_type)}${lead ? tag(lead.stage,'green') : tag('尚未加入线索池')}</div><h2>${esc(p.title)}</h2><div class="project-meta">${locked ? '' : `<span>来源 <b>${esc(p.source || '待补全')}</b></span>`}<span>发布 <b>${esc(p.published_at || '日期待补全')}</b></span></div><div class="detail-actions">${locked ? unlockButton(p) : url ? `<a class="button" href="${esc(url)}" target="_blank" rel="noopener noreferrer">查看原始公告 ↗</a>` : ''}${lead ? '<button class="button primary" data-tab="follow">进入线索跟进 →</button>' : `<button class="button primary" data-convert="${esc(p.id)}">＋ 加入线索池</button>`}</div></div><div class="detail-tabs"><button data-tab="article" class="${state.tab === 'article' ? 'active' : ''}">公告信息</button><button data-tab="follow" class="${state.tab === 'follow' ? 'active' : ''}">线索跟进${lead ? ' · '+p.notes.filter(n => n.kind === 'note').length : ''}</button></div><section id="detail-article" class="detail-section ${state.tab === 'article' ? 'active' : ''}">${noticeArticle(p)}</section><section id="detail-follow" class="detail-section ${state.tab === 'follow' ? 'active' : ''}">${lead ? `<form id="leadForm"><div class="form-grid"><label>负责人<select name="owner">${ownerOptions}</select></label><label>跟进阶段<select name="stage">${state.meta.stage_options.map(s => `<option ${s === lead.stage ? 'selected' : ''}>${esc(s)}</option>`).join('')}</select></label><label>优先级<select name="priority">${['普通','重要','紧急'].map(s => `<option ${s === lead.priority ? 'selected' : ''}>${s}</option>`).join('')}</select></label><label>下次跟进（本机时间）<input name="next_followup" type="datetime-local" value="${esc(lead.next_followup)}"></label><label>业务联系人<input name="contact_name" maxlength="100" value="${esc(lead.contact_name)}" placeholder="例如：采购项目负责人"></label><label>联系方式<input name="contact_info" maxlength="300" value="${esc(lead.contact_info)}" placeholder="电话、邮箱或其他联系方式"></label></div><div class="form-footer"><span class="muted">负责人可在“数据与成员”中添加。</span><button type="submit" class="button primary">保存跟进信息</button></div></form><div class="notes"><h3>跟进记录</h3><form class="note-form" id="noteForm"><textarea name="body" required maxlength="10000" placeholder="记录沟通结果、客户需求，以及下一步计划…" aria-label="跟进记录内容"></textarea><button class="button" type="submit">＋ 添加记录</button></form><div class="timeline">${p.notes.map(n => `<div class="timeline-item ${n.kind === 'system' ? 'system' : ''}"><small>${esc(prettyTime(n.created_at))} · ${n.kind === 'system' ? '状态记录' : '沟通记录'}</small><p>${esc(n.body)}</p></div>`).join('')}</div></div>` : (state.meta?.library_read_only || currentAccount.role === 'viewer') ? '<p class="muted">本条公告尚无跟进记录。</p>' : empty('将项目加入线索池，开始跟进', '分配负责人、安排下次跟进，并记录每次沟通。', `<button class="button primary" data-convert="${esc(p.id)}">＋ 加入线索池</button>`)}</section>`;
  applyPermissions();
  if (!locked && p.collected_sources?.length > 1) $('.detail-head').insertAdjacentHTML('beforeend', `<p class="muted">收录频道：${p.collected_sources.map(esc).join(' · ')}（相同原文已合并）</p>`);
  $('.detail-actions').insertAdjacentHTML('beforeend', workbenchPersonal.favoriteButton(p.id));
  workbenchPersonal.loadFavoriteStatus($('#detailBody'));
  $('.detail-actions').insertAdjacentHTML('beforeend', '<button id="editProject" class="button library-write-only">补充 / 编辑信息</button>');
  applyPermissions();
}
function chooseTab(tab) { state.tab = tab; $$('.detail-tabs button').forEach(b => b.classList.toggle('active',b.dataset.tab === tab)); $$('.detail-section').forEach(s => s.classList.toggle('active',s.id === 'detail-'+tab)); }
async function refreshLists() { await refreshMeta(); if (state.page === 'leads') await loadLeads(); else if (state.page === 'search') await search(); }
async function convert(key, button) {
  await busy(button, async () => {
    const data = await api('/api/projects/'+key+'/lead','POST',{});
    await refreshLists(); toast(data.created ? '已加入线索池，可设置负责人和下次跟进' : '此项目已在线索池中');
    navigateProject(key,'follow');
  });
}
async function startCollection(button) {
  const settings = button.id === 'settingsCollect';
  const params = collectionParams(settings);
  const body = settings ? {source_ids:filteredSources().map(s => s.id)} : undefined;
  await busy(button, async () => {
    const result = await api('/api/collect?'+params, 'POST', body);
    await refreshMeta(); toast(`已开始采集：${result.scope_label || '全部行业'}，共 ${result.total} 个来源`);
  });
  if (state.running) { $('#collectButton').disabled = true; $('#settingsCollect').disabled = true; }
}

document.addEventListener('click', event => {
  const button = event.target.closest('button'); if (!button) return;
  if (button.hasAttribute('data-source-unlock')) {
    openSourceRequest(button.dataset.sourceUnlock);
    return;
  }
  if (button.dataset.open) navigateProject(button.dataset.open);
  if (button.dataset.follow) navigateProject(button.dataset.follow,'follow');
  if (button.dataset.convert) convert(button.dataset.convert, button);
  if (button.dataset.tab) chooseTab(button.dataset.tab);
  if (button.dataset.stage) { $('#leadStage').value = $('#leadStage').value === button.dataset.stage ? '' : button.dataset.stage; loadLeads(); }
  if (button.id === 'editProject') {
    const form = $('#projectForm'), p = state.project;
    form.reset(); form.dataset.editing = p.id;
    for (const element of form.elements) if (element.name && p[element.name] !== undefined) {
      let value = p[element.name];
      if (element.type === 'date') value = value.slice(0,10);
      if (element.type === 'datetime-local') value = value.replace(' ','T').slice(0,16);
      element.value = value;
    }
    form.elements.url.disabled = true;
    form.elements.source.disabled = sourceLocked(p);
    form.elements.title.disabled = sourceLocked(p);
    if (sourceLocked(p)) {
      form.elements.url.value = '';
      form.elements.source.value = '';
    }
    form.dataset.originalValues = JSON.stringify(Object.fromEntries(new FormData(form)));
    form.dataset.revision = p.edit_revision;
    $('.dialog-heading h2').textContent = '补充 / 编辑项目信息';
    $('#projectDialog').showModal();
  }

});
document.addEventListener('submit', event => {
  if (event.target.id === 'leadForm') {
    event.preventDefault(); const form = event.target, p = state.project;
    const values = {stage:form.elements.stage.value, version:p.lead.version};
    for (const field of form.elements) {
      if (field.name && !field.disabled && field.value !== initialFieldValue(field)) values[field.name] = field.value;
    }
    busy($('button[type=submit]',form), async () => {
      const updated = await api('/api/leads/'+p.lead.id,'PATCH',values);
      if (state.project?.id === p.id) { state.project = updated; renderDetail(); }
      await refreshLists(); toast('跟进信息已保存');
    });
  }
  if (event.target.id === 'noteForm') {
    event.preventDefault(); const form = event.target, p = state.project;
    busy($('button[type=submit]',form), async () => {
      await api('/api/leads/'+p.lead.id+'/notes','POST',Object.fromEntries(new FormData(form)));
      const updated = await api('/api/projects/'+p.id);
      if (state.project?.id === p.id) { state.project.notes = updated.notes; form.reset(); $('.timeline').innerHTML = updated.notes.map(n => `<div class="timeline-item ${n.kind === 'system' ? 'system' : ''}"><small>${esc(prettyTime(n.created_at))} · ${n.kind === 'system' ? '状态记录' : '沟通记录'}</small><p>${esc(n.body)}</p></div>`).join(''); }
      const counter = $('.detail-tabs button[data-tab="follow"]');
      if (state.project?.id === p.id && counter) counter.textContent = '线索跟进 · '+updated.notes.filter(n => n.kind === 'note').length;
      toast('沟通记录已保存');
    });
  }
});
$('#searchForm').addEventListener('submit', e => { e.preventDefault(); state.offset = 0; search(); });
for (const id of ['category','region','source','dateFrom','dateTo','tracked','scope','availability']) $('#'+id).addEventListener('change', () => { state.offset = 0; search(); });
function changeSourceIndustry(value) {
  $('#industry').value = value;
  $('#sourceIndustry').value = value;
  $('#sourceSector').value = ''; sourceLimit = 50; updateSourceOptions(); renderSources(); state.offset = 0; search();
}
$('#industry').addEventListener('change', () => changeSourceIndustry($('#industry').value));
$('#sourceIndustry').addEventListener('change', () => changeSourceIndustry($('#sourceIndustry').value));
$('#source').addEventListener('change', updateSourceOptions);
$('#clearRefine').addEventListener('click', () => { $('#refineQuery').value = ''; state.offset = 0; search(); });
$('#recentDays').addEventListener('change', () => {
  const custom = $('#recentDays').value === 'custom';
  $('#customDates').hidden = !custom;
  if (!custom) { $('#dateFrom').value = ''; $('#dateTo').value = ''; }
  state.offset = 0;
  search();
});
$('#resetSearch').addEventListener('click', () => { $('#searchForm').reset(); $('#customDates').hidden = true; $('#sourceSector').value = ''; updateSourceOptions(); renderSources(); selectedNoticeTypes.clear(); renderNoticeTypes(state.meta?.notice_types || []); $('#noticeType').open = false; state.offset = 0; search(); });
$('#prevPage').addEventListener('click', () => { state.offset = Math.max(0, state.offset - searchPageSize); search(new URLSearchParams(appliedSearchParams)); });
$('#nextPage').addEventListener('click', () => { state.offset += searchPageSize; search(new URLSearchParams(appliedSearchParams)); });
$('#exportButton').addEventListener('click', () => { if (state.total > 10000) toast('当前最多导出前 10000 条，请缩小筛选范围'); location.href = '/api/export?'+searchParams(false); });
$('#collectButton').addEventListener('click', e => startCollection(e.currentTarget));
$('#settingsCollect').addEventListener('click', e => startCollection(e.currentTarget));
$('#stopCollect').addEventListener('click', e => busy(e.currentTarget, async () => { const data = await api('/api/collect/stop','POST'); toast(data.message); }));
$('#refreshLeads').addEventListener('click', e => busy(e.currentTarget, refreshLists));
for (const id of ['leadOwner','leadStage','dueOnly']) $('#'+id).addEventListener('change',loadLeads);
let leadTimer; $('#leadQuery').addEventListener('input', () => { clearTimeout(leadTimer); leadTimer = setTimeout(loadLeads,250); });
$('#memberForm').addEventListener('submit', e => { e.preventDefault(); const form = e.currentTarget; busy($('button',form),async () => { await api('/api/members','POST',Object.fromEntries(new FormData(form))); form.reset(); await refreshMeta(); toast('成员已添加'); }); });
function clearProjectEdit() {
  const form = $('#projectForm');
  $('#projectDialog').close();
  form.reset();
  for (const key of ['editing', 'originalValues', 'revision']) delete form.dataset[key];
  for (const field of ['url', 'source', 'title']) form.elements[field].disabled = false;
}
$('#addProjectButton').addEventListener('click', () => {
  clearProjectEdit();
  $('.dialog-heading h2').textContent = '录入项目';
  $('#projectDialog').showModal();
});
$('#closeProject').addEventListener('click', () => $('#projectDialog').close());
$('#projectForm').addEventListener('submit', e => {
  e.preventDefault();
  const form = e.currentTarget;
  busy($('button[type=submit]', form), async () => {
    const editing = form.dataset.editing;
    const values = Object.fromEntries(new FormData(form));
    if (editing) {
      const original = JSON.parse(form.dataset.originalValues);
      for (const key of Object.keys(values)) {
        if (values[key] === original[key]) delete values[key];
      }
      values.expected_revision = form.dataset.revision;
    }
    const data = await api('/api/projects'+(editing ? '/'+editing : ''), editing ? 'PATCH' : 'POST', values);
    $('#projectDialog').close();
    form.reset();
    await refreshLists();
    toast(data.created ? '项目已录入' : '项目信息已更新');
    navigateProject(data.project.id);
  });
});
function closeDetail() { state.detailSeq++; if ($('#detailDialog').open) $('#detailDialog').close(); location.hash = state.page; }
$('#closeDetail').addEventListener('click',closeDetail);
$('#detailDialog').addEventListener('cancel', e => { e.preventDefault(); closeDetail(); });
$('#copyProjectLink').addEventListener('click', e => busy(e.currentTarget,async () => { await navigator.clipboard.writeText(location.href); toast('工作台链接已复制'); }));
window.addEventListener('hashchange',route);
async function poll() {
  try {
    const wasRunning = state.running;
    if (!state.meta || Date.now() - lastMetaRefresh > 60000) {
      await refreshMeta();
    } else {
      const {uptime_seconds, ...status} = await api('/api/collection/status');
      const grantsChanged = status.source_access_revision !== undefined && status.source_access_revision !== currentAccount.source_access_revision;
      if ((typeof status.source_access === 'boolean' && status.source_access !== hasSourceAccess()) || grantsChanged) {
        await refreshMeta();
        return;
      }
      syncServiceUptime(state.meta.library_read_only ? null : uptime_seconds);
      Object.assign(state.meta, status);
      state.running = status.collection.running;
      $('#collectionStatus').textContent = status.collection.message;
      for (const id of ['collectButton','settingsCollect']) $('#'+id).disabled = state.running;
      $('#collectButton').textContent = state.running ? '正在采集…' : '↻ 采集最新公告';
      $('#stopCollect').disabled = !state.running;
      renderSchedule();
      applyPermissions();
    }
    if (wasRunning && !state.running) {
      await refreshLists();
      if (currentAccount.role === 'admin') toast(state.meta.collection.message, state.meta.collection.failures > 0);
    }
  } catch { syncServiceUptime(null); }
  finally { setTimeout(poll,5000); }
}
workbenchPersonal.bind();
async function verifySessionOnReturn() {
  if (!currentAccount || document.visibilityState !== 'visible') return;
  try {
    const identity = await api('/api/auth/me');
    if (identity.user.id !== currentAccount.id || identity.csrf !== csrfToken) {
      workbenchPersonal.clearResults();
      location.reload();
    }
  } catch { /* The normal session and connectivity handling resumes on the next request. */ }
}
document.addEventListener('visibilitychange', verifySessionOnReturn);
window.addEventListener('pageshow', event => { if (event.persisted) verifySessionOnReturn(); });
(async () => {
  try {
    const identity=await api('/api/auth/me'); currentAccount=identity.user; csrfToken=identity.csrf;
    workbenchPersonal.configure(identity.personal_enabled);
    document.body.dataset.role=currentAccount.role;
    applyPermissions();
    if ($('#accountName')) $('#accountName').textContent=currentAccount.username;
    await refreshMeta(); await route();
    if (state.page !== 'settings') loadCatalogue(false).catch(() => {});
  } catch (error) { toast(error.message,true); $('#projectResults').innerHTML = '<div class="error-box">连接失败，请刷新重试。</div>'; }
  setTimeout(poll,5000);
})();

let sourceLimit = 50, scheduleDirty = false, scheduleInitialized = false;
const sourceLabels = {pending:'尚未验证',running:'正在采集',success:'采集成功',partial:'部分失败',empty:'窗口内无公告',blocked:'访问受限',needs_adapter:'待适配',error:'采集失败',stopped:'已停止',interrupted:'上次中断'};
function renderSchedule() {
  if (state.meta.library_read_only) return;
  const c = state.meta.collection, s = state.meta.schedule;
  if (!scheduleInitialized || !scheduleDirty) {
    $('#scheduleEnabled').checked = s.enabled;
    $('#scheduleContinuous').checked = !!s.continuous;
    $('#scheduleInterval').value = s.interval_minutes;
    $('#schedulePages').value = s.pages_per_source;
    scheduleInitialized = true;
  }
  $('#scheduleStatus').textContent = s.enabled && s.continuous ? `连续采集已启用 · ${c.running ? '正在采集，本轮结束立即继续' : '正在等待可采集来源，自动重试'} · 保留来源冷却。服务需保持运行。` : s.enabled ? `自动更新已启用 · 每 ${s.interval_minutes} 分钟 · ${c.running ? '本轮结束后安排下次更新' : '下次：'+prettyTime(s.next_run)}。服务需保持运行。` : '自动更新已暂停，可随时手动采集。';
  $('#collectionProgress').max = Math.max(1,c.total); $('#collectionProgress').value = c.completed;
}
function filteredSources() {
  const query = $('#sourceQuery').value.trim().toLowerCase(), kind = $('#sourceKind').value;
  const province = $('#sourceProvince').value, health = $('#sourceHealth').value;
  const channel = $('#sourceChannel').value, sector = $('#sourceSector').value;
  const problems = s => ['error','blocked','needs_adapter','partial','interrupted'].includes(s.status);
  return industrySources().filter(s => (!sector || (s.sectors || []).includes(sector))
    && (!query || s.name.toLowerCase().includes(query)) && (!kind || s.kind === kind)
    && (!province || s.province === province)
    && (!channel || ({direct:'省站直采',national:'全国平台汇聚',website:'网站直采',enterprise:'企业直采',central:'国家主网直采'})[channel] === s.channel)
    && (!health || (health === 'data' && s.stored_count > 0) || (health === 'problem' && problems(s))
      || (health === 'pending' && s.status === 'pending') || (health === 'disabled' && !s.enabled)
      || (health === 'empty' && s.stored_count === 0) || (health === 'backfill' && s.coverage === 'backfill')));
}
function renderSources() {
  if (!hasSourceAccess() || !state.meta) return;
  $('#sourceIndustry').value = $('#industry').value;
  const baseSources = [...industrySourceCandidates()].sort((a,b) => Number(b.channel === '省站直采') - Number(a.channel === '省站直采') || a.province.localeCompare(b.province,'zh-CN'));
  selectOptions($('#sourceProvince'), [...new Set(baseSources.map(s => s.province))], '全部地区');
  const sectors = [...new Set([...($('#industry').value ? (state.meta.source_industry_sectors?.[$('#industry').value] || [$('#industry').value]) : (state.meta.source_sectors || [])), ...baseSources.flatMap(s => s.sectors || ['其他行业'])])].sort((a,b) => a.localeCompare(b,'zh-CN'));
  selectOptions($('#sourceSector'), sectors, '全部细分行业');
  const sources = baseSources.filter(s => matchesSourceIndustry(s, $('#sourceSector').value));
  $('#sourceCoverage').innerHTML = `<table class="coverage-table"><thead><tr><th>采购主体行业（辅助）</th><th>登记入口</th><th>已采到公告</th><th>待适配</th><th>受限停用</th></tr></thead><tbody>${sectors.map(sector => { const group = sources.filter(s => (s.sectors || ['其他行业']).includes(sector)); return `<tr><td>${esc(sector)}</td><td>${new Set(group.map(s => new URL(s.url).hostname.replace(/^www\./,''))).size}</td><td>${group.filter(s => s.stored_count > 0).length}</td><td>${group.filter(s => s.status === 'needs_adapter').length}</td><td>${group.filter(s => s.status === 'blocked').length}</td></tr>`; }).join('')}</tbody></table>`;
  const problems = s => ['error','blocked','needs_adapter','partial','interrupted'].includes(s.status);
  const websites = new Set(sources.map(s => { try { return new URL(s.url).hostname.replace(/^www\./,''); } catch { return ''; } }).filter(Boolean));
  const stats = [['独立网站',websites.size,'按域名去重，不以频道重复计数'],['采集频道',sources.length,'同一网站可有直采与汇聚频道'],['已有采集数据',sources.filter(s => s.stored_count > 0).length,'实际入库的频道数量'],['启用采集',sources.filter(s => s.enabled).length,'未验证、失败及停用状态单独标注']];
  $('#sourceStats').innerHTML = stats.map(([label,count,hint]) => `<div class="stat"><div class="stat-label">${label}</div><div class="stat-number">${count}</div><div class="stat-foot">${hint}</div></div>`).join('');
  const rows = filteredSources();
  const enabled = rows.filter(s => s.enabled);
  $('#sourceListScope').textContent = `当前行业：${$('#industry').value || '全部行业'}${$('#sourceSector').value ? ' / '+$('#sourceSector').value : ''} · 当前筛选 ${rows.length} 个来源，${enabled.length} 个已启用。` + (state.meta.library_read_only ? '' : '开始采集仅处理当前范围。');
  $('#settingsCollect').disabled = state.running || !enabled.length;
  $('#provincialCollect').disabled = state.running || !enabled.some(s => s.channel === '省站直采');
  $('#sourceCount').textContent = `匹配 ${rows.length} 个来源 · 显示 ${Math.min(sourceLimit,rows.length)} 个`;
  $('#moreSources').hidden = sourceLimit >= rows.length;
  $('#sourceList').innerHTML = rows.length ? rows.slice(0,sourceLimit).map(s => ({...s,...(sourceDetails.get(s.id)?.data || {})})).map(s => `<article class="source-row"><div class="source-main"><div class="source-heading"><h3>${esc(s.name)}</h3>${tag(sourceLabels[s.status] || s.status, ['success','empty'].includes(s.status) ? 'green' : problems(s) ? 'orange' : '')}</div><div class="source-meta">${esc(s.province)} · ${esc(s.kind)} · ${esc(s.channel)} · ${esc((s.sectors || []).join(' / '))} · 已收录 ${s.stored_count} 条</div><p>${esc(s.scope)}</p>${s.coverage ? tag(({backfill:'有待续采的历史页',limited:'覆盖有限，请结合原站核对',window:'已检查查询窗口'})[s.coverage] || s.coverage, s.coverage === 'window' ? '' : 'orange') : ''}<div class="source-message">${esc(s.message || '尚未执行采集，不能确认可用')}</div><small>最近尝试：${esc(prettyTime(s.last_attempt))}　最近有数据：${esc(prettyTime(s.last_success))}${s.retry_at ? '　自动重试不早于：'+esc(prettyTime(s.retry_at)) : ''}</small><div class="source-links"><a href="${esc(safeURL(s.url))}" target="_blank" rel="noopener noreferrer">平台原站 ↗</a>${s.evidence_url ? `<a href="${esc(safeURL(s.evidence_url))}" target="_blank" rel="noopener noreferrer">目录依据 ↗</a>` : ''}${s.feed_url ? `<a href="${esc(safeURL(s.feed_url))}" target="_blank" rel="noopener noreferrer">汇聚入口 ↗</a>` : ''}</div></div><div class="source-actions admin-only library-write-only"><button class="button" data-source-toggle="${esc(s.id)}" data-enabled="${s.enabled}">${s.enabled ? '停用来源' : '启用来源'}</button><button class="button" data-source-collect="${esc(s.id)}" ${state.running ? 'disabled' : ''}>单独采集</button></div></article>`).join('') : empty('没有匹配的数据源','调整名称、地区或状态筛选。');
  hydrateSourceDetails(rows.slice(0,sourceLimit));
  applyPermissions();
}
async function hydrateSourceDetails(rows) {
  if (!hasSourceAccess() || sourceDetailsLoading || state.page!=='settings') return;
  const missing=rows.filter(s=>!sourceDetails.has(s.id) || Date.now()-sourceDetails.get(s.id).at>30000).slice(0,100);
  if (!missing.length) return;
  sourceDetailsLoading=true;
  try {
    const params=new URLSearchParams(); missing.forEach(s=>params.append('ids',s.id));
    const data=await api('/api/sources/details?'+params);
    if (!hasSourceAccess()) return;
    data.items.forEach(s=>sourceDetails.set(s.id,{data:s,at:Date.now()}));
    sourceDetailsLoading=false;
    if (state.page==='settings') renderSources();
  } catch (error) { toast('来源详情暂时无法加载，请稍后重试',true); }
  finally { sourceDetailsLoading=false; }
}
async function loadCatalogue(full=false) {
  if (!hasSourceAccess() || !state.meta) return;
  if (!full && catalogueLoadedAt && Date.now()-catalogueLoadedAt<60000) return;
  const data=await api('/api/sources?summary=true');
  if (!hasSourceAccess()) return;
  state.meta.source_configs=data.items; catalogueLoadedAt=Date.now();
  updateSourceOptions(); applyPermissions();
}
function updateAccess(allowed) {
  if (typeof allowed !== 'boolean' || allowed === hasSourceAccess()) return false;
  currentAccount.source_access = allowed;
  state.searchSeq++;
  state.leadSeq++;
  state.detailSeq++;
  state.project = null;
  catalogueLoadedAt = 0;
  sourceDetails.clear();
  if (state.meta) state.meta.source_configs = [];
  for (const id of ['projectResults','leadRows','detailBody','sourceList','sourceStats','sourceCoverage','runList']) {
    $('#' + id).replaceChildren();
  }
  $('#source').value = '';
  $('#sourceSector').value = '';
  if ($('#projectDialog').open && $('#projectForm').dataset.editing && !allowed) clearProjectEdit();
  applyPermissions();
  return true;
}
function initialFieldValue(field) {
  if (field.tagName === 'SELECT') return [...field.options].find(o => o.defaultSelected)?.value ?? field.options[0]?.value;
  return field.defaultValue;
}
function followDrafts() {
  if (!$('#detailDialog').open || !state.project) return null;
  const fields = [];
  for (const id of ['leadForm', 'noteForm']) {
    for (const field of document.getElementById(id)?.elements || []) {
      if (!field.name || field.disabled) continue;
      if (field.value !== initialFieldValue(field)) fields.push([id, field.name, field.value]);
    }
  }
  return {project:state.project.id, fields};
}
function applyPermissions() {
  if (!currentAccount) return;
  const admin=currentAccount.role==='admin';
  document.body.dataset.sourceAccess = hasSourceAccess() ? 'unlocked' : 'locked';
  $('#searchSourceHelp').textContent = hasSourceAccess() ? '公告详情以原站信息为准' : '当前显示采购摘要，完整标题与原文按条解锁';
  for (const id of ['collectButton','settingsCollect','provincialCollect','stopCollect','scheduleEnabled','scheduleContinuous','scheduleInterval','schedulePages']) {
    const node=$('#'+id); if (node && !admin) node.disabled=true;
  }
  for (const selector of ['#scheduleForm button','#sourceImportForm button','#memberForm button','[data-source-toggle]','[data-source-collect]']) {
    $$(selector).forEach(node => { if (!admin) node.disabled=true; });
  }
  if (currentAccount.role==='viewer' || state.meta?.library_read_only) {
    $$('#leadForm input,#leadForm select,#leadForm button,#noteForm input,#noteForm textarea,#noteForm button').forEach(node => node.disabled=true);
  }
}
async function loadAccounts() {
  if (currentAccount?.role!=='admin') return;
  const data=await api('/api/admin/users');
  $('#userList').innerHTML = data.items.map(u => {
    const admin = u.role === 'admin';
    const role = {admin:'管理员', member:'成员', viewer:'只读'}[u.role];
    const access = admin ? '管理员可查看原文' : '按公告解锁';
    return `<div class="account-row"><span>${esc(u.username)} · ${esc(role)} · ${u.active?'启用':'停用'}</span>
      <div class="account-controls"><span class="account-access">${access}</span>
      <button class="button" data-user-id="${esc(u.id)}" data-user-role="${esc(u.role)}" data-user-active="${!!u.active}">${u.active?'停用':'启用'}</button></div></div>`;
  }).join('');
  if (state.meta?.library_read_only) return;
  const health=await api('/api/admin/health');
  $('#adminHealth').textContent=`磁盘剩余 ${(health.disk_free_bytes/1024**3).toFixed(1)} GB · 运行期间服务错误 ${health.requests.errors} 次 · 连续采集 ${health.schedule.enabled&&health.schedule.continuous?'开启':'未开启'} · 稳定性观察 ${health.observation?.observed_hours||0}/72 小时（${health.observation?.status==='passed'?'通过':health.observation?.status==='attention'?'需处理':health.observation?.status==='pending'?'待开始':'观察中'}）`;
}
$('#userForm').addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;busy($('button',form),async()=>{await api('/api/admin/users','POST',Object.fromEntries(new FormData(form)));form.reset();await loadAccounts();toast('账号已创建，请通过可信渠道交付初始密码');});});
$('#userList').addEventListener('click',e=>{const b=e.target.closest('[data-user-id]');if(b)busy(b,async()=>{await api('/api/admin/users/'+b.dataset.userId,'PATCH',{active:b.dataset.userActive!=='true',role:b.dataset.userRole});await loadAccounts();});});
const requestStates = {pending:'待核款', approved:'已开通', revoked:'已收回'};
const requestPageSize = 20;
let requestOffset = 0, requestListSequence = 0;
async function loadRequests() {
  if (currentAccount?.role !== 'admin') return;
  const sequence = ++requestListSequence;
  const status = $('#requestFilter').value;
  const params = new URLSearchParams({status, limit:requestPageSize, offset:requestOffset});
  try {
    const {items, total} = await api('/api/admin/source-requests?' + params);
    if (sequence !== requestListSequence) return;
    if (!items.length && requestOffset > 0) {
      requestOffset = Math.max(0, requestOffset - requestPageSize);
      return loadRequests();
    }
    $('#sourceRequests').innerHTML = items.map(row => {
      const next = status === 'pending' ? 'approved' : 'revoked';
      const label = status === 'pending' ? '确认收款并解锁本条' : '收回本条权限';
      const action = status === 'revoked' ? '' : `<button type="button" class="button" data-request-id="${esc(row.id)}" data-request-status="${next}">${label}</button>`;
      return `<div class="account-row"><div class="request-info"><strong>${esc(row.title)}</strong>
        <small>${esc(row.username)} · 申请号 ${esc(row.id)}</small></div>${action}</div>`;
    }).join('') || `<p class="muted">暂无${requestStates[status]}的申请。</p>`;
    $('#requestPager').hidden = total <= requestPageSize;
    $('#requestPage').textContent = `共 ${total} 条 · 第 ${Math.floor(requestOffset / requestPageSize) + 1} 页`;
    $('#prevRequests').disabled = !requestOffset;
    $('#nextRequests').disabled = requestOffset + requestPageSize >= total;
  } catch (error) {
    if (sequence === requestListSequence) {
      $('#sourceRequests').textContent = error.message;
      $('#requestPager').hidden = true;
    }
  }
}
$('#requestFilter').addEventListener('change', () => { requestOffset = 0; loadRequests(); });
$('#refreshRequests').addEventListener('click', e => busy(e.currentTarget, loadRequests));
$('#prevRequests').addEventListener('click', () => { requestOffset = Math.max(0, requestOffset - requestPageSize); loadRequests(); });
$('#nextRequests').addEventListener('click', () => { requestOffset += requestPageSize; loadRequests(); });
$('#sourceRequests').addEventListener('click', e => {
  const button = e.target.closest('[data-request-id]');
  if (!button) return;
  const id = button.dataset.requestId, status = button.dataset.requestStatus;
  const question = status === 'approved' ? `确认已核实申请 ${id} 的收款，并为这个账号解锁本条公告？` : `收回申请 ${id} 的本条公告原文权限？`;
  if (!window.confirm(question)) return;
  busy(button, async () => {
    await api('/api/admin/source-requests/' + encodeURIComponent(id), 'PUT', {status});
    await loadRequests();
    toast(status === 'approved' ? '已为该账号解锁本条公告' : '本条公告原文权限已收回');
  });
});

const requestReferences = new Map();
let sourceRequestSequence = 0;
function renderSourceRequest(project) {
  const status = project.source_access_status || (sourceLocked(project) ? 'locked' : 'approved');
  const reference = project.source_request_id || requestReferences.get(project.id);
  const description = {
    locked:'提交申请后，请联系创建账号的管理员办理付款。核款通过后即可查看这条公告的完整标题、来源和原文。',
    pending:`申请已提交。请用账号「${currentAccount.username}」和管理员核对付款。`,
    approved:'本条公告原文已开通。',
    revoked:'管理员已收回本条公告的原文权限。需要再次查看时，可重新申请。'
  };
  $('#unlockProjectTitle').textContent = project.title;
  $('#unlockInstructions').textContent = description[status];
  $('#unlockStatus').textContent = status === 'pending' && reference ? `申请号　${reference}` : '';
  $('#requestSourceAccess').hidden = status !== 'locked' && status !== 'revoked';
  $('#requestSourceAccess').textContent = status === 'revoked' ? '重新申请本条原文' : '提交本条解锁申请';
  $('#refreshSourceAccess').hidden = status !== 'pending';
  const link = $('#unlockedOriginal');
  link.removeAttribute('href');
  const url = status === 'approved' && safeURL(project.url);
  link.hidden = !url;
  if (url) link.href = url;
  if (status === 'approved' && !url) $('#unlockStatus').textContent = '这条公告尚未收录原文链接。';
}
async function checkSourceRequest() {
  const dialog = $('#sourceAccessDialog');
  const sequence = ++sourceRequestSequence;
  try {
    const id = dialog.dataset.project;
    const project = await api('/api/projects/' + encodeURIComponent(id));
    if (!dialog.open || sequence !== sourceRequestSequence) return;
    if (project.source_access_status === 'pending' && !project.source_request_id) {
      const claim = await api('/api/auth/source-requests/' + encodeURIComponent(id));
      if (claim?.id) requestReferences.set(id, claim.id);
    }
    if (!dialog.open || sequence !== sourceRequestSequence) return;
    renderSourceRequest(project);
    return project;
  } catch (error) {
    if (dialog.open && sequence === sourceRequestSequence) {
      $('#unlockStatus').textContent = error.message;
      $('#refreshSourceAccess').hidden = false;
    }
  }
}
function openSourceRequest(id) {
  const dialog = $('#sourceAccessDialog');
  dialog.dataset.project = id;
  $('#unlockProjectTitle').textContent = '';
  $('#unlockInstructions').textContent = '';
  $('#unlockStatus').textContent = '正在查询开通状态…';
  $('#unlockedOriginal').removeAttribute('href');
  for (const selector of ['#unlockedOriginal','#requestSourceAccess','#refreshSourceAccess']) $(selector).hidden = true;
  dialog.showModal();
  checkSourceRequest();
}
$('#closeSourceAccess').addEventListener('click', () => $('#sourceAccessDialog').close());
$('#requestSourceAccess').addEventListener('click', e => busy(e.currentTarget, async () => {
  const dialog = $('#sourceAccessDialog');
  const project = dialog.dataset.project;
  try {
    const result = await api('/api/auth/source-requests', 'POST', {project_id:project});
    requestReferences.set(project, result.id);
    if (dialog.open && dialog.dataset.project === project) await checkSourceRequest();
  } catch (error) {
    if (dialog.open && dialog.dataset.project === project) $('#unlockStatus').textContent = error.message;
  }
}));
$('#refreshSourceAccess').addEventListener('click', e => busy(e.currentTarget, async () => {
  const project = await checkSourceRequest();
  if (project && !sourceLocked(project)) await refreshMeta();
}));
$('#accountButton')?.addEventListener('click',()=>$('#accountDialog').showModal());
$('#closeAccount').addEventListener('click',()=>$('#accountDialog').close());
$('#logoutButton')?.addEventListener('click',e=>busy(e.currentTarget,async()=>{await api('/api/auth/logout','POST',{});location.replace('/login');}));
$('#passwordForm').addEventListener('submit',e=>{e.preventDefault();const form=e.currentTarget;busy($('button',form),async()=>{await api('/api/auth/password','POST',Object.fromEntries(new FormData(form)));form.reset();location.replace('/login');});});
for (const id of ['sourceKind','sourceProvince','sourceHealth','sourceChannel']) $('#'+id).addEventListener('change', () => { sourceLimit=50; renderSources(); });
$('#sourceSector').addEventListener('change', () => { sourceLimit=50; updateSourceOptions(); renderSources(); state.offset=0; search(); });
$('#sourceQuery').addEventListener('input', () => { sourceLimit=50; renderSources(); });
$('#moreSources').addEventListener('click', () => { sourceLimit+=50; renderSources(); });
$('#scheduleForm').addEventListener('input', () => { scheduleDirty = true; });
$('#scheduleForm').addEventListener('submit', e => { e.preventDefault(); busy($('button',e.currentTarget), async () => {
  const body = {enabled:$('#scheduleEnabled').checked,continuous:$('#scheduleContinuous').checked,interval_minutes:Number($('#scheduleInterval').value),pages_per_source:Number($('#schedulePages').value)};
  await api('/api/schedule','PUT',body); scheduleDirty=false; await refreshMeta(); toast('自动更新计划已保存，重启后继续生效');
}); });
$('#sourceList').addEventListener('click', e => {
  const toggle = e.target.closest('[data-source-toggle]'), collect = e.target.closest('[data-source-collect]');
  if (toggle) busy(toggle,async () => { await api('/api/sources/'+toggle.dataset.sourceToggle,'PATCH',{enabled:toggle.dataset.enabled !== 'true'}); await refreshMeta(); toast('来源设置已保存'); });
  if (collect) busy(collect,async () => { await api('/api/sources/'+collect.dataset.sourceCollect+'/collect?'+collectionParams(true),'POST'); await refreshMeta(); toast('已开始单独采集'); });
});
$('#provincialCollect').addEventListener('click', async e => {
  const button = e.currentTarget;
  await busy(button, async () => { await api('/api/collect/provincial?'+collectionParams(true),'POST',{source_ids:filteredSources().map(s => s.id)}); await refreshMeta(); toast('已开始省站直采，未完成的补采页会继续推进'); });
  renderSources();
});

$('#sourceImportForm').addEventListener('submit', event => {
  event.preventDefault();
  const form = event.currentTarget;
  busy($('button[type=submit]', form), async () => {
    const file = $('#sourceImportFile').files[0];
    if (file && file.size > 2000000) throw new Error('CSV 文件不能超过 2 MB，请分批导入');
    const csv = file ? await file.text() : $('#sourceImportCSV').value;
    if (!csv.trim()) throw new Error('请选择 CSV 文件或粘贴来源 CSV');
    const result = await api('/api/sources/import', 'POST', {csv});
    $('#sourceImportStatus').textContent = `新增 ${result.added} 个来源，跳过 ${result.duplicates} 个重复地址；共 ${result.total} 个频道。新增来源尚待采集验证。`;
    form.reset();
    await refreshMeta();
    toast(`已导入 ${result.added} 个来源，可点击“开始采集”验证`);
  });
});
