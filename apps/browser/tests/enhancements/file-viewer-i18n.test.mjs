// Copyright 2026 GCSA
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';
import {JSDOM} from 'jsdom';

const root = new URL('../../overlay/chrome/browser/resources/aegis/file_viewer/', import.meta.url);
const read = path => readFileSync(new URL(path, root), 'utf8');
const locales = 'de en es fr id it ja ko ms pt th vi zh-Hans zh-Hant'.split(' ');
const {resolve} = vm.runInNewContext(read('i18n.js') + '\nAegisFileI18n');
const {resolveFilesLocale} = await import('data:text/javascript,' + encodeURIComponent(read('../files_i18n.js')));

test('reader resolves app language variants, explicit scripts and English fallback', () => {
  for (const [input, expected] of [
    ['DE_de', 'de'], ['pt-BR', 'pt'], ['en-HK', 'en'], ['es-419', 'es'], ['id-ID', 'id'],
    ['zh', 'zh-Hans'], ['zh_CN', 'zh-Hans'], ['zh-SG', 'zh-Hans'], ['zh-Hans-HK', 'zh-Hans'],
    ['ZH_tw', 'zh-Hant'], ['zh-MO', 'zh-Hant'], ['zh-HK', 'zh-Hant'], ['zh_Hant_CN', 'zh-Hant'],
    ['zh-Hant-HK', 'zh-Hant'], ['ru', 'en'], ['__proto__', 'en'], ['', 'en'], [null, 'en'],
  ]) {
    assert.equal(resolve(input).lang, expected, input);
    assert.equal(resolveFilesLocale(input).lang, expected, input);
  }
});

