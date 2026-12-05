// Run with Playwright on NODE_PATH and a Python environment containing requirements.txt.
const assert = require('node:assert/strict');
const { spawn } = require('node:child_process');
const { once } = require('node:events');
const { chromium } = require('playwright');

async function run() {
  const script = [
    'import socket, uvicorn',
    'from starlette.staticfiles import StaticFiles',
    'from api.index import app',
    'app.mount("/", StaticFiles(directory="public", html=True))',
    'sock = socket.socket(); sock.bind(("127.0.0.1", 0))',
    'print(sock.getsockname()[1], flush=True)',
    'uvicorn.Server(uvicorn.Config(app, log_level="error")).run(sockets=[sock])',
  ].join('\n');
  const token = 'browser-parity-local';
  const server = spawn(process.env.PYTHON || 'python', ['-c', script], {
    cwd: __dirname, env: { ...process.env, MCP_TOKEN: token, ORCH_ENABLE_SYNTHETIC_LLM: '0' },
    stdio: ['ignore', 'pipe', 'inherit'],
  });
  let browser;
  try {
    const first = await Promise.race([
      once(server.stdout, 'data').then(([chunk]) => String(chunk).trim()),
      once(server, 'exit').then(([code]) => { throw Error('Test server exited: ' + code); }),
    ]);
    assert.match(first, /^\d+$/);
    const url = 'http://127.0.0.1:' + first;
    browser = await chromium.launch();
    const page = await browser.newPage({ viewport: { width: 320, height: 800 }, locale: 'en-US' });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => route.request().url().startsWith(url + '/') ? route.continue() : route.abort());
    await page.goto(url, { waitUntil: 'domcontentloaded' });
    const scenarios = await (await page.request.get(url + '/api/cases')).json();
    assert.equal(scenarios.length, 8);
    const headers = { Authorization: 'Bearer ' + token, Accept: 'application/json, text/event-stream' };
    async function rpc(id, method, params) {
      const res = await page.request.post(url + '/api/mcp', {
        headers, data: { jsonrpc: '2.0', id, method, params },
      });
      assert.equal(res.status(), 200);
      const body = await res.json();
      assert.ok(!body.error && !body.result.isError);
      return body.result;
    }
    const init = await rpc(1, 'initialize', {
      protocolVersion: '2025-03-26', capabilities: {}, clientInfo: { name: 'ui-parity', version: '1' },
    });
    headers['MCP-Protocol-Version'] = init.protocolVersion;
    for (const language of ['en', 'es']) {
      await page.locator('#lang-' + language).click();
      for (const [i, scenario] of scenarios.entries()) {
        const result = await page.request.post(url + '/api/decide', { data: scenario });
        assert.equal(result.status(), 200);
        const decision = await result.json();
        const { txn, cost_bias, down, psps_down } = scenario;
        const args = { ...txn, cost_bias, psps_down: psps_down || down || [] };
        const mcp = await rpc(i + 2, 'tools/call', { name: 'route_transaction', arguments: args });
        const data = mcp.structuredContent || JSON.parse(mcp.content[0].text);
        assert.deepEqual(data.next_action, decision.next_action, 'MCP scenario ' + i);
        const [rendered] = await Promise.all([
          page.waitForResponse(r => r.url() === url + '/api/decide' && r.request().method() === 'POST'),
          page.locator('#cases button[data-i="' + i + '"]').click(),
        ]);
        assert.deepEqual((await rendered.json()).next_action, decision.next_action);
        await page.waitForFunction(expected => {
          const panel = document.querySelector('#decision');
          const header = panel.querySelector('[data-action-kind]');
          return panel.getAttribute('aria-busy') === 'false' && header &&
            header.dataset.actionKind === expected.kind && header.dataset.actionPsp === (expected.psp || '');
        }, decision.next_action);
        const header = page.locator('#decision [data-action-kind]');
        assert.equal(await header.getAttribute('data-route-psp'), decision.route_psp || '');
        assert.ok((await header.innerText()).trim().length > 0);
        const evidence = page.locator('#decision details');
        if (await evidence.count()) await evidence.first().evaluate(node => { node.open = true; });
        assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth),
          '320px reflow, ' + language + ', scenario ' + i);
      }
    }
    await page.locator('#lang-es').click();
    assert.equal(await page.locator('html').getAttribute('lang'), 'es');
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), '320px reflow');
    await Promise.all([
      page.waitForResponse(r => r.url() === url + '/api/decide'),
      page.locator('#cases button[data-i="0"]').click(),
    ]);
    const [missingHistory] = await Promise.all([
      page.waitForResponse(r => r.url() === url + '/api/decide'),
      page.locator('#attempt').fill('2'),
    ]);
    const incomplete = await missingHistory.json();
    assert.equal(incomplete.next_action.kind, 'review');
    assert.deepEqual(incomplete.error_history, []);
    await page.locator('#amount').fill('');
    await page.waitForFunction(() => document.querySelector('#amount').getAttribute('aria-invalid') === 'true' &&
      !document.querySelector('#decision [data-action-kind]') && document.querySelector('#whatif').hidden);
    assert.deepEqual(errors, []);
    console.log('8/8 scenarios match in English and Spanish in browser, HTTP and authenticated MCP. Mobile reflow and invalidation passed.');
  } finally {
    if (browser) await browser.close();
    server.kill();
  }
}

run().catch(error => { console.error(error); process.exitCode = 1; });
