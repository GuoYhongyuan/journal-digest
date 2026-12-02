(() => {
  const notice = document.querySelector('[data-manual-status]');
  if (!notice) return;
  const status = notice.querySelector('[role="status"]');
  const startingText = status.textContent;
  async function poll() {
    try {
      const response = await fetch(notice.dataset.manualStatus, {cache: 'no-store'});
      if (response.status === 404) {
        status.textContent = '采集记录已不可用。可前往往期档案查看手动采集记录。';
        return;
      }
      if (!response.ok) throw new Error('Manual collection status unavailable');
      const result = await response.json();
      if (result.status === 'running') {
        if (status.textContent !== startingText) status.textContent = startingText;
        setTimeout(poll, 3000);
        return;
      }
      const template = document.createElement('template');
      template.innerHTML = result.notice;
      const finished = template.content.querySelector('#collection-result');
      const finishedStatus = finished.querySelector('[role="status"]');
      status.textContent = finishedStatus.textContent;
      finishedStatus.remove();
      finished.querySelector('[data-load-collection]')?.addEventListener('click', () => window.location.reload());
      notice.append(...finished.childNodes);
      notice.removeAttribute('data-manual-status');
    } catch {
      status.textContent = '暂时无法读取手动采集状态，正在重试。';
      setTimeout(poll, 5000);
    }
  }
  setTimeout(poll, 3000);
})();

const articleFilterKeys = ['article_q', 'oa', 'full_abstract', 'titles'];

function updateArticleRangeLinks() {
  const filters = new URLSearchParams(location.search);
  for (const link of document.querySelectorAll('a[data-article-range]')) {
    const destination = new URL(link.href);
    for (const key of articleFilterKeys) {
      const value = filters.get(key);
      if (value) destination.searchParams.set(key, value);
      else destination.searchParams.delete(key);
    }
    link.href = destination.href;
  }
}

updateArticleRangeLinks();
window.addEventListener('pageshow', updateArticleRangeLinks);
window.addEventListener('popstate', updateArticleRangeLinks);

const articleGroups = ['period', 'index', 'pending', 'rss'];

function linkedEntry(match) {
  if (!match) return null;
  return document.getElementById(match[0].slice(1))
    || articleGroups.map(group => document.getElementById(match[1] + group + '-' + match[2])).find(Boolean);
}

