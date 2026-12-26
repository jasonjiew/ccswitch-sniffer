// Optional development check. All HTTP requests are intercepted, including streams.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { chromium } = require('playwright');
const bankPath = path.join(__dirname, 'modeltrace', 'unified_bank.json');
const bank = JSON.parse(fs.readFileSync(bankPath, 'utf8'));
const meta = {
  available: true, built_at: bank.built_at, model_count: bank.models.length,
  models: bank.models.map(({ id, display_name, family }) => ({ id, display_name, family })),
};

const providers = Array.from({ length: 24 }, (_, i) => ({
  id: 'p' + i, name: 'Demo ' + i, base_url: 'https://example.invalid/v1',
  default_model: 'demo', synced_models: ['demo', 'other'], has_credential: true,
  wire_api: 'responses',
}));
const results = Object.fromEntries(providers.map((p, i) => [p.id, {
  ok: true, provider_id: p.id, provider_name: p.name, probe_id: 'speed_fast',
  requested_model: 'demo', returned_model: 'demo', output_text: ('测试 output ' + i + ' ').repeat(350),
  metrics: { ttft_ms: 100 + i, total_ms: 600, output_tps: 70, output_tokens: 35, token_source: 'usage' },
  fingerprint: { id_style: 'resp_', protocol_hash: i % 2 ? 'a00f' : 'b00f' },
}]));

async function checkSimilarity(page) {
  const audit = await page.evaluate(() => {
    const blank = { ok: true, probe_id: 'fingerprint_std', output_text: '', fingerprint: {} };
    const full = { ...blank, returned_model: 'openai/demo', output_text: 'ABC',
      fingerprint: { id_style: 'resp_hex(24)', event_sequence: ['start', 'delta', 'done'] } };
    const custom = { ...full, probe_id: 'custom', prompt_hash: 'one' };
    const reversed = { ...full, fingerprint: { ...full.fingerprint, event_sequence: ['done', 'delta', 'start'] } };
    const compare = computeOverallSimilarity;
    return {
      empty: compare(blank, { ...blank }),
      asymmetric: compare(blank, full),
      noEvidence: compare({ ...blank, output_text: 'A' }, { ...blank, output_text: 'A' }),
      nameOnly: compare({ ...full, fingerprint:{} }, { ...full, fingerprint:{} }),
      same: compare(full, { ...full, returned_model: 'demo' }),
      distinct: compare(full, { ...full, output_text: 'XYZ' }),
      reordered: compare(full, reversed), reverse: compare(reversed, full),
      incompatible: compare(custom, { ...custom, prompt_hash: 'two' }),
      truncated: compare(full, { ...full, fingerprint: { ...full.fingerprint, truncated: true } }),
      different: compare(full, custom),
      weak: compare({ ...blank, output_text: 'X', fingerprint: {has_reasoning: false} },
        { ...blank, output_text: 'X', fingerprint: {has_reasoning: true} }),
    };
  });
  for (const id of ['empty', 'asymmetric', 'noEvidence', 'nameOnly', 'incompatible', 'truncated', 'different', 'weak']) {
    assert.equal(audit[id].combined, null, id);
  }
  assert.equal(audit.empty.proto, null);
  assert.equal(audit.asymmetric.protoConfidence, 'low');
  assert.equal(audit.weak.proto, 0);
  assert.equal(audit.same.combined, 100);
  assert.equal(audit.distinct.text, 0);
  assert.equal(audit.distinct.combined, 55);
  assert(audit.reordered.proto < 100);
  assert.deepEqual(audit.reordered, audit.reverse);

  await page.evaluate(() => {
    const r = state.results;
    r.p1 = { ...r.p1, output_text: r.p0.output_text };
    r.p2 = { ...r.p2, output_text: r.p0.output_text };
    r.p3 = { ...r.p3, output_text: '' };
    r.p4 = { ...r.p4, probe_id: 'pelican_svg', output_text: '<svg></svg>',
      fingerprint: {svg_meta: {score: 97, tier: 'S', tier_class: 'green', valid_xml: true, has_svg: true}} };
    state.baselineId = 'p0';
    state.sortKey = 'similarity';
    state.sortDir = 'desc';
    renderAll();
  });
  const rank = id => page.textContent('tr[data-pid=' + id + '] .rank-cell');
  assert.equal(await rank('p0'), '–');
  assert.equal(await rank('p1'), '1');
  assert.equal(await rank('p2'), '1');
  assert.equal(await rank('p3'), '–');
  assert.equal(await rank('p4'), '–');
  await page.click('[data-star=p1]');
  assert.equal(await rank('p1'), '–');
  assert.equal(await rank('p0'), '1');
  await page.evaluate(data => {
    state.results = data;
    state.baselineId = '';
    state.sortKey = '';
    state.diffA = state.diffB = '';
    renderAll();
  }, results);
}