test('trusted page has complete local resources for each reader language', () => {
  const source = read('../files.js');
  assert.match(source, /import '\/strings\.m\.js';/);
  assert.match(source, /import \{resolveFilesLocale\} from '\.\/files_i18n\.js';/);
  assert.doesNotMatch(source, /enhancements_shared|file_viewer\//);
  const keys = [...new Set([...source.matchAll(/\bui\.(\w+)/g)].map(match => match[1]))].sort();
  for (const locale of locales) {
    const {lang, messages} = resolveFilesLocale(locale);
    assert.equal(lang, locale);
    assert.deepEqual(Object.keys(messages).sort(), keys);
    for (const key of keys) assert.ok(messages[key].trim(), locale + '/' + key);
    for (const key of ['title', 'reading', 'tooLarge']) assert.equal(messages[key], resolve(locale).messages[key]);
    assert.match(messages.localTooLarge, /20 MiB/);
  }
});

test('every locale covers all reader keys, placeholders and parser diagnostics', () => {
  const english = resolve('en').messages;
  const parser = read('parser.js');
  const diagnostics = [...parser.matchAll(/fail\('([a-zA-Z]+)'/g)].map(match => match[1]);
  const keys = [...read('viewer.js').matchAll(/\bui\.(\w+)/g)].map(match => match[1]);
  for (const key of [...diagnostics, ...keys, 'component', 'unknown', 'encrypted']) assert.ok(english[key], key);
  const tokens = value => value.match(/\{\w+\}|\d+ MiB/g) || [];
  for (const locale of locales) {
    const {lang, messages} = resolve(locale);
    assert.equal(lang, locale);
    assert.deepEqual(Object.keys(messages).sort(), Object.keys(english).sort());
    for (const [key, value] of Object.entries(messages)) {
      assert.ok(value.trim(), locale + '/' + key);
      assert.deepEqual(tokens(value), tokens(english[key]), locale + '/' + key);
      if (!['ja', 'zh-Hans', 'zh-Hant'].includes(locale)) assert.doesNotMatch(value, /\p{Script=Han}/u);
    }
  }
});

function viewer(t, embedded = false) {
  const w = new JSDOM(read('viewer.html'), {runScripts: 'outside-only', url: 'file:///viewer.html'}).window;
  t.after(() => w.close());
  const $ = id => w.document.getElementById(id);
  const jobs = [], replies = [];
  if (embedded) w.parent = {postMessage: (data, origin) => replies.push([data.type, origin])};
  w.TextDecoder = TextDecoder;
  w.HTMLElement.prototype.scrollIntoView = () => {};
  w.Worker = class {
    postMessage(data) { this.input = data; jobs.push(this); }
    terminate() { this.stopped = true; }
    reply(data) { this.onmessage({data}); }
  };
  for (const script of w.document.scripts) w.eval(read(script.getAttribute('src')));
  return {w, $, jobs, replies};
}

test('only the trusted parent configures the idle reader and opens documents', t => {
  const {w, $, jobs, replies} = viewer(t, true);
  const send = (data, origin = 'chrome://aegis', source = w.parent) =>
    w.dispatchEvent(new w.MessageEvent('message', {data, origin, source}));
  const request = {type: 'aegis-file-ready-request', locale: 'zh-HK'};
  const open = {type: 'aegis-file-open', name: '文件预览.txt', bytes: new w.ArrayBuffer(0), locale: 'fr-CA'};
  for (const data of [request, open]) {
    send(data, 'https://invalid.example');
    send(data, 'chrome://aegis', w);
  }
  assert.equal(jobs.length, 0);
  assert.equal(replies.length, 1);
  send(request);
  assert.equal(w.document.title, '檔案預覽');
  assert.equal($('status').textContent, '請選擇要預覽的檔案。');
  assert.deepEqual(replies, Array(2).fill(['aegis-file-ready', 'chrome://aegis']));
  send(open);
  send(request);
  assert.equal($('filename').textContent, open.name);
  assert.equal($('status').textContent, 'Lecture en cours…');
  assert.equal(w.document.documentElement.lang, 'fr');
  $('cancel').click();
  assert.ok(jobs[0].stopped);
  jobs[0].reply({error: 'encrypted'});
  assert.equal($('status').textContent, 'Lecture annulée.');
});

test('iOS base64 opening applies all 14 languages to controls and live messages without changing text', async t => {
  const {w, $, jobs} = viewer(t);
  $('filename').hidden = true;
  const text = '工作表\n复制文本\n文件预览\n{encoding}';
  let copied;
  w.navigator.clipboard = {writeText(value) { copied = value; }};
  for (const locale of locales) {
    const ui = resolve(locale).messages;
    w.AegisFiles.openBase64('查找内容.txt', Buffer.from(text).toString('base64'), locale);
    assert.equal(w.document.documentElement.lang, locale);
    assert.equal(w.document.title, ui.title);
    assert.equal($('status').textContent, ui.reading);
    assert.equal($('filename').textContent, '查找内容.txt');
    assert.ok($('filename').hidden);
    assert.equal($('query').placeholder, ui.query);
    assert.equal($('query').getAttribute('aria-label'), ui.query);
    assert.equal($('sheet-tools').getAttribute('aria-label'), ui.sheet);
    assert.equal($('pages').getAttribute('aria-label'), ui.pages);
    for (const id of ['copy', 'cancel', 'source', 'previous', 'next', 'left', 'right']) assert.equal($(id).textContent, ui[id]);
    assert.equal($('find-next').textContent, ui.find);
    assert.equal($('encoding-name').textContent, ui.encoding);
    assert.equal($('sheet-name').textContent, ui.sheet);
    assert.equal($('encoding').options[0].textContent, ui.auto);
    const job = jobs.at(-1);
    assert.equal(job.input.unsupportedImage, ui.image);
    assert.equal(new TextDecoder().decode(job.input.bytes), text);
    job.reply({result: {kind: 'text', text, encoding: 'utf-8'}});
    assert.equal($('encoding').options[0].textContent, ui.detected.replace('{encoding}', 'UTF-8'));
    assert.equal($('page').textContent, text);
    $('query').value = '查找下一个';
    $('find-next').click();
    assert.equal($('query').value, '查找下一个');
    assert.equal($('status').textContent, ui.noMatch);
    $('query').value = '工作表';
    $('find-next').click();
    assert.equal(w.document.querySelector('mark').textContent, '工作表');
    await $('copy').onclick();
    assert.equal(copied, text);
    assert.equal($('status').textContent, ui.copied);
  }
});

function checkTextPage($, current, total, text) {
  assert.equal($('position').textContent, current + ' / ' + total);
  assert.equal($('pages').hidden, total === 1);
  assert.equal($('previous').disabled, current === 1);
  assert.equal($('next').disabled, current === total);
  assert.equal($('page').querySelector('pre').textContent, text);
}

function find($, query) {
  $('query').value = query;
  $('find-next').click();
}

test('a final emoji spanning the first or a later boundary never adds an empty page', t => {
  const {w, $, jobs} = viewer(t);
  const first = 'x'.repeat(32767) + '😀';
  const second = 'y'.repeat(32766) + '😀';
  for (const parts of [[first], [first, second], [first, second, 'Z']]) {
    w.AegisFiles.openBytes('pages.txt', [], 'en');
    jobs.at(-1).reply({result: {kind: 'text', text: parts.join('')}});
    for (const [i, part] of parts.entries()) {
      if (i) $('next').click();
      checkTextPage($, i + 1, parts.length, part);
    }
    $('next').click();
    checkTextPage($, parts.length, parts.length, parts.at(-1));
    for (let i = parts.length - 2; i >= 0; i--) {
      $('previous').click();
      checkTextPage($, i + 1, parts.length, parts[i]);
    }
    for (const i of [0, 1, 0]) {
      find($, '😀');
      const index = Math.min(i, parts.length - 1);
      checkTextPage($, index + 1, parts.length, parts[index]);
      assert.equal($('page').querySelector('mark').textContent, '😀');
    }
  }
});

test('encoding changes reset the page and recompute the final boundary', t => {
  const {w, $, jobs} = viewer(t);
  const first = 'x'.repeat(32767) + '😀';
  w.AegisFiles.openBytes('pages.txt', [], 'en');
  jobs[0].reply({result: {kind: 'text', text: first + 'Z'}});
  find($, 'Z');
  checkTextPage($, 2, 2, 'Z');
  $('encoding').value = 'utf-8';
  $('encoding').onchange();
  assert.equal(jobs[1].input.encoding, 'utf-8');
  jobs[1].reply({result: {kind: 'text', text: first}});
  checkTextPage($, 1, 1, first);
  assert.equal($('query').value, '');
  assert.equal($('page').querySelector('mark'), null);
});

test('text pages mark only the visible part of the submitted match and keep selection exact', async t => {
  const {w, $, jobs} = viewer(t);
  const text = 'x'.repeat(32767) + 'ABCDyyyy';
  w.AegisFiles.openBytes('pages.txt', [], 'it');
  jobs[0].reply({result: {kind: 'text', text}});
  const page = $('page');
  $('query').value = 'ABCD';
  $('find-next').click();
  const first = page.textContent;
  assert.equal(page.querySelector('mark').textContent, 'A');
  assert.equal(first, text.slice(0, 32768));
  await $('copy').onclick();
  assert.equal($('status').textContent, resolve('it').messages.selected);
  assert.equal(w.getSelection().toString(), first);

  $('query').value = 'ABCDyyyy';
  $('next').click();
  assert.equal(page.querySelector('mark').textContent, 'BCD');
  assert.equal(first + page.textContent, text);
  $('previous').click();
  assert.equal(page.querySelector('mark').textContent, 'A');
  $('find-next').click();
  $('next').click();
  assert.equal(page.querySelector('mark').textContent, 'BCDyyyy');
  assert.equal(first + page.textContent, text);
});

test('find-next advances and wraps across a page boundary adjusted for a surrogate pair', t => {
  const {w, $, jobs} = viewer(t);
  const text = 'x'.repeat(32767) + '😀AB..😀AB';
  w.AegisFiles.openBytes('pages.txt', [], 'en');
  jobs[0].reply({result: {kind: 'text', text}});
  const page = $('page');
  $('query').value = '😀AB';
  $('find-next').click();
  const first = page.textContent;
  assert.equal(page.querySelector('mark').textContent, '😀');
  assert.equal(first, text.slice(0, 32769));
  $('next').click();
  assert.equal(page.querySelector('mark').textContent, 'AB');
  assert.equal(first + page.textContent, text);
  $('find-next').click();
  assert.equal(page.querySelector('mark').textContent, '😀AB');
  assert.equal(page.textContent, 'AB..😀AB');
  $('find-next').click();
  assert.equal($('position').textContent, '1 / 2');
  assert.equal(page.querySelector('mark').textContent, '😀');
  $('query').value = 'AB';
  $('find-next').click();
  assert.equal($('position').textContent, '2 / 2');
  assert.equal(page.querySelector('mark').textContent, 'AB');
  $('previous').click();
  assert.equal(page.querySelector('mark'), null);
});

test('clearing a first-page hit preserves the selected text and restarts find-next', t => {
  const {w, $, jobs} = viewer(t);
  const text = 'hit then hit';
  w.AegisFiles.openBytes('first.txt', [], 'en');
  jobs[0].reply({result: {kind: 'text', text}});
  for (const query of ['notfound', '']) {
    find($, 'hit');
    const mark = $('page').querySelector('mark');
    assert.equal(mark.previousSibling.textContent, '');
    w.getSelection().setBaseAndExtent(mark.firstChild, 1, mark.firstChild, 3);
    find($, query);
    checkTextPage($, 1, 1, text);
    assert.equal($('page').querySelector('mark'), null);
    assert.equal(w.getSelection().toString(), 'it');
    assert.equal($('status').textContent, resolve('en').messages.noMatch);
  }
});

test('failed and empty searches clear clipped hits without moving the page or selection', async t => {
  const {w, $, jobs} = viewer(t);
  const first = 'x'.repeat(32767) + 'A', second = 'BCDyyyy';
  w.AegisFiles.openBytes('pages.txt', [], 'it');
  jobs[0].reply({result: {kind: 'text', text: first + second}});
  for (const query of ['notfound', '']) {
    find($, 'ABCD');
    assert.equal($('status').textContent, '');
    assert.equal($('page').querySelector('mark').textContent, 'A');
    $('next').click();
    assert.equal($('page').querySelector('mark').textContent, 'BCD');
    await $('copy').onclick();
    find($, query);
    checkTextPage($, 2, 2, second);
    assert.equal(w.getSelection().toString(), second);
    assert.equal($('page').querySelector('mark'), null);
    assert.equal($('status').textContent, resolve('it').messages.noMatch);
    $('previous').click();
    checkTextPage($, 1, 2, first);
    assert.equal($('page').querySelector('mark'), null);
    assert.equal($('status').textContent, resolve('it').messages.noMatch);
  }
});

test('failed and empty searches clear the cell hit on the selected sheet and grid page', t => {
  const {w, $, jobs} = viewer(t);
  w.AegisFiles.openBytes('pages.xlsx', [], 'en');
  jobs[0].reply({result: {kind: 'sheet', sheets: [
    {name: 'First', rows: 1, columns: 1, cells: [[0, 0, 'notfound']]},
    {name: 'Second', rows: 81, columns: 17, cells: [[80, 16, 'target']]},
  ]}});
  $('sheet').selectedIndex = 1;
  $('sheet').onchange();
  for (const query of ['notfound', '']) {
    find($, 'target');
    assert.equal($('page').querySelector('td.match').textContent, 'target');
    assert.equal($('status').textContent, '');
    find($, query);
    assert.equal($('sheet').selectedIndex, 1);
    assert.equal($('position').textContent, '2 / 2 · From column Q');
    assert.equal($('previous').disabled, false);
    assert.equal($('next').disabled, true);
    assert.equal($('left').disabled, false);
    assert.equal($('right').disabled, true);
    assert.equal($('page').textContent, 'RowQ81target');
    assert.equal($('page').querySelector('.match'), null);
    assert.equal($('status').textContent, resolve('en').messages.noMatch);
  }
});

test('rendered Markdown clears stale hits and source toggles keep exact emoji pages', t => {
  const {w, $, jobs} = viewer(t);
  const first = '**hit**' + 'x'.repeat(32761), second = 'y'.repeat(32767) + '😀';
  const markupBytes = new TextEncoder().encode('<p><strong>hit</strong> then hit</p>');
  w.AegisFiles.openBytes('pages.md', [], 'en');
  jobs[0].reply({result: {kind: 'markdown', text: first + second, markupBytes}});
  for (const query of ['notfound', '']) {
    for (const selector of ['strong mark', 'p > mark', 'strong mark']) {
      find($, 'hit');
      assert.equal($('page').querySelector(selector).textContent, 'hit');
    }
    w.getSelection().selectAllChildren($('page').querySelector(query ? 'mark' : 'strong'));
    find($, query);
    assert.equal($('page').querySelector('mark'), null);
    assert.equal($('page').textContent, 'hit then hit');
    assert.equal(w.getSelection().toString(), 'hit');
    assert.equal($('status').textContent, resolve('en').messages.noMatch);
    $('source').click();
    checkTextPage($, 1, 2, first);
    find($, '😀');
    checkTextPage($, 2, 2, second);
    assert.equal($('page').querySelector('mark').textContent, '😀');
    $('source').click();
    assert.equal($('pages').hidden, true);
    assert.equal($('page').querySelector('mark'), null);
    assert.equal($('page').textContent, 'hit then hit');
  }
});

test('sheet names, cells, markup and source stay verbatim while reader annotations change', t => {
  const {w, $, jobs} = viewer(t);
  w.AegisFiles.openBytes('工作表.xlsx', [], 'en');
  jobs.at(-1).reply({result: {kind: 'sheet', sheets: [
    {name: '工作表', cells: [[0, 0, '复制文本', false], [0, 16, '=1+2', true]], rows: 1, columns: 17},
    {name: '下一页', cells: [], rows: 0, columns: 0},
  ]}});
  assert.equal($('sheet').options[0].textContent, '工作表');
  assert.equal(w.document.querySelector('th').textContent, 'Row');
  assert.equal(w.document.querySelector('td').textContent, '复制文本');
  $('right').click();
  assert.equal($('position').textContent, '1 / 1 · From column Q');
  assert.equal(w.document.querySelector('td').textContent, '=1+2 (Result not saved in file)');
  $('sheet').selectedIndex = 1;
  $('sheet').onchange();
  assert.equal($('page').textContent, 'This sheet is empty.');
  w.AegisFiles.openBytes('查看原文.md', [], 'en');
  const markupBytes = new TextEncoder().encode('<p>复制文本<img alt="图片格式不受支持"></p>');
  jobs.at(-1).reply({result: {kind: 'markdown', text: '**复制文本**', markupBytes}});
  assert.equal($('page').textContent, '复制文本');
  assert.equal(w.document.querySelector('img').alt, '图片格式不受支持');
  $('source').click();
  assert.equal($('source').textContent, 'View formatted text');
  assert.equal($('page').textContent, '**复制文本**');
  $('source').click();
  assert.equal($('source').textContent, 'View source');
});

test('worker reports only parser codes or safe fallbacks, including third-party errors', async t => {
  const {w, $, jobs} = viewer(t);
  const worker = vm.createContext({TextDecoder, Uint8Array, DataView});
  worker.self = worker;
  worker.postMessage = data => jobs.at(-1).reply(data);
  vm.runInContext(read('parser.js'), worker);
  vm.runInContext(read('worker.js'), worker);
  worker.XLSX = {read() { throw new Error('秘密内容'); }};
  const ole = [208, 207, 17, 224, 161, 177, 26, 225];
  for (const [name, bytes, key] of [
    ['a.csv', [34], 'quote'], ['b.csv', [34, 34, 97], 'delimiter'], ['c.txt', [0], 'binary'],
    ['d.xlsx', [], 'invalidFile'], ['e.xlsx', ole, 'encrypted'], ['f.xls', ole, 'unknown'],
  ]) {
    w.AegisFiles.openBytes(name, bytes, 'de');
    await worker.onmessage({data: jobs.at(-1).input});
    assert.equal($('status').textContent, resolve('de').messages[key]);
  }
  for (const error of ['秘密内容', '__proto__', 'constructor']) {
    w.AegisFiles.openBytes('file.txt', [], 'en');
    jobs.at(-1).reply({error});
    assert.equal($('status').textContent, resolve('en').messages.unknown);
  }
  w.AegisFiles.openBase64('file.txt', '!', 'es');
  assert.equal($('status').textContent, resolve('es').messages.readError);
});

test('Chromium localizes its trusted controls and sends the full app locale with both messages', async t => {
  const origin = 'chrome-untrusted://aegis-files';
  for (const [locale, title] of [
    ['zh_HK', '打開檔案'], ['zh-CN', '打开文件'], ['de-DE', 'Datei öffnen'], ['ru-RU', 'Open file'],
  ]) {
    const {lang, messages: ui} = resolveFilesLocale(locale);
    const w = new JSDOM(read('../files.html'), {runScripts: 'outside-only', url: 'chrome://aegis/files.html#token'}).window;
    t.after(() => w.close());
    const $ = id => w.document.getElementById(id);
    const frame = $('reader');
    const sent = [];
    frame.contentWindow.postMessage = (data, target, transfer) => sent.push({data, target, transfer});
    w.loadTimeData = {getString: key => { assert.equal(key, 'aegisLocale'); return locale; }};
    w.sendWithPromise = async () => ({name: '打开文件.txt', base64: 'QQ=='});
    w.resolveFilesLocale = resolveFilesLocale;
    w.eval(read('../files.js').replace(/^import .*;$/gm, ''));
    assert.equal($('notice').textContent, ui.reading);
    await new Promise(done => setImmediate(done));
    assert.equal(w.document.documentElement.lang, lang);
    assert.equal(w.document.title, title);
    assert.equal($('file-tools').getAttribute('aria-label'), ui.files);
    for (const id of ['local-label', 'system-picker']) assert.equal($(id).textContent, title);
    for (const id of ['external', 'original', 'native']) assert.equal($(id).textContent, ui[id]);
    assert.equal(frame.title, ui.title);
    const ready = (source, sender) => w.dispatchEvent(new w.MessageEvent('message', {
      source, origin: sender, data: {type: 'aegis-file-ready'},
    }));
    ready(w, origin);
    ready(frame.contentWindow, 'https://invalid.example');
    assert.ok(sent.length && sent.every(({data}) => data.type === 'aegis-file-ready-request'));
    ready(frame.contentWindow, origin);
    assert.ok(sent.every(({data, target}) => target === origin && data.locale === locale));
    const {data, transfer} = sent.at(-1);
    assert.equal(data.type, 'aegis-file-open');
    assert.equal(data.name, '打开文件.txt');
    assert.equal(transfer[0], data.bytes);
    assert.deepEqual([...new Uint8Array(data.bytes)], [65]);
    for (const [error, expected] of [
      ['expired', ui.expired], ['too-large', ui.tooLarge], ['unreadable', ui.unreadable], ['constructor', ui.readError],
    ]) {
      w.sendWithPromise = async () => ({error});
      w.dispatchEvent(new w.Event('hashchange'));
      await new Promise(done => setImmediate(done));
      assert.equal($('notice').textContent, expected);
    }
  }
});

test('encoding retries, clipboard fallback and file guards keep the selected language', async t => {
  const {w, $, jobs} = viewer(t);
  const ui = resolve('it').messages;
  w.AegisFiles.openBytes(null, [], 'it');
  assert.equal($('status').textContent, ui.invalidName);
  w.AegisFiles.openBytes('big.txt', new w.ArrayBuffer(20 * 1024 * 1024 + 1), 'it');
  assert.equal($('status').textContent, ui.tooLarge);
  assert.equal(jobs.length, 0);
  w.AegisFiles.openBytes('自动.txt', [65], 'it');
  jobs[0].reply({error: 'decode'});
  assert.equal($('status').textContent, ui.decode);
  $('encoding').value = 'gb18030';
  $('encoding').onchange();
  assert.equal(jobs[1].input.encoding, 'gb18030');
  assert.equal(jobs[1].input.name, '自动.txt');
  jobs[1].reply({result: {kind: 'text', text: 'A', encoding: 'gb18030'}});
  await $('copy').onclick();
  assert.equal($('status').textContent, ui.selected);
  assert.equal(w.getSelection().toString(), 'A');
});
