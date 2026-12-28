// Copyright 2026 GCSA
import assert from 'node:assert/strict';
import test from 'node:test';
import {runInContext} from 'node:vm';
import {JSDOM} from 'jsdom';
import ts from 'typescript';
import {patchedResources} from './patch-resources.mjs';

const editor = 'chrome/browser/resources/aegis_agent/reading_workspace.ts';
const core = 'chrome/browser/ui/webui/aegis_agent/reading_workspace.cc';
const java = 'chrome/android/java/src/org/chromium/chrome/browser/settings/';
const dialog = java + 'AegisSettings.java';
const menu = java + 'AegisSettingsCatalog.java';
const files = patchedResources('patches-android', [editor, core, dialog, menu],
  '-feat-reading-workspace-145.patch');

function open(t) {
  const dom = new JSDOM('<body data-page-translation="model"><input id="reading-group">' +
    '<div id="reading-draft"></div>', {runScripts: 'outside-only'});
  const w = dom.window;
  t.after(() => w.close());
  w.loadTimeData = {getString: key => key, getStringF: (key, n) => key + n};
  const code = files.get(editor).replace(/^import .*;$/gm, '').replace(/^export /gm, '');
  const script = ts.transpileModule(code, {compilerOptions: {target: ts.ScriptTarget.ES2022}}).outputText;
  const Reader = runInContext(script + '\nReadingWorkspace;', dom.getInternalVMContext(), {filename: editor});
  const sent = [];
  const workspace = Object.assign(Object.create(Reader.prototype), {
    run: command => sent.push(command), canTranslate: true, edits: new Map(),
    model: 'local', destination: 'http://127.0.0.1:8080/v1',
  });
  return {w, workspace, sent, draft: w.document.querySelector('#reading-draft')};
}

test('Android 预览分段、服务和目标语言，展开与选择都不发送，一次授权仅允许一次请求', t => {
  const {w, workspace, sent, draft} = open(t);
  const paragraphs = ['<img src=x>', 'Children under 12 enter free.'];
  const record = {id: 'id1', kind: 'web', url: 'https://example.invalid/', text: paragraphs.join('\n'),
    paragraphs, note: '', quote: '', group: '', translation: []};
  draft.append(workspace.editor(record, true));
  assert.equal(w.document.title, 'AegisTranslationReady');
  assert.match(draft.querySelector('summary').textContent, /2$/);
  assert.equal(draft.querySelector('details').open, false);
  draft.querySelector('summary').click();
  assert.equal(draft.querySelector('details').open, true);
  assert.equal(draft.querySelector('img'), null);
  assert.equal(draft.querySelector('pre').textContent, paragraphs.join('\n\n'));
  assert.equal(draft.querySelector('bdi').textContent, workspace.destination);
  const language = draft.querySelector('select');
  language.value = 'zh-TW';
  language.dispatchEvent(new w.Event('change'));
  assert.equal(sent.length, 0);
  const section = draft.querySelector('.reading-editor');
  for (let i = 0; i < 2; ++i) section.dispatchEvent(new w.Event('aegis-send'));
  assert.deepEqual(JSON.parse(JSON.stringify(sent)), [{op: 'translate', id: record.id,
    language: 'zh-TW', destination: workspace.destination, model: workspace.model}]);
});

test('Android 表单和隐私阻止时不发送，缺模型时显示设置入口', t => {
  const {w, workspace, sent, draft} = open(t);
  for (const error of ['translation_form', 'translation_protected']) {
    workspace.showPageOptions(error);
    assert.equal(draft.querySelectorAll('button').length, 1);
    draft.querySelector('button').click();
    assert.equal(w.document.title, 'AegisTranslationLocal');
  }
  workspace.showPageOptions('translation_setup');
  assert.equal(draft.querySelectorAll('button').length, 2);
  draft.querySelector('button').click();
  assert.equal(w.document.title, 'AegisTranslationSetup');
  assert.equal(sent.length, 0);
  assert.match(files.get(core), /passwords > 0 \|\| forms > 0 \|\| frames > 1[\s\S]+?"translation_form"[\s\S]+?return;/);
});