async function checkScoreDetails(page) {
  const scores = await page.evaluate(() => {
    const r = state.results;
    const pair = (id, outputs) => {
      const rounds = outputs.map(output_text => ({ ...r[id], output_text }));
      state.roundHistory[id] = rounds;
      r[id] = aggregateRounds(rounds, 3);
    };
    pair('p0', ['ABC', 'ABC']);
    pair('p1', ['XYZ', 'ABC']);
    pair('p2', ['', 'ABC']);
    r.p3 = { ...r.p3, probe_id:'fingerprint_std', metrics:{ ...r.p3.metrics, ttft_ms:1, output_tps:3200 } };
    r.p4 = { ...r.p4, metrics:{ ...r.p4.metrics, fake_stream:true, output_tps:5000 } };
    delete r.p5;
    state.baselineId = 'p0';
    renderAll();
    return { pair: computeOverallSimilarity(r.p0,r.p1), bad: computeOverallSimilarity(r.p0,r.p2), metrics:r.p0.metrics };
  });
  assert.equal(scores.pair.combined, 78);
  assert.equal(scores.pair.text, 50);
  assert.equal(scores.pair.planned, 3);
  assert.equal(scores.bad.combined, null);
  assert.equal(scores.metrics.output_tps, 58.33);
  assert.equal(scores.metrics.tps_method, 'e2e_short');
  await page.click('[data-kpi=output_tps]');
  assert.equal(await page.textContent('tr[data-pid=p4] .rank-cell'), '–');
  assert.equal(await page.textContent('tr[data-pid=p3] .rank-cell'), '–');
  assert.equal(await page.textContent('#kpiBestTps'), '70.0 tok/s');
  await page.selectOption('#selRankScope', 'fingerprint_std');
  assert.equal(await page.locator('#latencyChart .bar-row').count(), 1);
  assert.equal(await page.textContent('tr[data-pid=p3] .rank-cell'), '1');
  await page.selectOption('#selRankScope', 'speed_fast');
  await page.click('[data-filter=pending]');
  assert.equal(await page.locator('tr.data-row').count(), 1);
  await page.click('[data-filter=all]');
  await page.click('tr[data-pid=p1] .score-link');
  assert.equal(await page.textContent('.score-main strong'), '78%');
  assert.match(await page.textContent('.score-note'), /同轮配对 2\/3/);
  assert.equal(await page.textContent('.text-diff-grid > :last-child .code-pane'), 'XYZ');
  await page.click('[data-round="2"]');
  assert.equal(await page.textContent('.text-diff-grid > :last-child .code-pane'), 'ABC');
  await page.click('#btnSwapPair');
  assert.equal(await page.getAttribute('[data-round="2"]','aria-pressed'), 'true');
  await page.setViewportSize({width:340,height:800});
  assert(await page.locator('#diffDetailContainer .table-wrap').evaluate(el => el.scrollWidth <= el.clientWidth));
  await page.setViewportSize({width:1390,height:860});
  await page.click('#btnToBoard');
  await page.evaluate(data => {
    state.results = data;
    state.roundHistory = {};
    state.baselineId = state.sortKey = state.diffA = state.diffB = '';
    renderAll();
  }, results);
}

