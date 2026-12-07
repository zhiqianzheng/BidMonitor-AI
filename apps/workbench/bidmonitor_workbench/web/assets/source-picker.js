'use strict';

// Keep the selected source in the existing select. Typing only filters its options.
const sourcePicker = (() => {
  const root = document.getElementById('sourcePicker');
  const select = document.getElementById('source');
  const input = document.getElementById('sourceInput');
  const popup = document.getElementById('sourcePopup');
  const list = document.getElementById('sourceChoices');
  const empty = document.getElementById('sourceEmpty');
  const batch = 60;
  let firstOption, entries = [], matches = [], active = -1, permitted = false;
  const normalize = value => value.normalize('NFKC').toLowerCase();

  function appendBatch() {
    const start = list.children.length;
    const end = Math.min(start + batch, matches.length);
    const fragment = document.createDocumentFragment();
    for (let i = start; i < end; i++) {
      const option = document.createElement('div');
      option.id = 'sourceChoice-' + i;
      option.dataset.index = i;
      option.setAttribute('role', 'option');
      option.setAttribute('aria-selected', String(matches[i].value === select.value));
      option.setAttribute('aria-posinset', i + 1);
      option.setAttribute('aria-setsize', matches.length);
      option.textContent = matches[i].label;
      fragment.append(option);
    }
    list.append(fragment);
  }

  function filter() {
    const words = normalize(input.value).trim().split(/\s+/).filter(Boolean);
    matches = words.length ? entries.filter(entry => words.every(word => entry.search.includes(word))) : entries;
    active = -1;
    input.removeAttribute('aria-activedescendant');
    list.replaceChildren();
    list.scrollTop = 0;
    appendBatch();
    empty.hidden = matches.length !== 0;
  }

  function close() {
    popup.hidden = true;
    input.setAttribute('aria-expanded', 'false');
    input.removeAttribute('aria-activedescendant');
    input.placeholder = select.options[0]?.textContent || '全部来源';
    input.value = select.value;
    if (document.activeElement === input) input.select();
    active = -1;
    matches = [];
    list.replaceChildren();
  }

  function open() {
    if (!permitted || !popup.hidden) return;
    input.value = '';
    input.placeholder = '输入来源名称搜索';
    input.setAttribute('aria-expanded', 'true');
    popup.hidden = false;
    filter();
  }

  function choose(index) {
    const entry = matches[index];
    if (!entry) return;
    const changed = select.value !== entry.value;
    select.value = entry.value;
    close();
    if (changed) select.dispatchEvent(new Event('change', {bubbles:true}));
  }

  function move(step) {
    if (!matches.length) return;
    list.children[active]?.classList.remove('active');
    active = Math.max(0, Math.min(matches.length - 1, active + step));
    if (active >= list.children.length) appendBatch();
    const option = list.children[active];
    option.classList.add('active');
    input.setAttribute('aria-activedescendant', option.id);
    option.scrollIntoView({block:'nearest'});
  }

  input.addEventListener('focus', open);
  input.addEventListener('click', open);
  input.addEventListener('input', () => {
    if (!permitted) return;
    // The field may still have focus after Enter or Escape closed the popup.
    if (popup.hidden) {
      popup.hidden = false;
      input.setAttribute('aria-expanded', 'true');
    }
    filter();
  });
  input.addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229 || !permitted) return;
    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      open();
      move(event.key === 'ArrowDown' ? 1 : -1);
    } else if (!popup.hidden && event.key === 'Enter') {
      event.preventDefault();
      choose(active < 0 ? 0 : active);
    } else if (!popup.hidden && event.key === 'Escape') {
      event.preventDefault();
      close();
    } else if (event.key === 'Tab') close();
  });
  list.addEventListener('scroll', () => {
    if (list.children.length < matches.length && list.scrollTop + list.clientHeight >= list.scrollHeight - 40) appendBatch();
  });
  list.addEventListener('mousedown', event => event.preventDefault());
  list.addEventListener('click', event => {
    const option = event.target.closest('[role="option"]');
    if (option) choose(Number(option.dataset.index));
  });
  for (const type of ['pointerdown', 'focusin']) {
    document.addEventListener(type, event => {
      if (!popup.hidden && !root.contains(event.target)) close();
    });
  }
  select.form.addEventListener('reset', () => queueMicrotask(close));

  function sync(allowed) {
    permitted = allowed;
    if (firstOption !== select.options[0]) {
      firstOption = select.options[0];
      entries = Array.from(select.options, option => ({
        value:option.value, label:option.textContent, search:normalize(option.textContent),
      }));
      if (!popup.hidden && allowed) filter();
    }
    if (!allowed || popup.hidden) close();
  }
  return {sync};
})();