test('Android 原生授权限定为当前来源，显示原文不再弹出确认列表', () => {
  const source = files.get(dialog);
  assert.match(source, /new CheckBox\(browser\)/);
  assert.match(source, /send\.setEnabled\(false\)/);
  assert.match(source, /!consent\.isChecked\(\) \|\| !current\.getAsBoolean\(\)[\s\S]+?aegis-send/);
  assert.match(source, /frame == source\.getMainFrame\(\) && url\.equals\(tab\.getUrl\(\)\.getSpec\(\)\)/);
  const choose = files.get(menu).split('void choosePageTranslation(')[1].split('String[] names = methods')[0];
  assert.match(choose, /aegisPageTranslation\?\.restore\(\)/);
  assert.doesNotMatch(choose, /AlertDialog/);
});

test('Android 默认云服务缺密钥时引导配置，自定义免密地址可继续，失败仍可切换本机', t => {
  const {draft, workspace, sent, w} = open(t);
  const native = files.get(core);
  assert.match(native, /destination == aegis::DefaultModelBaseUrl\(\*provider\) &&\s*!core->HasModelApiKey/);
  workspace.showPageOptions('translation_failed');
  const [settings, local] = draft.querySelectorAll('button');
  settings.click();
  assert.equal(w.document.title, 'AegisTranslationSetup');
  local.click();
  assert.equal(w.document.title, 'AegisTranslationLocal');
  assert.equal(sent.length, 0);
});

function openPage(t, html) {
  const dom = new JSDOM(html, {url: 'https://example.invalid/', runScripts: 'outside-only'});
  t.after(() => dom.window.close());
  const w = dom.window;
  w.TextEncoder = TextEncoder;
  w.Element.prototype.checkVisibility = () => true;
  const code = files.get(core).split('kPageText[] = R"js(')[1].split(')js";')[0];
  const capture = runInContext(code, dom.getInternalVMContext(), {filename: core});
  return {w, capture};
}

function passageTranslator(t) {
  const {w, capture} = openPage(t, '<p></p>');
  const p = w.document.querySelector('p');
  return (source, output, language = 'zh-CN') => {
    p.textContent = source;
    assert.equal(capture('qa')[0], source);
    assert.equal(w.aegisPageTranslation.apply('qa', [output], language), true);
    const result = p.textContent;
    w.aegisPageTranslation.restore();
    assert.equal(p.textContent, source);
    return result;
  };
}

test('Android 不把跨标签的通行条件改写成设施', t => {
  for (const dynamic of [true, false]) {
    const flex = openPage(t, '<p style="display:flex"><span style="display:block">The museum map shows accessible exits</span></p>');
    const qualify = () => flex.w.document.querySelector('p').insertAdjacentHTML('beforeend',
        '<span translate=no> that your wristband can unlock.</span>');
    if (!dynamic) qualify();
    assert.equal(flex.capture('flex').length, 1);
    if (dynamic) qualify();
    assert.equal(flex.w.aegisPageTranslation.apply('flex', ['可进入的出口'], 'zh-CN'), true);
    assert.equal(flex.w.document.querySelector('span').textContent, '可进入的出口');
  }
  const filtered = openPage(t, '<p><span translate=no>For registered users, </span>the museum map shows accessible exits.</p>' +
      '<p>The museum map shows accessible exits<span class="notranslate"> in your access zone.</span></p>');
  assert.deepEqual(Array.from(filtered.capture('safe')), ['the museum map shows accessible exits.', 'The museum map shows accessible exits']);
  assert.equal(filtered.w.aegisPageTranslation.apply('safe', ['可进入的出口。', '可进入的出口'], 'zh-CN'), true);
  assert.equal(filtered.w.document.body.textContent, 'For registered users, 可进入的出口。可进入的出口 in your access zone.');
  for (const tag of ['strong', 'span']) {
    const {w, capture} = openPage(t, '<p>The museum map shows accessible exits <' + tag +
        '>in your access zone.</' + tag + '></p><p>For registered users, <' + tag +
        '>the museum map shows accessible exits.</' + tag + '></p><p>The museum has accessible exits.</p>');
    assert.equal(capture('split').length, 5);
    assert.equal(w.aegisPageTranslation.apply('split', ['可进入的出口', '在所选区域。', '对注册用户，',
        '可进入的出口。', '可进入的出口。'], 'zh-CN'), true);
    assert.deepEqual(Array.from(w.document.querySelectorAll('p'), p => p.textContent.trim()),
      ['可进入的出口 在所选区域。', '对注册用户， 可进入的出口。', '无障碍出口。']);
  }
});