async function checkBlindGallery(page) {
  await page.click('#btnToggleBlind');
  assert(await page.isHidden('.kpis'));
  assert.doesNotMatch(await page.innerText('#svgGalleryGrid'), /Demo|首字|tok\/s|图元|分 ·/);
  const first = page.locator('#svgGalleryGrid .svg-card').first();
  const chosen = await first.locator('.svg-stage').getAttribute('data-pid');
  await first.locator('.btn-svg-pick').click();
  await first.locator('.svg-stage').click();
  assert(await page.isHidden('#btnSvgModalDownload'));
  assert(await page.isHidden('#btnSvgModalCopy'));
  assert.doesNotMatch(await page.innerText('#svgModalBody'), /Demo|首字|源码|tok\/s|图元/);
  const review = page.locator('#svgModalBody .visual-review');
  assert.equal(await review.locator('output').innerText(), '待评');
  for (const [key, value] of Object.entries({pelican:20, bicycle:10, riding:15, composition:20, motion:5})) {
    await review.locator('[data-criterion=' + key + ']').selectOption(String(value));
  }
  assert.equal(await review.locator('output').innerText(), '目评 70/100');
  assert.equal(await page.evaluate(id => JSON.parse(localStorage.getItem(STORAGE_KEY)).results[id].svg_review.motion, chosen), 5);
  const image = await page.locator('#svgModalBody img').elementHandle();
  await page.click('#svgModalBgChips [data-svg-bg=dark]');
  assert(await image.evaluate(el => el.isConnected), 'background switch restarted animation');
  await page.selectOption('#selSvgCompare', {index:1});
  const compare = await page.inputValue('#selSvgCompare');
  await page.click('#btnSvgNext');
  assert.equal(await page.inputValue('#selSvgCompare'),compare);
  assert.equal(await page.locator('#svgModalBody img').count(),2);
  await page.keyboard.press('Escape');
  await page.click('#btnRevealBlind');
  assert.equal(await first.locator('.svg-stage').getAttribute('data-pid'), chosen);
  assert.match(await first.innerText(), /作品 #A · ★ 喜欢/);
  assert.match(await first.innerText(), /目评 70/);
  await page.selectOption('#selSvgSort','score');
  assert.equal(await first.locator('.svg-stage').getAttribute('data-pid'), chosen);
  await page.selectOption('#selSvgSort','structure');
  assert.equal(await first.locator('.svg-stage').getAttribute('data-pid'), 'p0');
  await page.selectOption('#selSvgSort','default');
  assert.match(await page.locator('.svg-card').filter({has:page.locator('.svg-stage[data-pid="'+chosen+'"]')}).innerText(), /作品 #A · ★ 喜欢/);
  assert(await page.isVisible('.kpis'));
}

async function checkTraceSamples(page) {
  const samples = await page.evaluate(async () => {
    const demo = { ...state.results.p0, expected_count: 310, probe_id: 'modeltrace_v6', mt_valid: true };
    const sequence = start => Array.from({length:300}, (_,i)=>start+i%100);
    const a = { ...demo, output_text: sequence(1).join(' ') };
    const b = { ...demo, output_text: sequence(101).join(' ') };
    const invalid = { ...demo, output_text: '10 '.repeat(120) };
    const truncated = { ...b, fingerprint: { truncated: true } };
    const bad = { ...a, mt_valid: false };
    const constant = { ...demo, output_text:'10 '.repeat(300) };
    const repeated = { ...demo, output_text:'4 2 10 '.repeat(100) };
    const invalidScores = [invalid, truncated, bad, constant, repeated].map(r => computeOverallSimilarity(r, b).text);
    const disjoint = computeOverallSimilarity(a, b).text;
    const identicalDistribution = computeOverallSimilarity(a, { ...a, output_text: sequence(1).reverse().join(' ') }).text;
    const active = state.results.p0, rounds = state.roundHistory.p0;
    state.roundHistory.p0 = [a, a, b, invalid, truncated, bad];
    const pooled = state.results.p0 = aggregateRounds(state.roundHistory.p0);
    const trace = traceSamples(pooled);
    const pair = computeOverallSimilarity(pooled, b);
    state.results.p0 = active;
    state.roundHistory.p0 = rounds;
    const saved = state.customBank;
    const cm = {model_id:'demo',counts:trace.counts,sample_rounds:2};
    state.customBank = {models: {demo: {...cm, sample_hashes:['a','b']}}};
    const items = trace.items.map((it,i) => ({...it,hash:i ? 'b' : 'a'}));
    const self = await compareCustomBank(items, 'demo');
    state.customBank.models.demo.sample_hashes = ['a'];
    const partial = await compareCustomBank(items, 'demo');
    state.customBank.models.demo.counts = Array(355).fill(0);
    const empty = await compareCustomBank(items, 'demo');
    state.customBank = saved;
    const rejection = formatModelTraceRejectVerdict({reject_reason:'outside_library_or_incompatible',unknown_probability:0.8}, false);
    return { invalidScores, pair, self, partial, empty, rejection, disjoint, identicalDistribution, used:trace.items.length,
      duplicates:trace.duplicateRounds, invalid:trace.invalidRounds, short:trace.droppedRounds };
  });
  assert.deepEqual(samples.invalidScores, [null, null, null, null, null]);
  assert.equal(samples.disjoint, 0);
  assert.equal(samples.identicalDistribution, 100);
  assert.equal(samples.pair.combined, null);
  assert(samples.pair.text > 0 && samples.pair.text < 100);
  assert.equal(samples.used, 2);
  assert.equal(samples.duplicates, 1);
  assert.equal(samples.invalid, 2);
  assert.equal(samples.short, 1);
  assert.equal(samples.self.match, null);
  assert.equal(samples.self.overlap, 2);
  assert.equal(samples.partial.match.usable_numbers, 300);
  assert.equal(samples.empty.match, null);
  assert.equal(samples.rejection.verdict, 'uncertain');
}

async function checkProjectLink(page) {
  const repo = 'https://github.com/jasonjiew/ccswitch-sniffer';
  const link = page.getByRole('link', { name: /GitHub Star/ });
  assert.equal(await link.getAttribute('href'), repo);
  assert.equal(await link.getAttribute('rel'), 'noopener noreferrer');
  const original = page.viewportSize();
  for (const width of [320, 390, 768, 1024, original.width]) {
    await page.setViewportSize({ width, height: original.height });
    const box = await link.boundingBox();
    assert(box && box.width > 0 && box.x >= 0 && box.x + box.width <= width, 'Star link at ' + width);
    assert((await link.innerText()).includes('Star'));
  }
  // The first navigation of a popup must be intercepted at context level.
  const mockRepo = route => route.fulfill({ contentType: 'text/html', body: '<title>Mock repository</title>' });
  await page.context().route(repo, mockRepo);
  const [popup] = await Promise.all([page.waitForEvent('popup'), link.click()]);
  await popup.waitForLoadState();
  assert.equal(popup.url(), repo);
  assert.equal(await popup.title(), 'Mock repository');
  assert.equal(await popup.evaluate(() => window.opener), null);
  await popup.close();
  await page.context().unroute(repo, mockRepo);
}

async function check(page) {
  const errors = [];
  page.setDefaultTimeout(7000);
  page.on('pageerror', error => errors.push(error.message));
  let releaseStream;
  const stream = new Promise(resolve => { releaseStream = resolve; });
  await page.route('**/*', async route => {
    const url = new URL(route.request().url());
    const file = url.pathname;
    if (url.origin !== 'http://127.0.0.1:18923') return route.abort();
    if (file === '/') return route.fulfill({ path: path.join(__dirname, 'index.html') });
    if (['/modeltrace/fingerprint-core.js', '/modeltrace/unified_bank.json'].includes(file)) {
      return route.fulfill({ path: path.join(__dirname, file) });
    }
    if (file === '/api/providers') return route.fulfill({ json: {
      providers, apps: { codex: 'Codex' }, all_models: ['demo', 'other'], modeltrace_meta: meta,
      probes: [{ id: 'speed_fast', name: '测速' }, { id: 'pelican_svg', name: 'SVG' }],
    } });
    if (file === '/api/custom-bank') return route.fulfill({ json: { bank: { models: {} } } });
    if (file === '/api/test/stream') {
      await stream;
      return route.fulfill({ body: JSON.stringify({ type: 'done', ...results.p0 }) });
    }
    return route.fulfill({ status: 204 });
  });
  await page.goto('http://127.0.0.1:18923/');
  await page.waitForFunction(() => state.customBankLoaded && state.providersLoaded);
  await checkProjectLink(page);
  const scores = await page.evaluate(() => {
    function score(animated, ratings) {
      return visualScore({ ok: true, probe_id: 'pelican_svg', svg_review: ratings,
        fingerprint: {svg_meta: {score_version: 4, valid_xml: true, score: 98, require_animation: animated}} });
    }
    const all = { pelican: 20, bicycle: 20, riding: 30, composition: 20, motion: 10 };
    return [score(true, {}), score(true, all), score(true, { ...all, motion: 0 }),
      score(true, { ...all, motion: 35 }), score(false, { ...all, composition: 30 }),
      score(true, { pelican: 0, bicycle: 0, riding: 0, composition: 0, motion: 0 })];
  });
  assert.deepEqual(scores, [null, 100, 90, null, 100, 0]);
  const tab = name => page.click(`[data-tab="${name}"]`);
  const count = selector => page.locator(selector).count();
  await page.evaluate(data => {
    state.results = data;
    saveStateToStorage(true);
    renderAll();
  }, results);
  await checkSimilarity(page);
  assert.equal(await count('.matrix-cell'), 0);
  assert.equal(await count('.stream-card'), 0);
  await tab('fingerprint');
  await page.waitForFunction(n => document.querySelectorAll('.matrix-cell').length === n * n, providers.length);
  await page.click('[data-a=p0][data-b=p1]');
  await page.click('#btnSwapPair');
  assert.equal(await page.inputValue('#selDiffA'), 'p1');
  await page.check('#diffOnly');
  assert.equal(await count('#diffDetailContainer .unchanged:visible'), 0);
  assert(await count('#diffDetailContainer .different:visible'));
  await tab('overview');
  await checkScoreDetails(page);
  await page.keyboard.press('/');
  assert(await page.evaluate(() => document.activeElement.id === 'inpSearch'));
  await page.fill('#inpSearch', 'Demo 23');
  await page.click('#btnSelectMatches');
  assert.deepEqual(await page.evaluate(() => [...state.selectedIds]), ['p23']);
  await page.fill('#inpSearch', '');
  await page.click('#btnSelectAll');
  await page.click('[data-pid=p0] .btn-single');
  await page.waitForSelector('#btnStop');
  assert(await page.isDisabled('tr[data-pid=p1] select'));
  await tab('streams');
  await page.click('[data-status=running]');
  assert.equal(await count('.stream-card'), 1);
  await page.click('#btnStop');
  releaseStream();
  await page.waitForFunction(() => !hasActiveTests() && !state.tickTimer);
  await page.click('[data-status=all]');
  await page.click('.stream-card-body .btn-open-drw');
  assert((await page.innerText('#drawerBody')).includes(results.p0.output_text.trim()));
  await page.keyboard.press('Escape');
  assert(await page.evaluate(() => document.activeElement.classList.contains('btn-open-drw')));

  await page.evaluate(() => {
    for (const r of Object.values(state.results)) {
      state.results[r.provider_id] = { ...r, probe_id: 'pelican_svg',
        fingerprint: { svg_meta: { score_version: 4, valid_xml: true, has_svg: true, require_animation: true, score: 90, tier: 'S', tier_class: 'green', has_animation: true } }, output_text:
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 60"><circle cx="40" cy="30" r="12"><animate attributeName="r" values="12;20;12" dur="2s" repeatCount="indefinite"/></circle></svg>' };
    }
    state.results.p1.output_text = '<!-- <svg></svg> --><svg viewBox="0 0 80 60"><svg width="80" height="60"><style>@keyframes slide { to { transform:translateX(50px) } } .wheel { animation:slide 1.8s linear infinite }</style><circle class="wheel" cx="15" cy="30" r="9"/></svg></svg>';
    renderAll();
  });
  await tab('svg');
  assert.equal(await count('#svgGalleryGrid iframe'), 0);
  // Compare rendered pixels. A nonempty src or an <animate> tag does not mean it plays.
  async function checkMotion(selector, moving) {
    const view = page.locator(selector).first();
    await view.scrollIntoViewIfNeeded();
    await page.waitForFunction(s => document.querySelector(s)?.naturalWidth > 0, selector);
    const frame = () => view.screenshot({ animations: 'allow' });
    const first = await frame();
    await page.waitForTimeout(210);
    const second = await frame();
    await page.waitForTimeout(280);
    const third = await frame();
    assert.equal(!first.equals(second) || !first.equals(third), moving, selector + ' motion');
  }
  const smil = '#svgGalleryGrid .svg-stage[data-pid=p0] img';
  const css = '#svgGalleryGrid .svg-stage[data-pid=p1] img';
  await checkMotion(smil, true);
  await checkMotion(css, true);
  await checkBlindGallery(page);
  await page.click('#btnSvgMotion');
  await checkMotion(smil, false);
  await checkMotion(css, false);
  await tab('overview');
  await tab('svg');
  assert.equal(await page.getAttribute('#btnSvgMotion', 'aria-pressed'), 'false');
  await page.click(css);
  await checkMotion('#svgModalBody img', false);
  await page.click('#btnSvgModalMotion');
  await checkMotion('#svgModalBody img', true);
  await page.keyboard.press('Escape');
  await page.emulateMedia({ reducedMotion: 'reduce' });
  await page.waitForSelector('#svgReducedMotionBanner');
  await checkMotion(smil, false);
  await page.click('#btnSvgMotion');
  await checkMotion(smil, true);
  await page.emulateMedia({ reducedMotion: 'no-preference' });
  await page.check('#chkSvgAllowScript');
  const onlyVisiblePlaying = () => page.waitForFunction(() => {
    const stages = [...document.querySelectorAll('#svgGalleryGrid .svg-stage')];
    return stages.some(el => el.querySelector('iframe')) && stages.some(el => el.querySelector('img')) &&
      stages.every(el => {
        const rect = el.getBoundingClientRect();
        return Boolean(el.querySelector('iframe')) === (rect.top < innerHeight && rect.bottom > 0);
      });
  });
  await onlyVisiblePlaying();
  await page.evaluate(() => scrollTo(0, document.documentElement.scrollHeight));
  await onlyVisiblePlaying();
  await page.locator('.svg-stage.btn-svg-zoom').last().click();
  assert.equal(await count('#svgGalleryGrid iframe'), 0);
  assert(await count('#svgModalBody iframe'));
  await page.keyboard.press('Escape');
  await onlyVisiblePlaying();
  await tab('overview');
  assert.equal(await count('iframe'), 0);

  // Simulate storage exhaustion without touching the user's browser profile.
  await page.evaluate(() => {
    Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError'); };
    saveStateToStorage(true);
  });
  assert.equal(await page.evaluate(() => state.history.length), 2);
  await page.selectOption('#selHistory', { index: 2 });
  assert(await page.isDisabled('tr[data-pid=p0] select'));
  assert.equal(await page.evaluate(() => state.results.p0.probe_id), 'speed_fast');
  await page.click('#btnBackToCurrent');
  assert.equal(await page.evaluate(() => state.results.p0.probe_id), 'pelican_svg');
  for (const width of [1366, 1220, 800, 390, 340]) {
    await page.setViewportSize({ width, height: 768 });
    assert(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'overflow at ' + width);
  }
  assert.deepEqual(errors, []);
}

async function checkResources(page) {
  page.setDefaultTimeout(7000);
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('dialog', dialog => dialog.accept());
  const catalog = ['demo', ...Array.from({length: 90}, (_, i) => 'model-' + i)];
  const demo = { ...providers[0], synced_models: catalog };
  let missing = false, syncFails = true, bankLoads = 0, rounds = 0, customReads = 0;
  let releaseSecond;
  const pause = new Promise(resolve => { releaseSecond = resolve; });
  const round = { ...results.p0, type: 'done', probe_id: 'modeltrace_v6', mt_valid: true, expected_count: 310,
    output_text: Array.from({length: 310}, (_, i) => 1 + (i * 31) % 355).join(' ') };
  const entry = { model_id: 'demo', sample_rounds: 3, total_numbers: 930, counts: Array(355).fill(3) };
  await page.context().route('**/*', async route => {
    const url = new URL(route.request().url());
    const file = url.pathname;
    if (url.origin !== 'http://127.0.0.1:18923') return route.abort();
    if (file === '/') return route.fulfill({ path: path.join(__dirname, 'index.html') });
    if (file === '/api/providers') return route.fulfill({ json: {
      providers: missing ? [] : [demo, { ...providers[1], has_credential: false }], db_path: 'test.db', db_missing: missing,
      apps: { codex: 'Codex' }, modeltrace_meta: meta, all_models: catalog,
      probes: [{ id: 'speed_fast', name: '测速' }, { id: 'modeltrace_v6', name: 'MT' }],
    } });
    if (file === '/api/config/cc-switch-db') return route.fulfill({json: {
      exists: true, active_path: 'test.db', source: 'auto', provider_count: 5, candidates: [],
    } });
    if (file === '/api/custom-bank') {
      const method = route.request().method();
      if (method === 'GET' && !customReads++) return route.fulfill({status: 500, json: {ok:false, error:'自建库读取失败'}});
      return route.fulfill({json: {ok:true, bank:{models:method === 'POST' ? {demo:entry} : {}}}});
    }
    if (file === '/api/providers/sync-models') return route.fulfill({json:{ok:true, synced:1, total:2}});
    if (file === '/api/modeltrace/sync') return route.fulfill({json:syncFails ? {ok:false, error:'offline'} : {ok:true, modeltrace_meta:meta}});
    if (file === '/modeltrace/fingerprint-core.js') return route.fulfill({path:path.join(__dirname, file)});
    if (file === '/modeltrace/unified_bank.json') {
      bankLoads++;
      return route.fulfill({path:bankPath});
    }
    if (file === '/api/test/stream') {
      if (++rounds === 2) await pause;
      // Independent sequences for the pooled test. Replays must not increase the sample count.
      const output_text = Array.from({length: 310}, (_, i) => 1 + (i * 31 + rounds) % 355).join(' ');
      return route.fulfill({body:JSON.stringify({...round, output_text})});
    }
    return route.fulfill({status:204});
  });
  await page.goto('http://127.0.0.1:18923/');
  await page.waitForFunction(() => state.providersLoaded && state.customBankError);
  const text = id => page.textContent('#' + id);
  assert.equal(await text('dbCount'), '2');
  assert.equal(await text('bankCount'), '!');
  await page.click('#dbBadge');
  await page.waitForFunction(() => document.getElementById('dbAppSummary').textContent.includes('1 家可测试'));
  assert.match(await text('dbModalCurrentStatus'), /全库 5 条/);
  await page.keyboard.press('Escape');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'dbBadge');
  await page.click('#btnOpenBankModal');
  await page.click('#retryCustomBank');
  await page.waitForFunction(() => state.customBankLoaded);
  assert.equal(await text('bankCount'), String(meta.model_count));
  await page.click('[data-family=claude]');
  assert.equal(await page.locator('#bankModels button').count(), meta.models.filter(m => m.family === 'claude').length);
  await page.fill('#bankSearch','gpt');
  assert.equal(await page.locator('#bankModels button').count(), 0);
  await page.click('#btnModalSyncGithub');
  await page.waitForFunction(() => state.mtSyncError && !state.mtSyncing);
  assert.equal(await page.getAttribute('#btnOpenBankModal','data-status'), 'warning');
  syncFails = false;
  await page.click('#btnModalSyncGithub');
  await page.waitForFunction(() => !state.mtSyncError && !state.mtSyncing);
  await page.keyboard.press('Escape');
  assert.equal(await page.evaluate(() => document.activeElement.id), 'btnOpenBankModal');
  missing = true;
  await page.click('#btnReload');
  await page.waitForFunction(() => state.dbMissing);
  assert.equal(await text('dbCount'), '!');
  missing = false;
  await page.click('#btnReload');
  await page.waitForFunction(() => !state.dbMissing);
  await page.click('#btnSyncModels');
  await page.waitForFunction(() => !configurationBusy());
  assert.equal(await text('dbCount'), '2');
  const selector = page.locator('[data-pid=p0] .inline-model-sel');
  assert.equal(await selector.locator('option').count(), 1);
  await selector.focus();
  assert.equal(await selector.locator('option').count(), catalog.length + 1);
  assert.equal(await page.evaluate(() => state.mtCore), null);
  assert.equal(bankLoads, 0);

  await page.click('[data-preset=modeltrace] .sc-select');
  await page.click('[data-pid=p0] .btn-single');
  await page.waitForFunction(() => state.mtResults.p0?.collecting && state.liveState.p0.round === 2);
  assert.equal(bankLoads, 0);
  await page.click('#btnStop');
  releaseSecond();
  await page.waitForFunction(() => state.mtResults.p0?.used_outputs === 1);
  assert.equal(await page.evaluate(() => state.mtResults.p0.is_interim), false);
  await checkTraceSamples(page);
  await page.click('[data-pid=p0] .btn-single');
  await page.waitForFunction(() => state.mtResults.p0?.used_outputs === 3);
  assert.equal(bankLoads, 1);
  assert.equal(page.workers().length, 1);
  await page.click('#btnOpenBankModal');
  await page.click('#btnEnrollBaseline');
  await page.waitForFunction(() => state.mtResults.p0?.custom_match?.model_id === 'demo');
  assert.equal(await text('bankCount'), String(meta.model_count + 1));
  assert.equal(await text('customCount'), '1');
  await page.click('.btn-del-custom');
  await page.waitForFunction(() => state.mtResults.p0?.custom_match === null);
  assert.equal(await text('bankCount'), String(meta.model_count));
  assert.equal(customReads, 2);
  await page.keyboard.press('Escape');
  await page.evaluate(async () => {
    state.mtOperatingPoint = 'strict';
    const pending = recomputeAllModelTrace();
    state.mtOperatingPoint = 'default';
    await Promise.all([pending, recomputeAllModelTrace()]);
  });
  assert.equal(await page.evaluate(() => state.mtResults.p0.operating_point), 'default');
  // Replacing the library must also replace the worker. Unsupported workers fall back to the same core.
  const verdict = await page.evaluate(() => JSON.stringify(state.mtResults.p0));
  await page.evaluate(async () => {
    window.Worker = class { constructor() { throw new Error('Unavailable in this browser'); } };
    await syncModelTraceBank();
  });
  await page.waitForFunction(() => state.mtResults.p0?.used_outputs === 3);
  assert.equal(bankLoads, 2);
  assert.equal(await page.evaluate(() => JSON.stringify(state.mtResults.p0)), verdict);
  await page.evaluate(async () => {
    state.mtOperatingPoint = 'relaxed';
    const pending = recomputeAllModelTrace();
    clearResultsForProviders(['p0']);
    await pending;
  });
  assert(await page.evaluate(() => !state.results.p0 && !state.mtResults.p0));
  assert.deepEqual(errors, []);
}

(async () => {
  const browser = await chromium.launch();
  try {
    await check(await browser.newPage({ viewport: { width: 1390, height: 860 } }));
    await checkResources(await browser.newPage());
    console.log('Browser regression checks passed.');
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
