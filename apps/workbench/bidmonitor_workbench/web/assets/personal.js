'use strict';

const workbenchPersonal = (() => {
  const base = '/api/personal/';
  const pageSize = 20;
  const el = id => document.getElementById(id);
  let enabled = false;
  let subscriptions = [];
  let selectedId = '';
  let newOnly = true;
  let offset = 0;
  let snapshot = null;
  let newTotal = 0;
  let listSequence = 0;
  let mutationRevision = 0;
  const toggling = new Set();

  function isPersonalPage(page) {
    return enabled && (page === 'subscriptions' || page === 'favorites');
  }

  function configure(value) {
    enabled = value === true;
    document.body.dataset.personalEnabled = String(enabled);
  }

  function clearResults() {
    listSequence++;
    mutationRevision++;
    el('personalResults').replaceChildren();
    el('personalPager').hidden = true;
    el('subscriptionToolbar').hidden = true;
    el('subscriptionControls').hidden = true;
    el('subscriptionSelect').replaceChildren();
    el('subscriptionCriteria').textContent = '';
    subscriptions = [];
    snapshot = null;
  }

  function filtersForSaving() {
    const params = searchParams(false);
    const filters = Object.fromEntries(params);
    filters.notice_type = params.getAll('notice_type');
    filters.tracked = params.get('tracked') === 'true';
    filters.recent_days = Number(params.get('recent_days') || 0);
    return filters;
  }

  function describe(f) {
    const parts = [f.q, f.region, f.category, f.industry, ...(f.notice_type || [])];
    if (f.source_sector) parts.push(f.source_sector);
    if (hasSourceAccess() && f.source) parts.push(f.source);
    if (f.refine) parts.push('结果内含 ' + f.refine);
    if (f.exclude) parts.push('排除 ' + f.exclude);
    if (f.recent_days) parts.push(f.recent_days === 1 ? '今天' : '近 ' + f.recent_days + ' 天');
    if (f.date_from || f.date_to) parts.push((f.date_from || '不限') + ' 至 ' + (f.date_to || '不限'));
    if (f.tracked) parts.push('已加入线索池');
    return parts.filter(Boolean).join(' · ') || '全部招采公告';
  }

  async function saveSearch() {
    if (!el('searchForm').reportValidity()) return;
    const filters = filtersForSaving();
    const nameInput = el('subscriptionName');
    const name = nameInput.value.trim() || describe(filters).slice(0, 80);
    const saved = await api(base + 'subscriptions', 'POST', {name, filters});
    selectedId = String(saved.id);
    resetPaging();
    newOnly = true;
    nameInput.value = '';
    toast('已保存，可在“我的订阅”查看匹配的新公告');
  }

  function favoriteButton(id, saved) {
    if (!enabled) return '';
    const known = typeof saved === 'boolean';
    const attr = known ? 'aria-pressed="' + saved + '"' : 'disabled';
    return '<button type="button" class="button favorite-toggle" data-favorite="' + esc(id) + '" ' + attr + '>'
      + (saved ? '★ 已收藏' : '☆ 收藏') + '</button>';
  }

  function setFavoriteButton(button, saved) {
    button.disabled = false;
    button.setAttribute('aria-pressed', String(saved));
    button.textContent = saved ? '★ 已收藏' : '☆ 收藏';
    button.title = saved ? '从我的收藏移除' : '加入我的收藏';
  }

  async function loadFavoriteStatus(container) {
    if (!enabled) return;
    const buttons = $$('[data-favorite]:not([aria-pressed])', container);
    if (!buttons.length) return;
    const revision = mutationRevision;
    const params = new URLSearchParams();
    for (const id of new Set(buttons.map(b => b.dataset.favorite))) params.append('ids', id);
    try {
      const {ids} = await api(base + 'favorites/status?' + params);
      if (revision !== mutationRevision) {
        if (buttons.some(b => b.isConnected && !b.hasAttribute('aria-pressed'))) await loadFavoriteStatus(container);
        return;
      }
      const saved = new Set(ids);
      for (const b of buttons) if (b.isConnected) setFavoriteButton(b, saved.has(b.dataset.favorite));
    } catch {
      for (const b of buttons) {
        if (!b.isConnected) continue;
        b.disabled = false;
        b.textContent = '重试收藏状态';
      }
    }
  }

  async function toggleFavorite(button) {
    const id = button.dataset.favorite;
    if (toggling.has(id)) return;
    if (!button.hasAttribute('aria-pressed')) {
      await loadFavoriteStatus(button.parentElement);
      return;
    }
    const save = button.getAttribute('aria-pressed') !== 'true';
    toggling.add(id);
    button.disabled = true;
    try {
      await api(base + 'favorites/' + encodeURIComponent(id), save ? 'PUT' : 'DELETE');
      mutationRevision++;
      for (const node of $$('[data-favorite]')) if (node.dataset.favorite === id) setFavoriteButton(node, save);
      if (!save && state.page === 'favorites') await loadPage();
      toast(save ? '已加入我的收藏' : '已取消收藏');
    } catch (error) {
      toast(error.message, true);
    } finally {
      toggling.delete(id);
      if (button.isConnected) button.disabled = false;
    }
  }

  function resetPaging() {
    offset = 0;
    snapshot = null;
  }

  function subscriptionPath() {
    return base + 'subscriptions/' + encodeURIComponent(selectedId);
  }

  function updateSelector() {
    const active = subscriptions.find(s => String(s.id) === selectedId) || subscriptions[0];
    if (!active) selectedId = '';
    else if (String(active.id) !== selectedId) {
      selectedId = String(active.id);
      resetPaging();
    }
    const select = el('subscriptionSelect');
    select.replaceChildren(...subscriptions.map(s => new Option(s.name, s.id)));
    select.value = selectedId;
    el('subscriptionCriteria').textContent = active ? describe(active.filters) : '';
    el('subscriptionControls').hidden = !active;
  }

  async function loadPage({reloadList = false, reset = false} = {}) {
    const page = state.page;
    if (!isPersonalPage(page)) return;
    if (reset) resetPaging();
    const seq = ++listSequence;
    const current = () => seq === listSequence && page === state.page;
    const inSubscriptions = page === 'subscriptions';
    el('personalTitle').textContent = inSubscriptions ? '我的订阅' : '我的收藏';
    el('personalIntro').textContent = inSubscriptions ? '查看保存搜索后新收录的匹配公告，也可切换到全部匹配。' : '收藏仅自己可见，公告原文按现有权限查看。';
    const list = el('personalResults');
    list.innerHTML = '<div class="loading">正在读取…</div>';
    el('personalPager').hidden = true;
    el('markSubscriptionRead').hidden = true;
    if (!inSubscriptions || reloadList) {
      el('subscriptionControls').hidden = true;
      el('subscriptionToolbar').hidden = true;
    }
    try {
      if (inSubscriptions && (reloadList || !subscriptions.length)) {
        const data = await api(base + 'subscriptions');
        if (!current()) return;
        subscriptions = data.items;
        updateSelector();
      }
      if (inSubscriptions && !selectedId) {
        list.innerHTML = empty('尚未保存订阅', '在标讯搜索中选择地区、关键词等条件，再点“订阅这次搜索”。', '<a class="button" href="#search">去搜索</a>');
        return;
      }
      if (inSubscriptions && subscriptions.some(s => String(s.id) === selectedId && s.restricted)) {
        el('subscriptionToolbar').hidden = true;
        list.innerHTML = empty('该订阅包含受限筛选条件', '可以删除此订阅，或用当前账号可用的条件重新保存。');
        return;
      }
      const params = new URLSearchParams({limit:pageSize, offset});
      let path = base + 'favorites';
      if (inSubscriptions) {
        path = subscriptionPath() + '/projects';
        params.set('new_only', newOnly);
        if (snapshot !== null) params.set('snapshot', snapshot);
        el('showNew').setAttribute('aria-pressed', String(newOnly));
        el('showAll').setAttribute('aria-pressed', String(!newOnly));
        el('subscriptionToolbar').hidden = false;
      }
      const data = await api(path + '?' + params);
      if (!current()) return;
      if (inSubscriptions) snapshot = data.snapshot;
      if (!data.items.length && offset > 0) {
        offset = Math.max(0, (Math.ceil(data.total / pageSize) - 1) * pageSize);
        return loadPage();
      }
      newTotal = inSubscriptions && newOnly ? data.total : 0;
      el('markSubscriptionRead').hidden = !newTotal;
      if (data.items.length) {
        list.innerHTML = data.items.map(item => projectCard(item, inSubscriptions ? undefined : true)).join('');
        if (inSubscriptions) loadFavoriteStatus(list);
      } else if (!inSubscriptions) {
        list.innerHTML = empty('暂无收藏', '在感兴趣的公告上点“收藏”，即可在这里再次打开。', '<a class="button" href="#search">去搜索</a>');
      } else {
        list.innerHTML = newOnly ? empty('暂无未读新增', '选择“全部匹配”可查看这些条件下已收录的公告。') : empty('暂无匹配公告', '后来收录的公告符合这些条件时，会出现在这里。');
      }
      el('personalPager').hidden = !data.total;
      el('personalCount').textContent = '共 ' + data.total.toLocaleString() + ' 条 · 第 ' + (Math.floor(offset / pageSize) + 1) + ' / ' + Math.ceil(data.total / pageSize) + ' 页';
      el('prevPersonal').disabled = !offset;
      el('nextPersonal').disabled = offset + pageSize >= data.total;
    } catch (error) {
      if (current()) list.innerHTML = '<div class="error-box">' + esc(error.message) + '。可点“刷新”重试。</div>';
    }
  }

  function bind() {
    el('saveSubscription').addEventListener('click', e => busy(e.currentTarget, saveSearch));
    document.addEventListener('click', e => {
      const button = e.target.closest('[data-favorite]');
      if (button && enabled) toggleFavorite(button);
    });
    el('subscriptionSelect').addEventListener('change', e => {
      selectedId = e.target.value;
      newOnly = true;
      updateSelector();
      loadPage({reset:true});
    });
    for (const [id, mode] of [['showNew',true], ['showAll',false]]) {
      el(id).addEventListener('click', () => {
        if (newOnly === mode) return;
        newOnly = mode;
        loadPage({reset:true});
      });
    }
    el('refreshPersonal').addEventListener('click', () => loadPage({reloadList:true, reset:true}));
    el('prevPersonal').addEventListener('click', () => { offset = Math.max(0, offset - pageSize); loadPage(); });
    el('nextPersonal').addEventListener('click', () => { offset += pageSize; loadPage(); });
    el('markSubscriptionRead').addEventListener('click', e => {
      if (!newTotal || snapshot === null) return;
      if (newTotal > pageSize && !window.confirm('将当前这批匹配的 ' + newTotal + ' 条新增公告全部标为已看？')) return;
      const body = {snapshot};
      busy(e.currentTarget, async () => {
        await api(subscriptionPath() + '/read', 'POST', body);
        await loadPage({reset:true});
        toast('本批新增已标为已看');
      });
    });
    el('deleteSubscription').addEventListener('click', e => {
      const item = subscriptions.find(s => String(s.id) === selectedId);
      if (!item || !window.confirm('删除订阅“' + item.name + '”？')) return;
      busy(e.currentTarget, async () => {
        await api(subscriptionPath(), 'DELETE');
        await loadPage({reloadList:true, reset:true});
        toast('订阅已删除');
      });
    });
  }

  return {bind, configure, clearResults, isPersonalPage, favoriteButton, loadFavoriteStatus, loadPage};
})();