test('Android 在原页消除单一儿童年龄歧义，兼顾简繁，保留金额、区间和排除语义', t => {
  const translated = passageTranslator(t);
  const article = 'Tickets cost $18.50 per adult. Children under 12 enter free.';
  const output = '成人票价为每张18.50美元，12岁以下儿童免费入场。';
  const expected = '成人票价为每张18.50美元，未满12岁的儿童免费入场。';
  assert.equal(translated(article, output), expected);
  assert.equal(translated('Kids under 8 ride free.', '8 歲以下的兒童免費乘車。', 'zh-TW'),
    '未滿8歲的兒童免費乘車。');
  for (const [source, text] of [
    ['Children 12 and under enter free.', '12岁以下儿童免费入场。'],
    ['No children under 12 may enter.', '12岁以下儿童不得入场。'],
    ['Children under 12 may not enter.', '12岁以下儿童不得入场。'],
    ['Everyone except children under 12 may enter.', '除12岁以下儿童外均可入场。'],
    ['Children under 12 enter free except on Sundays.', output],
    ['Children under 12 and over 6 enter free.', '6至12岁以下儿童免费入场。'],
    ['Children under 12 enter free. Kids under 8 travel free.', output],
    ['Children under 12 months travel free.', output],
    ['Children under $12 enter free.', output],
    ['Tickets under 12 enter a lottery.', output],
    [article, '112岁以下儿童免费入场。'],
    [article, '12岁以下儿童免费，18岁以上收费。'],
    [article, '12歲以下兒童免費入場。'],
    [article, expected],
  ]) assert.equal(translated(source, text), text, source);
  assert.equal(translated(article, output, 'en'), output);
  assert.equal(translated(article, output, null), output);
  assert.equal(translated('Accessible route map and accessible exits',
      '可访问的路线图和可进入的出口'), '无障碍路线图和无障碍出口');
  for (const source of ['The network lists an accessible route map.', 'The museum has no accessible route map.',
    'The museum publishes a publicly accessible route map at https://example.org/map.pdf.',
    'The museum app offers a member-accessible route map.',
    'The museum has a non-accessible route map.', 'The museum offers an accessible route map file.', 'The museum website lists an accessible route map.']) {
    assert.equal(translated(source, '可访问的路线图'), '可访问的路线图', source);
  }
  assert.equal(translated('Ask at the entrance for an accessible route map.', '可訪問的路線圖', 'zh-TW'),
    '無障礙路線圖');
  assert.equal(translated('The museum map shows accessible exits and non-slip ramps.', '可进入的出口'), '无障碍出口');
  assert.equal(translated('The museum shows accessible exits and wheelchair-accessible restrooms.',
    '可进入的出口'), '无障碍出口');
  assert.equal(translated('The museum app offers a freely accessible route map for non-members.',
    '非会员也可访问的路线图'), '非会员也可访问的路线图');
  assert.equal(translated('The museum map shows accessible exits. The lift is unavailable.',
    '可进入的出口。电梯暂时不可用。'), '无障碍出口。电梯暂时不可用。');
  assert.equal(translated('The museum app offers a publicly and anonymously accessible route map.',
    '任何人无需登录即可访问的路线图'), '任何人无需登录即可访问的路线图');
  assert.equal(translated('The museum publicly announced accessible exits.', '可进入的出口'), '无障碍出口');
  assert.equal(translated('Museum staff share information freely and supply accessible route maps at the entrance.',
    '可存取的路線圖', 'zh-TW'), '無障礙路線圖');
  assert.equal(translated('The museum map shows accessible exits.', '可存取的出口', 'zh-TW'), '無障礙出口');
  const staff = '綠色標出可存取的出口，紅色標出僅員工可進入的出口';
  assert.equal(translated('The museum marks accessible exits in green and staff-only exits in red.',
    staff, 'zh-TW'), staff);
  const mixed = '绿色标出可进入的出口，红色标出不可进入的出口';
  assert.equal(translated('The museum marks accessible exits in green and blocked exits in red.', mixed), mixed);
  assert.equal(translated('Accessible exits', '可进入的出口'), '可进入的出口');
  assert.equal(translated('Accessible file', '可访问的文件'), '可访问的文件');
  // 原结果在 64 KiB 边缘时仍保留模型输出，不因措辞修正而扩大上限。
  const long = output + 'x'.repeat(65536 - Buffer.byteLength(JSON.stringify([output])));
  assert.equal(translated(article, long) === long, true);
});

