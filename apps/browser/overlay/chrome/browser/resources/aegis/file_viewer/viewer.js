// Copyright 2026 GCSA
(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const chromiumOrigin = 'chrome://aegis';
  const maxBytes = 20 * 1024 * 1024;
  const rowCount = 80, columnCount = 16, pageSize = 32768;
  let file = null, result = null, job = null, timer = null, blobWorker = null;
  let rowPage = 0, colPage = 0, source = false, match = null, lastQuery = '';
  const notify = value => { $('status').textContent = value; };

  // Only address reader-owned controls. Never translate document nodes, names or input.
  let ui, uiMap;
  function configure(locale) {
    const {lang, messages} = globalThis.AegisFileI18n.resolve(locale);
    ui = messages;
    uiMap = new Map(Object.entries(messages));
    document.documentElement.lang = lang;
    document.title = ui.title;
    $('filename').textContent = ui.title;
    const readOnly = $('read-only');
    if (readOnly) readOnly.textContent = ui.readOnly;
    $('query').placeholder = ui.query;
    $('query').setAttribute('aria-label', ui.query);
    $('find-next').textContent = ui.find;
    $('encoding-name').textContent = ui.encoding;
    $('encoding').options[0].textContent = ui.auto;
    $('sheet-name').textContent = ui.sheet;
    $('sheet-tools').setAttribute('aria-label', ui.sheet);
    $('pages').setAttribute('aria-label', ui.pages);
    for (const id of ['copy', 'source', 'cancel', 'previous', 'next', 'left', 'right']) $(id).textContent = uiMap.get(id);
  }
  function setLocale(locale) {
    if (typeof locale !== 'string') return;
    const currentName = file ? $('filename').textContent : null;
    configure(locale);
    if (currentName !== null) $('filename').textContent = currentName;
    if (!file) {
      notify(ui.choose);
    } else if (result) {
      $('source').textContent = source ? ui.formatted : ui.source;
      if (result.encoding && $('encoding').value === 'auto') {
        $('encoding').options[0].textContent = ui.detected.replace('{encoding}', result.encoding.toUpperCase());
      }
      if (result.kind === 'sheet' || plain()) draw();
    }
  }

  // 仅允许此应用静态 Worker；文档提供的字符串永远不进入脚本 URL。
  const workerPolicy = globalThis.trustedTypes?.createPolicy('aegis-file-scripts', {
    createScriptURL(value) {
      if (value !== 'worker.js' && (!blobWorker || value !== blobWorker)) throw new Error();
      return value;
    },
  });
  const sheets = () => result.sheets[Number($('sheet').value || 0)];
  const plain = () => result.kind === 'text' || (result.kind === 'markdown' && source);
  const setHidden = (id, hide) => { $(id).hidden = hide; };
  const element = (tag, text) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    return node;
  };
  function stop() {
    if (job) job.terminate();
    job = null; clearTimeout(timer); setHidden('cancel', true);
  }
  function reset() {
    stop(); result = null; rowPage = 0; colPage = 0; source = false; match = null; lastQuery = '';
    for (const id of ['find', 'copy', 'source', 'pages', 'sheet-tools', 'encoding-label']) setHidden(id, true);
    $('page').replaceChildren(); $('sheet').replaceChildren(); $('query').value = '';
  }
  function fail(message) {
    stop(); notify(message);
    if (window.parent !== window) window.parent.postMessage({type: 'aegis-file-error'}, chromiumOrigin);
  }
  function columnName(index) {
    let name = '';
    for (index++; index > 0; index = Math.floor((index - 1) / 26))
      name = String.fromCharCode(65 + (index - 1) % 26) + name;
    return name;
  }
  function pages(current, total, column, columns) {
    const horizontal = columns > 1;
    setHidden('pages', total < 2 && !horizontal);
    $('previous').disabled = current === 0; $('next').disabled = current + 1 >= total;
    for (const id of ['left', 'right']) setHidden(id, !horizontal);
    $('left').disabled = column === 0; $('right').disabled = column + 1 >= columns;
    const start = horizontal ? ' · ' + ui.columns.replace('{column}', columnName(column * columnCount)) : '';
    $('position').textContent = (current + 1) + ' / ' + total + start;
  }
  function showGrid() {
    const sheet = sheets(), start = rowPage * rowCount, left = colPage * columnCount;
    const table = element('table'); table.className = 'grid';
    const header = table.createTHead().insertRow();
    header.append(element('th', ui.row));
    for (let col = left; col < Math.min(left + columnCount, sheet.columns); col++) header.append(element('th', columnName(col)));
    const body = table.createTBody(), rows = new Map();
    for (let row = start; row < Math.min(start + rowCount, sheet.rows); row++) {
      const line = body.insertRow();
      const heading = element('th', String(row + 1)); heading.scope = 'row'; line.append(heading);
      for (let col = left; col < Math.min(left + columnCount, sheet.columns); col++) line.insertCell();
      rows.set(row, line);
    }
    for (const cell of sheet.cells) {
      const [row, col, value, missing] = cell;
      if (row < start || !rows.has(row) || col < left || col >= left + columnCount) continue;
      const td = rows.get(row).cells[col - left + 1];
      td.textContent = value;
      if (missing) td.append(element('small', ui.missing));
      if (match === cell) td.className = 'match';
    }
    $('page').replaceChildren(sheet.cells.length ? table : element('p', ui.empty));
    pages(rowPage, Math.max(1, Math.ceil(sheet.rows / rowCount)), colPage, Math.max(1, Math.ceil(sheet.columns / columnCount)));
  }
  function textBoundary(page) {
    const offset = Math.min(result.text.length, page * pageSize);
    return offset && /[\uDC00-\uDFFF]/.test(result.text.charAt(offset)) ? offset + 1 : offset;
  }
  function textPage(index) {
    const page = Math.floor(index / pageSize);
    // A low surrogate at the nominal boundary belongs to the preceding page.
    return index < textBoundary(page) ? page - 1 : page;
  }
  function showText() {
    const text = result.text;
    const start = textBoundary(rowPage), end = textBoundary(rowPage + 1);
    const pre = element('pre');
    if (typeof match === 'number' && match < end && match + lastQuery.length > start) {
      const markStart = Math.max(start, match);
      const markEnd = Math.min(end, match + lastQuery.length);
      pre.append(text.slice(start, markStart), element('mark', text.slice(markStart, markEnd)), text.slice(markEnd, end));
    } else pre.textContent = text.slice(start, end);
    $('page').replaceChildren(pre);
    pages(rowPage, text.length ? textPage(text.length - 1) + 1 : 1, 0, 1);
  }
  const allowedTags = ['p', 'div', 'span', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'ul', 'ol', 'li',
    'table', 'tbody', 'thead', 'tr', 'td', 'th', 'strong', 'em', 'b', 'i', 'u', 's', 'del', 'sup', 'sub',
    'blockquote', 'br', 'hr', 'pre', 'code', 'img'];
  globalThis.DOMPurify.addHook('uponSanitizeAttribute', (node, attr) => {
    if (attr.attrName === 'src' && (node.nodeName !== 'IMG' ||
        !/^data:image\/(?:png|jpeg|gif|webp);base64,[a-z0-9+/=]+$/i.test(attr.attrValue))) attr.keepAttr = false;
    if (['colspan', 'rowspan'].includes(attr.attrName) && !/^[1-9]\d{0,2}$/.test(attr.attrValue)) attr.keepAttr = false;
  });
  function showArticle(fragment) {
    const article = element('article'); article.append(fragment); $('page').replaceChildren(article);
    setHidden('pages', true);
  }
  function draw() {
    if (!result) return;
    if (result.kind === 'sheet') return showGrid();
    if (plain()) return showText();
    showArticle(result.fragment.cloneNode(true));
  }
  function receive(value) {
    stop();
    if (value.kind === 'markdown' || value.kind === 'word') {
      const {markupBytes, ...metadata} = value;
      // 文档排版只在接收时清理一次。查找和切换原文只使用已清理的节点。
      const fragment = globalThis.DOMPurify.sanitize(new TextDecoder().decode(markupBytes), {
        ALLOWED_TAGS: allowedTags, ALLOWED_ATTR: ['src', 'alt', 'colspan', 'rowspan'],
        ALLOW_DATA_ATTR: false, ALLOW_ARIA_ATTR: false, RETURN_DOM_FRAGMENT: true,
      });
      result = {...metadata, fragment};
    } else {
      result = value;
    }
    notify('');
    setHidden('find', false);
    setHidden('copy', !['text', 'markdown'].includes(result.kind));
    setHidden('source', result.kind !== 'markdown');
    $('source').textContent = ui.source;
    if (result.encoding && $('encoding').value === 'auto') {
      $('encoding').options[0].textContent = ui.detected.replace('{encoding}', result.encoding.toUpperCase());
    }
    if (result.kind === 'sheet') {
      result.sheets.forEach((sheet, i) => { const option = element('option', sheet.name); option.value = i; $('sheet').append(option); });
      setHidden('sheet-tools', false);
    }
    draw();
  }
  function load() {
    const encoding = $('encoding').value;
    reset(); $('filename').textContent = file.name;
    setHidden('encoding-label', !/\.(txt|log|json|csv|md|markdown)$/i.test(file.name));
    notify(ui.reading); setHidden('cancel', false);
    try {
      const url = blobWorker || 'worker.js';
      const current = new Worker(workerPolicy ? workerPolicy.createScriptURL(url) : url);
      job = current;
      // 回调与本次任务绑定；取消或切换文件后丢弃旧回复。
      current.onmessage = ({data}) => {
        if (current !== job) return;
        if (data.error) {
          const message = typeof data.error === 'string' ? uiMap.get(data.error) : undefined;
          return fail(message ?? ui.unknown);
        }
        try { receive(data.result); } catch { fail(ui.displayError); }
      };
      current.onerror = () => { if (current === job) fail(ui.startError); };
      timer = setTimeout(() => { if (current === job) fail(ui.timeout); }, 30000);
      current.postMessage({name: file.name, bytes: file.bytes, encoding, unsupportedImage: ui.image});
    } catch { fail(ui.startError); }
  }
  function prepare(name, locale) {
    reset(); file = null; $('encoding').value = 'auto';
    if (locale !== undefined || !ui) {
      configure(locale);
    } else {
      $('filename').textContent = ui.title;
      $('encoding').options[0].textContent = ui.auto;
    }
    if (typeof name !== 'string') { fail(ui.invalidName); return false; }
    $('filename').textContent = name;
    return true;
  }
  function readBytes(name, bytes) {
    if (bytes.byteLength > maxBytes) return fail(ui.tooLarge);
    file = {name, bytes: bytes.buffer}; load();
  }
  function openBytes(name, value, locale) {
    if (!prepare(name, locale)) return;
    readBytes(name, new Uint8Array(value));
  }
  function openBase64(name, value, locale) {
    if (!prepare(name, locale)) return;
    if (typeof value !== 'string' || value.length > 4 * Math.ceil(maxBytes / 3)) return fail(ui.tooLarge);
    try { readBytes(name, Uint8Array.from(atob(value), char => char.charCodeAt(0))); }
    catch { reset(); file = null; fail(ui.readError); }
  }
  function installWorkerSource(sourceCode) {
    if (location.protocol !== 'file:' || typeof sourceCode !== 'string') return;
    if (blobWorker) URL.revokeObjectURL(blobWorker);
    blobWorker = URL.createObjectURL(new Blob([sourceCode], {type: 'text/javascript'}));
  }
  function noMatch() {
    match = null;
    // Remove only the highlight so the current page and selection stay in place.
    const hit = $('page').querySelector('mark, td.match');
    if (hit?.matches('mark')) {
      const selection = getSelection();
      const {anchorNode, anchorOffset, focusNode, focusOffset} = selection;
      const parent = hit.parentNode;
      const text = hit.firstChild;
      // Each mark wraps a single text node. Map its two edges to text offsets.
      const endpoint = (node, offset) => node === hit ? [text, offset ? text.length : 0] : [node, offset];
      const restore = parent.contains(anchorNode) || parent.contains(focusNode);
      hit.replaceWith(text);
      if (restore)
        selection.setBaseAndExtent(...endpoint(anchorNode, anchorOffset), ...endpoint(focusNode, focusOffset));
    } else hit?.classList.remove('match');
    notify(ui.noMatch);
  }
  function findNext() {
    const query = $('query').value;
    if (!result) return;
    if (query !== lastQuery) { match = null; lastQuery = query; }
    if (!query) return noMatch();
    let found = false;
    if (result.kind === 'sheet') {
      const cells = sheets().cells;
      const index = match ? cells.indexOf(match) : -1;
      for (let offset = 1; offset <= cells.length; offset++) {
        const cell = cells[(index + offset) % cells.length];
        if (!cell[2].includes(query)) continue;
        match = cell; rowPage = Math.floor(cell[0] / rowCount); colPage = Math.floor(cell[1] / columnCount);
        showGrid(); found = true; break;
      }
    } else if (plain()) {
      let index = result.text.indexOf(query, typeof match === 'number' ? match + 1 : 0);
      if (index < 0) index = result.text.indexOf(query);
      if (index >= 0) { match = index; rowPage = textPage(index); showText(); found = true; }
    } else {
      const fragment = result.fragment.cloneNode(true);
      const walker = document.createTreeWalker(fragment, NodeFilter.SHOW_TEXT);
      let count = 0, first = null, chosen = null;
      for (let node; (node = walker.nextNode()) && !chosen;) {
        for (let pos = node.data.indexOf(query); pos >= 0; pos = node.data.indexOf(query, pos + query.length)) {
          const hit = {node, pos, count: count++};
          if (!first) first = hit;
          if (typeof match !== 'number' || hit.count > match) { chosen = hit; break; }
        }
      }
      const hit = chosen || first;
      if (hit) {
        const range = document.createRange();
        range.setStart(hit.node, hit.pos); range.setEnd(hit.node, hit.pos + query.length);
        range.surroundContents(element('mark')); match = hit.count; found = true;
        showArticle(fragment);
      }
    }
    if (!found) return noMatch();
    $('page').querySelector('mark, .match')?.scrollIntoView({block: 'nearest', inline: 'nearest'});
    notify('');
  }
  $('find').onsubmit = event => { event.preventDefault(); findNext(); };
  $('encoding').onchange = load;
  $('sheet').onchange = () => { rowPage = 0; colPage = 0; match = null; notify(''); draw(); };
  $('source').onclick = () => {
    // 排版和原文高度不同，以文档比例保留进度。长文本按实际分页换算。
    const scroller = document.scrollingElement;
    const progress = scroller ? scroller.scrollTop / Math.max(1, scroller.scrollHeight - scroller.clientHeight) : 0;
    const count = result.text.length ? textPage(result.text.length - 1) + 1 : 1;
    const ratio = source ? (rowPage + progress) / count : progress;
    source = !source;
    match = null;
    rowPage = source ? Math.min(count - 1, Math.floor(ratio * count)) : 0;
    $('source').textContent = source ? ui.formatted : ui.source;
    draw();
    if (scroller) {
      const local = source ? ratio * count - rowPage : ratio;
      scroller.scrollTop = local * Math.max(0, scroller.scrollHeight - scroller.clientHeight);
    }
  };
  $('copy').onclick = async () => {
    try { await navigator.clipboard.writeText(result.text); notify(ui.copied); }
    catch { const range = document.createRange(); range.selectNodeContents($('page')); getSelection().removeAllRanges(); getSelection().addRange(range); notify(ui.selected); }
  };
  $('cancel').onclick = () => { stop(); notify(ui.cancelled); };
  $('previous').onclick = () => { rowPage--; draw(); };
  $('next').onclick = () => { rowPage++; draw(); };
  $('left').onclick = () => { colPage--; draw(); };
  $('right').onclick = () => { colPage++; draw(); };
  globalThis.AegisFiles = {setLocale, openBytes, openBase64, installWorkerSource};
  if (parent !== window) {
    addEventListener('message', event => {
      if (event.origin !== chromiumOrigin || event.source !== parent) return;
      const data = event.data;
      if (data?.type === 'aegis-file-locale' && !file) setLocale(data.locale);
      if (data?.type === 'aegis-file-open' && data.bytes instanceof ArrayBuffer) openBytes(data.name, data.bytes, data.locale);
      if (data?.type === 'aegis-file-ready-request') {
        if (!ui) { configure(data.locale); notify(ui.choose); }
        parent.postMessage({type: 'aegis-file-ready'}, chromiumOrigin);
      }
    });
    parent.postMessage({type: 'aegis-file-ready'}, chromiumOrigin);
  }
  addEventListener('pagehide', () => { stop(); if (blobWorker) URL.revokeObjectURL(blobWorker); });
})();
