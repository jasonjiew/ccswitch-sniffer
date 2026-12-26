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
  const tab = name => page.click(`[data-tab="${name}"]`);
  const count = selector => page.locator(selector).count();
  await page.evaluate(data => {
    state.results = data;
    saveStateToStorage(true);
    renderAll();
  }, results);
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
      state.results[r.provider_id] = { ...r, probe_id: 'pelican_svg', output_text:
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 80 60"><circle cx="40" cy="30" r="12"><animate attributeName="r" values="12;20;12" dur="2s" repeatCount="indefinite"/></circle></svg>' };
    }
    renderAll();
  });
  await tab('svg');
  assert.equal(await count('#svgGalleryGrid iframe'), 0);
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
      return route.fulfill({body:JSON.stringify(round)});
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