test('Android 场馆出口和路线图受门禁、资格或账户限制时保留原译', t => {
  const translated = passageTranslator(t);
  for (const [source, text, language] of [
    ['The museum app shows accessible exits based on your badge permissions.',
      '博物馆应用根据您的门禁卡权限显示可进入的出口。'],
    ['The museum lists accessible route maps for eligible visitors only.',
      '博物馆列出仅符合资格的游客可访问的路线图。'],
    ['The museum shows accessible exits according to your account level.',
      '博物館依您的帳戶等級顯示可進入的出口。', 'zh-TW'],
    ['Your membership determines which accessible route maps the museum displays.',
      '會員資格決定博物館顯示哪些可存取的路線圖。', 'zh-TW'],
    ['Accessible route maps and accessible exits depend on your access rights.',
      '可访问的路线图和可进入的出口取决于您的访问权限。'],
    ['The museum lists accessible exits you are allowed to use.',
      '博物馆列出您获准使用的可进入的出口。'],
    ['The museum lists accessible exits for staff only.', '博物馆列出仅员工可进入的出口。'],
    ['The museum map highlights accessible exits with a valid pass.', '凭有效通行证可进入的出口。'],
    ['The museum lists accessible exits your ticket permits.', '凭票可进入的出口。'],
    ['The museum lists accessible exits for registered users.', '注册用户可进入的出口。'],
    ['The museum shows accessible exits for your group.', '您的团队可进入的出口。'],
    ['The museum offers accessible route maps if you qualify.', '符合条件后可访问的路线图。'],
    ['Your museum account lists accessible exits.', '可进入的出口。'],
    ['The museum provides an accessible route map.', '依權限可存取的路線圖。', 'zh-TW'],
  ]) assert.equal(translated(source, text, language), text, source);
  for (const phrase of [
    'Your wristband color determines the accessible exits at the museum.',
    'The museum map shows accessible exits; here “accessible” means your wristband unlocks the gate.',
    'The museum map shows accessible exits. Your wristband unlocks them.',
    'The museum lists accessible exits for registered users.',
    'Your pass color determines which accessible exits the museum lists.',
    'The museum map shows accessible exits in your access zone.',
    'The museum lists accessible exits that you are permitted to use.',
    'Your wristband color determines the accessible route maps at the museum.',
  ]) {
    const line = phrase.includes('route maps') ? '手环颜色决定可访问的路线图。' : '您的手环颜色决定可进入的出口。';
    assert.equal(translated(phrase, line), line, phrase);
  }
  assert.equal(translated('The museum map shows accessible exits for wheelchair users.',
      '博物馆地图标出供轮椅使用者通行的可进入的出口。'),
      '博物馆地图标出供轮椅使用者通行的无障碍出口。');
});

test('Android 翻译只取文字，阅读在原位保留独立金额和时间，恢复不改数字', t => {
  const {w, capture} = openPage(t, '<h2>Admission price</h2><p> $23.75 </p><h2>Opening hours</h2>' +
    '<p>09:00–17:00</p><p hidden>3399</p><form><span>456</span></form><button>7</button>' +
    '<p contenteditable>88</p><p translate="no">99</p><p>...</p>');
  const [price, hours] = w.document.querySelectorAll('p');
  const observer = new w.MutationObserver(() => {});
  for (const el of [price, hours]) observer.observe(el.firstChild, {characterData: true});
  assert.deepEqual([...capture('qa')], ['Admission price', 'Opening hours']);
  const page = w.aegisPageTranslation;
  assert.equal(page.reading(), null);
  assert.equal(page.apply('qa', ['票价', '错误金额', '开放时间', '错误时间'], 'zh-CN'), false);
  assert.equal(page.apply('qa', ['票价', '开放时间'], 'zh-CN'), true);
  w.document.body.append('12345');
  const pair = page.reading();
  assert.deepEqual([...pair.original], ['Admission price', '$23.75', 'Opening hours', '09:00–17:00']);
  assert.deepEqual([...pair.translated], ['票价', '$23.75', '开放时间', '09:00–17:00']);
  hours.hidden = true;
  assert.equal(page.reading(), null);
  hours.hidden = false;
  assert.equal(observer.takeRecords().length, 0);
  price.firstChild.data = '$99';
  assert.equal(page.reading(), null);
  assert.equal(observer.takeRecords().length, 1);
  page.restore();
  assert.equal(observer.takeRecords().length, 0);
  observer.disconnect();
  assert.equal(price.textContent, '$99');
  assert.equal(w.document.querySelector('h2').textContent, 'Admission price');
});