function linkedArticle() {
  return linkedEntry(/^#(article-)(?:period|index|pending|rss)-([a-f0-9]{24})$/.exec(window.location.hash));
}

function linkedResult() {
  return linkedEntry(/^#(result-[a-z][a-z0-9-]{0,39}-article-)(?:period|index|pending|rss)-([a-f0-9]{24})$/
    .exec(window.location.hash));
}

function openLinkedSection() {
  const hash = window.location.hash;
  document.querySelector('.reader-link-note')?.remove();
  document.querySelector('[data-link-target]')?.removeAttribute('data-link-target');
  if (hash === '#audit') {
    const audit = document.querySelector('details#audit');
    if (audit) audit.open = true;
  } else if (hash === '#schedule') {
    const schedule = document.querySelector('details#schedule');
    if (schedule) schedule.open = true;
  } else if (hash.startsWith('#result-')) {
    const result = linkedResult();
    if (result?.dataset.readingStatus === 'hidden') return;
    const target = result || document.getElementById('journal-search-results');
    if (result) result.setAttribute('data-link-target', '');
    if (target) requestAnimationFrame(() => target.scrollIntoView({block:'start'}));
  } else if (/^#article-(?:period|index|pending|rss)-[a-f0-9]{24}$/.test(hash)) {
    const article = linkedArticle();
    if (!article) {
      const header = document.querySelector('.journal-main > .issue-head');
      if (!header) return;
      const note = document.createElement('p');
      note.className = 'reader-link-note empty-section';
      note.setAttribute('role', 'status');
      note.lang = 'zh-CN';
      note.translate = false;
      note.textContent = '当前页面找不到链接指向的文章。可以调整日期范围，或返回搜索结果重新定位。';
      header.after(note);
      return;
    }
    if (article.dataset.readingStatus === 'hidden') return;
    const panel = article.closest('.article-supplement');
    if (panel) panel.open = true;
    article.setAttribute('data-link-target', '');
    requestAnimationFrame(() => article.scrollIntoView({block:'start'}));
  }
}
openLinkedSection();
window.addEventListener('hashchange', openLinkedSection);
document.querySelector('[data-daily-collection]')?.addEventListener('click', () => {
  document.querySelector('details#schedule')?.setAttribute('open', '');
});

(() => {
  const node = document.querySelector('[data-background-status]');
  if (!node) return;
  const scheduled = document.querySelector('[data-daily-collection]');
  const running = new Set(['queued', 'waiting', 'collecting', 'recovering']);
  const retryClock = new Intl.DateTimeFormat('zh-CN', {
    timeZone: 'Asia/Shanghai', month: 'numeric', day: 'numeric', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
  });
  const loaded = (performance.timeOrigin || Date.now()) / 1000;
  let timer;
  function paint(state) {
    if (scheduled && scheduled.textContent !== state.daily) scheduled.textContent = state.daily;
    const count = state.total ? ' · ' + state.done + '/' + state.total + ' 刊完成' : '';
    const retryAt = Date.parse(state.retry_at);
    const messages = {
      idle: '', queued: '后台更新已排队' + count,
      waiting: '后台更新等待手动采集' + count,
      collecting: '后台更新 ' + state.journal + count,
      recovering: '后台补查往期周报', failed: '后台更新中断，可重新打开近期发文重试',
      paused: '后台更新暂告一段落' + count
        + (state.pending ? ' · ' + state.pending + ' 刊待补查' : '')
        + (Number.isFinite(retryAt) ? ' · ' + retryClock.format(retryAt) + ' 自动补查' : '')
        + (state.issue_pending ? ' · 有待补周报' : ''),
      complete: state.updated > loaded ? '后台更新完成' + count : '',
    };
    const text = messages[state.phase] || '';
    const fresh = state.updated > loaded;
    node.dataset.phase = state.phase || '';
    if (node.dataset.message !== text || node.dataset.fresh !== String(fresh)) {
      node.dataset.message = text;
      node.dataset.fresh = String(fresh);
      node.textContent = text;
      if (fresh) {
        const link = document.createElement('a');
        link.href = window.location.href;
        link.textContent = '加载新结果';
        link.addEventListener('click', event => {
          if (!event.ctrlKey && !event.metaKey && !event.shiftKey) {
            event.preventDefault();
            window.location.reload();
          }
        });
        node.append(text ? ' · ' : '', link);
      }
      node.hidden = !text && !fresh;
    }
    clearTimeout(timer);
    let delay = scheduled ? 60000 : 0;
    if (running.has(state.phase)) delay = 12000;
    else if (Number.isFinite(retryAt)) delay = Math.min(60000, Math.max(5000, retryAt - Date.now()));
    if (delay) timer = setTimeout(() => update(false), delay);
  }
  async function update(start) {
    try {
      const response = await fetch('/background-refresh', start ? {method: 'POST', keepalive: true,
        body: new URLSearchParams({token: node.dataset.backgroundStatus})} : {});
      if (!response.ok) throw new Error('Background status unavailable');
      paint(await response.json());
    } catch {
      timer = setTimeout(() => update(false), 30000);
    }
  }
  update(true);
})();

(() => {
  const token = document.querySelector('meta[name="reading-token"]')?.content;
  if (!token) return;
  const main = document.querySelector('main');
  const shelf = main.hasAttribute('data-reading-view');
  const cards = Array.from(main.querySelectorAll('[data-reading-record]'), node => ({
    node, record: JSON.parse(node.dataset.readingRecord)
  }));
  const changeKey = 'journal-reading-change';
  const undoKey = 'journal-reading-undo';
  const toast = document.createElement('div');
  toast.className = 'reading-toast';
  toast.lang = 'zh-CN';
  toast.translate = false;
  toast.hidden = true;
  const message = document.createElement('span');
  message.setAttribute('role', 'status');
  const undo = document.createElement('button');
  undo.type = 'button';
  undo.textContent = '撤销';
  const dismiss = document.createElement('button');
  dismiss.type = 'button';
  dismiss.setAttribute('aria-label', '关闭标记提示');
  dismiss.textContent = '×';
  let hideTimer;
  let fadeTimer;
  function clearToastTimers() {
    clearTimeout(hideTimer);
    clearTimeout(fadeTimer);
  }
  function hideToast() {
    clearToastTimers();
    toast.classList.remove('is-visible');
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    fadeTimer = setTimeout(() => { toast.hidden = true; }, reduced ? 0 : 180);
  }
  function armToastAutoHide() {
    clearTimeout(hideTimer);
    hideTimer = setTimeout(hideToast, 6000);
  }
  dismiss.addEventListener('click', hideToast);
  toast.addEventListener('mouseenter', () => clearTimeout(hideTimer));
  toast.addEventListener('mouseleave', () => { if (!toast.hidden) armToastAutoHide(); });
  toast.addEventListener('focusin', () => clearTimeout(hideTimer));
  toast.addEventListener('focusout', () => { if (!toast.hidden) armToastAutoHide(); });
  toast.append(message, undo, dismiss);
  document.body.append(toast);
  let reversal = null;
  let busy = false;
  function notify(text, action = null) {
    reversal = action;
    clearToastTimers();
    toast.hidden = false;
    message.textContent = text;
    undo.hidden = !action;
    requestAnimationFrame(() => toast.classList.add('is-visible'));
    armToastAutoHide();
  }

  const searchResults = main.querySelector('#journal-search-results');
  const anchor = searchResults || main.querySelector('.journal-section');
  let hint;
  if (anchor && cards.length) {
    hint = document.createElement('p');
    hint.className = 'reading-hidden-note';
    hint.lang = 'zh-CN';
    hint.translate = false;
    if (searchResults) searchResults.querySelector('.journal-search-summary').after(hint);
    else anchor.before(hint);
  }
  function hiddenDestination() {
    const node = searchResults ? linkedResult() : linkedArticle();
    return cards.find(card => card.node === node && node.dataset.readingStatus === 'hidden');
  }
  function updateCounts() {
    const hidden = cards.filter(card => card.node.dataset.readingStatus === 'hidden').length;
    if (hint) {
      hint.hidden = !hidden;
      if (hidden) {
        const link = document.createElement('a');
        link.href = '/reading-list?view=hidden';
        link.textContent = '查看已隐藏';
        const allMatchesHidden = searchResults && hidden === cards.length;
        hint.replaceChildren(allMatchesHidden ? '命中的 ' + hidden + ' 条记录均已隐藏。 ' :
          '当前页已隐藏 ' + hidden + ' 条。 ', link);
        const target = hiddenDestination();
        if (target) {
          const restore = document.createElement('button');
          restore.type = 'button';
          restore.className = 'manage-button manage-secondary';
          restore.textContent = '恢复这篇文章';
          restore.addEventListener('click', async () => {
            if (await changeMark(target.record, 'hidden', '', false)) {
              openLinkedSection();
              if (searchResults) target.node.scrollIntoView({block: 'start'});
              target.node.querySelector('h3 a, h3, :scope > a')?.focus({preventScroll: true});
            }
          });
          hint.prepend('链接指向一篇已隐藏的文章。 ', restore, ' ');
        }
      }
    }
    if (searchResults && cards.length) {
      const groups = new Map([['期内文章', 0], ['索引日期待核', 0], ['发表日期待核', 0], ['RSS 候选', 0]]);
      for (const {node} of cards) {
        const tag = node.querySelector('.result-group');
        if (tag && node.dataset.readingStatus !== 'hidden') groups.set(tag.textContent, (groups.get(tag.textContent) || 0) + 1);
      }
      searchResults.querySelector('.journal-search-summary').textContent = [...groups]
        .filter(([group, n]) => group === '期内文章' || n)
        .map(([group, n]) => group + ' ' + n + (group === '期内文章' ? ' 篇' : ' 条')).join(' · ');
    }
    document.dispatchEvent(new Event('reading-mark-change'));
  }
  function paint(card) {
    const state = card.node.dataset.readingStatus;
    card.save.textContent = state === 'saved' ? '已标记待精读' : '待精读';
    card.save.setAttribute('aria-pressed', String(state === 'saved'));
    card.save.title = state === 'saved' ? '取消待精读标记' : '将文章加入待精读清单';
    card.hide.textContent = state === 'hidden' ? '恢复显示' : '不感兴趣';
  }
  function apply(change) {
    for (const card of cards) {
      if (card.record.journal === change.journal && card.record.key === change.key) {
        card.node.dataset.readingStatus = change.status;
        paint(card);
      }
    }
    updateCounts();
  }
  async function changeMark(record, previous, status, offerUndo) {
    if (busy) return;
    busy = true;
    main.setAttribute('data-mark-busy', '');
    try {
      const response = await fetch('/reading-mark', {method: 'POST',
        body: new URLSearchParams({token, previous, status, record: JSON.stringify(record)})});
      if (!response.ok) {
        const error = response.status === 409 || response.status === 403 ?
          '页面状态已更新，请刷新后再操作。' : '标记未能保存，请稍后重试。';
        notify(error);
        return;
      }
      const change = {journal: record.journal, key: record.key, status, stamp: Date.now()};
      try { localStorage.setItem(changeKey, JSON.stringify(change)); } catch {}
      const action = offerUndo ? {record, previous: status, status: previous} : null;
      if (shelf) {
        if (action) {
          try { sessionStorage.setItem(undoKey, JSON.stringify(action)); } catch {}
        }
        location.reload();
        return;
      }
      apply(change);
      notify(status === 'hidden' ? '文章已隐藏' : status === 'saved' ? '已加入待精读清单' :
        previous === 'hidden' ? '文章已恢复显示' : '已取消待精读', action);
      if (action) undo.focus({preventScroll: true});
      return true;
    } catch {
      notify('未收到保存确认，请刷新核对后重试。');
    } finally {
      busy = false;
      main.removeAttribute('data-mark-busy');
    }
  }
  undo.addEventListener('click', () => {
    if (reversal) changeMark(reversal.record, reversal.previous, reversal.status, false);
  });
  for (const card of cards) {
    const bar = document.createElement('div');
    bar.className = 'reading-actions';
    bar.lang = 'zh-CN';
    bar.translate = false;
    card.save = document.createElement('button');
    card.hide = document.createElement('button');
    for (const button of [card.save, card.hide]) {
      button.type = 'button';
      bar.append(button);
      button.addEventListener('click', () => {
        const previous = card.node.dataset.readingStatus;
        const status = button === card.save ? (previous === 'saved' ? '' : 'saved') : (previous === 'hidden' ? '' : 'hidden');
        const abstract = card.node.querySelector('details .abstract');
        const record = {...card.record, abstract: abstract?.textContent || '',
          abstract_label: abstract?.closest('details')?.querySelector('summary')?.textContent || ''};
        changeMark(record, previous, status, status === 'hidden');
      });
    }
    card.node.append(bar);
    paint(card);
  }
  updateCounts();
  function showHiddenDestination() {
    if (hint && hiddenDestination()) requestAnimationFrame(() => hint.scrollIntoView({block: 'center'}));
  }
  showHiddenDestination();
  window.addEventListener('hashchange', () => {
    updateCounts();
    showHiddenDestination();
  });
  if (shelf) {
    try {
      const prior = sessionStorage.getItem(undoKey);
      sessionStorage.removeItem(undoKey);
      if (prior) notify('文章已隐藏', JSON.parse(prior));
    } catch {}
  }
  window.addEventListener('storage', event => {
    if (event.key !== changeKey || !event.newValue) return;
    if (shelf) location.reload();
    else apply(JSON.parse(event.newValue));
  });
  window.addEventListener('pageshow', event => { if (event.persisted) location.reload(); });
})();

(() => {
  const tools = document.querySelector('#article-tools');
  if (!tools) return;

  const search = tools.querySelector('#article-search');
  const hasAbstract = tools.querySelector('#article-has-abstract');
  const accessFilter = tools.querySelector('#article-access-filter');
  const titlesButton = tools.querySelector('#article-titles');
  const expandButton = tools.querySelector('#article-expand');
  const clearButton = tools.querySelector('#article-clear');
  const summary = tools.querySelector('#article-summary');
  const empty = tools.querySelector('#article-no-results');
  const section = tools.closest('main').querySelector('[data-period-articles]');
  const normalize = value => value.normalize('NFKC').toLowerCase();
  const groups = [{ root:section, label:'期内文章', unit:'篇' }];
  for (const panel of section.querySelectorAll('details[data-search-group]')) {
    const caption = panel.querySelector(':scope > summary');
    groups.push({ root:panel, panel, label:panel.dataset.searchGroup, unit:'条',
      caption, originalCaption:caption.textContent });
  }
  const articles = groups.flatMap(group => {
    group.records = Array.from(group.root.querySelectorAll(':scope > .article-list > article'), article => {
      const title = article.querySelector('h3');
      const abstract = article.querySelector('details:has(.abstract)');
      const full = article.dataset.fullAbstract === 'true'
        || (article.dataset.fullAbstract === undefined && !!abstract
            && abstract.dataset.abstractKind !== 'snippet' && !abstract.textContent.includes('RSS 简介'));
      const fields = [title?.textContent || '', article.querySelector('.authors')?.textContent || '', article.dataset.doi || ''];
      const accessStatus = article.querySelector('[data-access-status]')?.dataset.accessStatus || '';
      return { article, title, abstract, full, words: normalize(fields.join(' ')), accessStatus, group };
    });
    return group.records;
  });

  let titlesOnly = false;
  let filtering = false;
  const hasAccess = articles.some(record => record.accessStatus);
  const openAccess = new Set(['publisher', 'diamond', 'gold', 'hybrid', 'green']);
  function matchesAccess(status, filter) {
    if (filter === 'oa') return openAccess.has(status);
    if (filter === 'pending') return status === 'unknown' || status === 'open';
    return !filter || filter === status;
  }

  function visibleAbstracts() {
    return articles.filter(({article, abstract, group}) => !article.hidden && abstract
      && (!group.panel || (group.panel.open && !group.panel.hidden))).map(({abstract}) => abstract);
  }

  function updateExpand() {
    const abstracts = visibleAbstracts();
    const allOpen = !titlesOnly && abstracts.length > 0 && abstracts.every(abstract => abstract.open);
    expandButton.disabled = titlesOnly || !abstracts.length;
    expandButton.setAttribute('aria-pressed', String(allOpen));
    expandButton.textContent = allOpen ? '折叠全部摘要' : '展开全部摘要';
  }

  function refresh() {
    const terms = normalize(search.value)
      .replace(/(^|\s)(?:https?:\/\/)?(?:dx\.)?doi\.org\/(10\.\d{4,9}(?:\/|%2f)[^\s?#]+)(?:[?#]\S*)?/g,
        (_link, space, path) => {
          try { return space + decodeURIComponent(path).toLowerCase(); }
          catch { return space + path; }
        })
      .replace(/(^|\s)doi:\s*(?=10\.\d{4,9}\/)/g, '$1')
      .split(/\s+/).filter(Boolean);
    const access = accessFilter.value;
    const active = terms.length > 0 || hasAbstract.checked || Boolean(access);
    let hiddenMatches = 0;
    for (const group of groups) {
      group.hits = 0;
      for (const record of group.records) {
        const words = record.words + ' ' + normalize(record.title?.textContent || '');
        const matches = (!hasAbstract.checked || record.full) && matchesAccess(record.accessStatus, access)
          && terms.every(term => words.includes(term));
        const hidden = record.article.dataset.readingStatus === 'hidden';
        record.article.hidden = !matches || hidden;
        if (matches && hidden) hiddenMatches += 1;
        if (matches && !hidden) group.hits += 1;
      }
      if (!group.panel) continue;
      if (active && !filtering) group.wasOpen = group.panel.open;
      if (active || filtering) group.panel.open = active ? group.hits > 0 : group.wasOpen;
      const hidden = group.records.filter(record => record.article.dataset.readingStatus === 'hidden').length;
      group.panel.hidden = !group.hits && (active || hidden > 0);
      group.caption.textContent = group.originalCaption + (active ? ' · 命中 ' + group.hits + ' 条' :
        hidden ? ' · 已隐藏 ' + hidden + ' 条' : '');
    }
    filtering = active;
    clearButton.hidden = !active && !titlesOnly;
    const primary = groups[0];
    const supplemental = groups.slice(1).filter(group => active && group.hits);
    const parts = [terms.length ? '期内文章 ' + primary.hits + ' 篇' :
      '显示 ' + primary.hits + ' / ' + primary.records.length + ' 篇'];
    for (const group of supplemental) parts.push(group.label + ' ' + group.hits + ' ' + group.unit);
    summary.textContent = parts.join(' · ');
    if (empty) {
      empty.hidden = !active || groups.some(group => group.hits);
      empty.textContent = hiddenMatches ? '符合当前筛选的文章已隐藏，可从「查看已隐藏」恢复。' :
        '没有符合当前筛选的文章。请调整关键词、摘要或开放获取筛选。';
    }
    section.classList.toggle('titles-only', titlesOnly);
    titlesButton.setAttribute('aria-pressed', String(titlesOnly));
    titlesButton.textContent = titlesOnly ? '显示作者与摘要' : '只看题名';
    updateExpand();
  }

  function readAddress() {
    const params = new URLSearchParams(location.search);
    search.value = (params.get('article_q') || '').slice(0, 160);
    const oa = params.get('oa');
    accessFilter.value = [...accessFilter.options].some(option => option.value === oa) ? oa : '';
    tools.querySelector('#oa-filter-label').hidden = !hasAccess && !accessFilter.value;
    hasAbstract.checked = params.get('full_abstract') === '1';
    titlesOnly = params.get('titles') === '1';
    refresh();
  }

  function storeAddress() {
    const address = new URL(location.href);
    for (const [key, value] of Object.entries({article_q: search.value, oa: accessFilter.value,
      full_abstract: hasAbstract.checked ? '1' : '', titles: titlesOnly ? '1' : ''})) {
      if (value) address.searchParams.set(key, value);
      else address.searchParams.delete(key);
    }
    if (address.href !== location.href) history.replaceState(history.state, '', address);
    updateArticleRangeLinks();
    refresh();
  }

  tools.querySelector('form').addEventListener('submit', event => event.preventDefault());
  search.addEventListener('input', storeAddress);
  document.addEventListener('reading-mark-change', refresh);
  hasAbstract.addEventListener('change', storeAddress);
  accessFilter.addEventListener('change', storeAddress);
  titlesButton.addEventListener('click', () => {
    titlesOnly = !titlesOnly;
    storeAddress();
  });
  clearButton.addEventListener('click', () => {
    search.value = accessFilter.value = '';
    hasAbstract.checked = titlesOnly = false;
    storeAddress();
    search.focus();
  });
  expandButton.addEventListener('click', () => {
    if (expandButton.disabled) return;
    const open = expandButton.getAttribute('aria-pressed') !== 'true';
    for (const abstract of visibleAbstracts()) abstract.open = open;
    updateExpand();
  });
  const titleChanges = new MutationObserver(() => {
    if (search.value) refresh();
  });
  for (const {title, abstract} of articles) {
    if (title) titleChanges.observe(title, {childList: true, characterData: true, subtree: true});
    if (abstract) abstract.addEventListener('toggle', updateExpand);
  }
  for (const group of groups) {
    if (group.panel) group.panel.addEventListener('toggle', updateExpand);
  }
  window.addEventListener('pageshow', () => window.setTimeout(readAddress, 0));
  window.addEventListener('popstate', readAddress);
  tools.hidden = false;
  readAddress();
})();

(() => {
  const form = document.querySelector('#collect-now form');
  if (!form) return;
  const journal = form.elements.namedItem('journal');
  const days = form.elements.namedItem('days');
  const submit = form.querySelector('[type="submit"]');
  const unavailable = document.querySelector('[data-collection-unavailable]');
  const initial = control => (control.querySelector('option[selected]') || control.options[0]).value;
  function refresh() {
    submit.disabled = !journal.value;
    submit.textContent = journal.value
      ? '采集 ' + journal.selectedOptions[0].textContent + ' · 最近 ' + days.value + ' 天'
      : '请选择采集对象';
    if (unavailable) unavailable.hidden = Boolean(journal.value);
  }
  form.addEventListener('change', refresh);
  window.addEventListener('pageshow', event => {
    window.setTimeout(() => {
      if (!event.persisted && (journal.value !== initial(journal) || days.value !== initial(days))) {
        form.closest('details').open = true;
      }
      refresh();
    }, 0);
  });
  refresh();
})();

(() => {
  const root = document.querySelector('#watch-ordering');
  const form = root?.querySelector('#watch-order-form');
  if (!form) return;

  const list = root.querySelector('#journal-watchlist');
  const toggle = root.querySelector('#watch-order-toggle');
  const submit = form.querySelector('[type="submit"]');
  const cancel = form.querySelector('#watch-order-cancel');
  const feedback = form.querySelector('#watch-order-feedback');
  const notice = root.querySelector('#watch-order-notice');
  const field = form.elements.namedItem('order');
  const revision = form.elements.namedItem('revision').value;
  const draftKey = 'journal-watch-order-draft';
  const rows = () => Array.from(list.children);
  const original = rows();
  const originalOrder = field.value;
  let editing = false;
  let dragged = null;
  let target = null;
  let after = false;

  function persistDraft(dirty) {
    try {
      if (dirty) sessionStorage.setItem(draftKey, JSON.stringify({revision, order: field.value}));
      else sessionStorage.removeItem(draftKey);
    } catch {}
  }

  function restoreDraft() {
    let order;
    try {
      const draft = JSON.parse(sessionStorage.getItem(draftKey));
      if (draft?.revision === revision && typeof draft.order === 'string') order = draft.order.split(',');
    } catch {}
    const byKey = new Map(original.map(row => [row.dataset.watchKey, row]));
    if (!order || order.length !== original.length || new Set(order).size !== order.length
        || !order.every(key => byKey.has(key))) return false;
    list.append(...order.map(key => byKey.get(key)));
    return true;
  }

  function clearTarget() {
    if (target) delete target.dataset.dropSide;
    target = null;
  }

  function refresh() {
    const order = rows();
    field.value = order.map(row => row.dataset.watchKey).join(',');
    const dirty = field.value !== originalOrder;
    submit.disabled = !dirty;
    if (notice) notice.hidden = dirty;
    persistDraft(dirty);
    order.forEach((row, index) => {
      row.querySelector('.manage-actions').hidden = editing;
      row.querySelector('.watch-order-controls').hidden = !editing;
      const position = row.querySelector('.watch-order-position');
      if (position) position.value = index + 1;
      row.querySelector('[data-offset="-1"]').disabled = index === 0;
      row.querySelector('[data-offset="1"]').disabled = index === order.length - 1;
    });
  }

  function announce(row) {
    const title = row.querySelector('h3 > span').textContent;
    feedback.textContent = submit.disabled ? '已恢复原顺序。'
      : title + ' 已移到第 ' + (rows().indexOf(row) + 1) + ' 位。顺序待保存。';
  }

  function showEditor(open) {
    editing = open;
    root.toggleAttribute('data-order-editing', open);
    form.hidden = !open;
    toggle.hidden = open;
    toggle.setAttribute('aria-expanded', String(open));
    refresh();
    feedback.textContent = submit.disabled ? '' : '顺序待保存。';
  }

  toggle.addEventListener('click', () => {
    showEditor(true);
    const position = list.querySelector('.watch-order-position');
    if (position) {
      position.focus({ preventScroll: true });
      position.select();
    }
  });
  cancel.addEventListener('click', () => {
    list.append(...original);
    showEditor(false);
    toggle.focus({ preventScroll: true });
  });

  function applyPosition(input) {
    const order = rows();
    const row = input.closest('[data-watch-key]');
    const previous = order.indexOf(row) + 1;
    const text = input.value.normalize('NFKC').trim();
    const position = Number(text);
    if (!/^[0-9]+$/.test(text) || position < 1 || position > order.length) {
      input.value = previous;
      feedback.textContent = '请输入 1 到 ' + order.length + ' 之间的整数。';
      return;
    }
    input.value = position;
    if (position === previous) return;
    list.insertBefore(row, order[position > previous ? position : position - 1] || null);
    refresh();
    announce(row);
  }

  list.addEventListener('keydown', event => {
    const input = event.target.closest('.watch-order-position');
    if (!editing || !input || event.key !== 'Enter' || event.isComposing) return;
    event.preventDefault();
    applyPosition(input);
    input.focus({ preventScroll: true });
    input.select();
  });
  list.addEventListener('change', event => {
    const input = event.target.closest('.watch-order-position');
    if (editing && input) applyPosition(input);
  });

  list.addEventListener('click', event => {
    const button = event.target.closest('button[data-offset]');
    if (!editing || !button || button.disabled) return;
    const row = button.closest('[data-watch-key]');
    const before = button.dataset.offset === '-1';
    const neighbor = before ? row.previousElementSibling : row.nextElementSibling;
    list.insertBefore(row, before ? neighbor : neighbor.nextElementSibling);
    refresh();
    announce(row);
    (button.disabled ? row.querySelector('button[data-offset]:enabled') : button).focus({ preventScroll: true });
  });

  list.addEventListener('dragstart', event => {
    if (!editing || !event.target.closest('.watch-order-handle')) return;
    dragged = event.target.closest('[data-watch-key]');
    dragged.classList.add('watch-order-dragging');
    event.dataTransfer.effectAllowed = 'move';
    event.dataTransfer.setData('text/plain', dragged.dataset.watchKey);
  });
  list.addEventListener('dragover', event => {
    if (!dragged) return;
    const row = event.target.closest('[data-watch-key]');
    clearTarget();
    if (!row || row === dragged) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = 'move';
    const rect = row.getBoundingClientRect();
    after = event.clientY >= (rect.top + rect.bottom) / 2;
    target = row;
    target.dataset.dropSide = after ? 'after' : 'before';
  });
  list.addEventListener('drop', event => {
    if (!dragged || !target) return;
    event.preventDefault();
    const moved = dragged;
    list.insertBefore(moved, after ? target.nextElementSibling : target);
    moved.classList.remove('watch-order-dragging');
    dragged = null;
    clearTarget();
    refresh();
    announce(moved);
  });
  list.addEventListener('dragend', () => {
    if (dragged) dragged.classList.remove('watch-order-dragging');
    dragged = null;
    clearTarget();
  });

  form.addEventListener('submit', event => {
    if (submit.disabled) {
      event.preventDefault();
      return;
    }
    submit.disabled = true;
    feedback.textContent = '正在保存顺序。';
  });
  function resumeEditor() {
    const restored = restoreDraft();
    if (!restored) list.append(...original);
    showEditor(restored || root.dataset.orderError === 'true');
  }
  resumeEditor();
  window.addEventListener('pageshow', event => { if (event.persisted) resumeEditor(); });
})();

(() => {
  const authorNodes = Array.from(document.querySelectorAll('.article-list > article > .authors'));
  if (!authorNodes.length) return;
  const observer = new ResizeObserver(entries => {
    for (const {target: el} of entries) {
      if (!el.clientHeight || el.dataset.expanded === 'true') continue;
      const clipped = el.scrollHeight > el.clientHeight + 2;
      if (clipped && !el.dataset.clamped) {
        el.dataset.clamped = 'true';
        el.tabIndex = 0;
        el.setAttribute('role', 'button');
        el.setAttribute('aria-expanded', 'false');
        el.title = '点击展开全部作者';
      } else if (!clipped && el.dataset.clamped) {
        delete el.dataset.clamped;
        el.removeAttribute('tabindex');
        el.removeAttribute('role');
        el.removeAttribute('aria-expanded');
        el.removeAttribute('title');
      }
    }
  });
  function toggleAuthor(el) {
    if (!el.dataset.clamped) return;
    const expanded = el.dataset.expanded !== 'true';
    if (expanded) el.dataset.expanded = 'true';
    else delete el.dataset.expanded;
    el.setAttribute('aria-expanded', String(expanded));
    el.title = expanded ? '点击收起作者列表' : '点击展开全部作者';
  }
  for (const el of authorNodes) {
    observer.observe(el);
    el.addEventListener('click', () => toggleAuthor(el));
    el.addEventListener('keydown', event => {
      if (el.dataset.clamped && (event.key === 'Enter' || event.key === ' ')) {
        event.preventDefault();
        toggleAuthor(el);
      }
    });
  }
})();

const readingJournalFilter = document.getElementById('reading-journal-filter');
readingJournalFilter?.addEventListener('change', () => readingJournalFilter.form.requestSubmit());

(() => {
  const button = document.createElement('button');
  button.type = 'button';
  button.className = 'back-to-top';
  button.setAttribute('aria-label', '返回顶部');
  button.title = '返回顶部';
  button.hidden = true;
  button.innerHTML = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 13V3M3.5 7.5 8 3l4.5 4.5"/></svg>';
  document.body.append(button);
  function sync() {
    button.hidden = window.scrollY < 420;
  }
  window.addEventListener('scroll', sync, {passive: true});
  button.addEventListener('click', () => {
    const reduced = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    window.scrollTo({top: 0, behavior: reduced ? 'auto' : 'smooth'});
  });
  sync();
})();