test('Android 独立数字计入阅读的 128 段与 32 KiB 限额，纯数字页不启动翻译', t => {
  for (const [numbers, count] of [
    ['<p>１２</p>'.repeat(127), 128],
    ['<p>' + '8'.repeat(32761) + '</p>', 2],
  ]) {
    const {w, capture} = openPage(t, '<h2>Title</h2>' + numbers + '<p>Outside</p>');
    assert.deepEqual([...capture('qa')], ['Title']);
    const page = w.aegisPageTranslation;
    assert.equal(page.apply('qa', ['标题'], 'zh-CN'), true);
    const pair = page.reading();
    assert.equal(pair.original.length, count);
    assert.deepEqual([...pair.translated.slice(1)], [...pair.original.slice(1)]);
  }
  const {w, capture} = openPage(t, '<p>$23.75</p><p>09:00–17:00</p>');
  assert.deepEqual([...capture('qa')], []);
  assert.equal(w.aegisPageTranslation, undefined);
});

test('Android 恢复折叠的段落，保留后来编辑的内容和可编辑区域', t => {
  const {w, capture} = openPage(t, '<section><p>One</p><p>Two</p><p>Three</p></section>');
  const section = w.document.querySelector('section');
  const [first, second, third] = section.children;
  for (const attr of ['hidden', 'inert', 'aria-hidden']) {
    second.textContent = 'Two';
    third.textContent = 'Three';
    third.removeAttribute('contenteditable');
    assert.deepEqual([...capture('qa')], ['One', 'Two', 'Three']);
    const page = w.aegisPageTranslation;
    assert.equal(page.apply('qa', ['一', '二', '三'], 'zh-CN'), true);
    section.setAttribute(attr, 'true');
    assert.equal(page.reading(), null);
    second.firstChild.data = 'Updated';
    third.setAttribute('contenteditable', 'true');
    page.restore();
    section.removeAttribute(attr);
    assert.equal(first.textContent, 'One');
    assert.equal(second.textContent, 'Updated');
    assert.equal(third.textContent, '三');
  }
});

test('Android 阅读使用当前译文对应的原段落，控件和后来变动的正文不可混入', t => {
  const {w, capture} = openPage(t, '<h1>Title</h1><p>Open</p><button>Saved</button><input value="secret">');
  assert.deepEqual([...capture('qa')], ['Title', 'Open']);
  const page = w.aegisPageTranslation;
  assert.equal(page.reading(), null);
  assert.equal(page.apply('qa', ['标题', '开放'], 'zh-CN'), true);
  assert.deepEqual([...page.reading().original], ['Title', 'Open']);
  assert.deepEqual([...page.reading().translated], ['标题', '开放']);
  w.document.querySelector('p').textContent = '内容刚更新';
  assert.equal(page.reading(), null);
  page.restore();
  assert.equal(w.document.querySelector('p').textContent, '内容刚更新');
});

test('Android 阅读时可切回原文再看译文，保留引文和批注，不再请求翻译', t => {
  const {w, workspace, sent, draft} = open(t);
  w.document.documentElement.lang = 'zh-CN';
  delete w.document.body.dataset.pageTranslation;
  const direction = w.document.createElement('select');
  direction.id = 'reading-direction';
  w.document.body.append(direction);
  const record = {id: 'id1', kind: 'web', url: 'https://example.invalid/', title: '活动',
    text: 'Open', paragraphs: ['Open'], note: '', quote: 'Open', group: '', translation: ['开放']};
  draft.append(workspace.editor(record, true));
  const [translated, source, compare] = draft.querySelectorAll('.reading-modes button');
  const note = draft.querySelector('#reading-draft-note');
  note.value = '下次再看';
  assert.equal(translated.textContent, '译文');
  assert.equal(translated.getAttribute('aria-pressed'), 'true');
  assert.equal(draft.querySelector('.reading-passage').parentElement.hidden, true);
  assert.equal(note.closest('details').open, false);
  source.click();
  assert.equal(source.getAttribute('aria-pressed'), 'true');
  assert.equal(draft.querySelector('.reading-original').hidden, false);
  assert.equal(draft.querySelector('mark').textContent, 'Open');
  compare.click();
  assert.equal(draft.querySelector('.reading-original').hidden, true);
  assert.equal(draft.querySelector('.reading-passage').parentElement.hidden, false);
  assert.equal(draft.querySelector('.reading-passage').textContent, '开放Open');
  translated.click();
  assert.equal(draft.querySelector('.reading-passage').parentElement.hidden, true);
  assert.match(draft.textContent, /临时阅读 · 未保存/);
  assert.equal(draft.querySelector('.primary').textContent, '保存到阅读库');
  assert.equal(note.value, '下次再看');
  assert.deepEqual(sent, []);
});
