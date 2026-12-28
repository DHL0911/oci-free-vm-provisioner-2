import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import worker, { tick } from './worker.mjs';

const { triggers } = JSON.parse(readFileSync(new URL('./wrangler.jsonc', import.meta.url)));
const now = Date.UTC(2026, 11, 27, 18, 10);
const minute = 60000;
const root = '/repos/DHL0911/oci-free-vm-provisioner-2';
const workflow = root + '/actions/workflows/oci-provision.yml';
const finished = { id: 42, status: 'completed', conclusion: 'success',
  event: 'repository_dispatch', created_at: new Date(now - minute).toISOString() };

function fixture({ selection = 'selected', suspended = null, state = 'active',
                   runs = [], step = 'success', failure = false } = {}) {
  const calls = [];
  async function api(auth, path, data) {
    calls.push(path);
    if (path === root + '/installation') {
      assert.equal(auth, 'jwt');
      return { id: 7, repository_selection: selection, suspended_at: suspended };
    }
    if (path === '/app/installations/7/access_tokens') {
      assert.equal(auth, 'jwt');
      assert.deepEqual(data, { repositories: ['oci-free-vm-provisioner-2'],
        permissions: { actions: 'read', contents: 'write' } });
      return { token: 'limited' };
    }
    assert.equal(auth, 'limited');
    if (path === workflow) return { state };
    if (path === workflow + '/runs?per_page=10') {
      if (failure) throw new Error('unavailable');
      return { workflow_runs: runs };
    }
    if (path === root + '/actions/runs/42/jobs') {
      return { jobs: [{ steps: [{
        name: 'Attempt OCI Always Free A1.Flex launch loop', conclusion: step
      }] }] };
    }
    assert.equal(path, root + '/dispatches');
    assert.deepEqual(data, { event_type: 'oci-clock', client_payload: { scheduled_at: now } });
  }
  return { calls, run: (time = now) => tick(api, 'jwt', time, now) };
}

test('only a scheduled handler, one scoped dispatch per eligible tick', async () => {
  assert.deepEqual(Object.keys(worker), ['scheduled']);
  const f = fixture({ runs: [{ ...finished, created_at: new Date(now - 15 * minute).toISOString() }] });
  assert.equal(await f.run(), 'sent');
  assert.equal(f.calls.filter(p => p.endsWith('/dispatches')).length, 1);
});

test('reject invalid and stale timer events before authentication', async () => {
  const f = fixture();
  for (const time of [null, NaN, now - 6 * minute, now + 2 * minute])
    assert.equal(await f.run(time), 'stale');
  assert.equal(f.calls.length, 0);
});

test('reject broad and suspended installations', async () => {
  for (const opts of [{ selection: 'all' }, { suspended: 'date' }]) {
    const f = fixture(opts);
    await assert.rejects(f.run(), /installation/);
    assert.equal(f.calls.length, 1);
  }
});

test('stop when disabled or unable to check run history', async () => {
  const f = fixture({ state: 'disabled_manually' });
  assert.equal(await f.run(), 'disabled');
  assert.equal(f.calls.at(-1), workflow);
  const broken = fixture({ failure: true });
  await assert.rejects(broken.run(), /unavailable/);
  assert.ok(!broken.calls.includes(root + '/dispatches'));
});

test('suppress running, queued and recent attempts', async () => {
  for (const run of [finished, { status: 'queued' }, { status: 'in_progress' },
                     { ...finished, event: 'schedule' }]) {
    const f = fixture({ runs: [run] });
    assert.equal(await f.run(), 'busy');
    assert.ok(!f.calls.includes(root + '/dispatches'));
  }
});

test('queue exactly one run behind an overrunning attempt', async () => {
  const overrun = { ...finished, status: 'in_progress', conclusion: null,
    created_at: new Date(now - 15 * minute).toISOString() };
  assert.equal(await fixture({ runs: [overrun] }).run(), 'sent');
  const recent = { ...overrun, created_at: finished.created_at };
  assert.equal(await fixture({ runs: [recent] }).run(), 'busy');
  for (const status of ['queued', 'pending']) {
    const f = fixture({ runs: [{ ...overrun, status }, overrun] });
    assert.equal(await f.run(), 'busy');
    assert.ok(!f.calls.includes(root + '/dispatches'));
  }
});

test('a skipped backup or rejected event cannot suppress the next tick', async () => {
  const runs = [{ ...finished, event: 'schedule' }, { ...finished, conclusion: 'skipped' }];
  assert.equal(await fixture({ runs, step: 'skipped' }).run(), 'sent');
});

test('the scheduled handler uses Workers-compatible fetch and refuses redirects', async t => {
  // Exercise the runtime adapter with a disposable test key and no network.
  const { generateKeyPairSync } = await import('node:crypto');
  const { privateKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
  const key = privateKey.export({ format: 'der', type: 'pkcs8' }).toString('base64');
  const env = { GH_APP: JSON.stringify({ client: 'test', key }) };
  const controller = { cron: triggers.crons[0], scheduledTime: Date.now(), noRetry() {} };
  const mock = t.mock.method(globalThis, 'fetch', async (url, options) => {
    assert.equal(url, 'https://api.github.com' + root + '/installation');
    assert.equal(options.redirect, 'manual');
    assert.equal(options.method, 'GET');
    return new Response(null, { status: 302, headers: { Location: 'https://example.invalid/' } });
  });
  await assert.rejects(worker.scheduled(controller, env), /GitHub HTTP 302/);
  assert.equal(mock.mock.callCount(), 1);
});

test('ignore unexpected timers even while Cloudflare propagates a change', async () => {
  await worker.scheduled({ cron: '* * * * *', scheduledTime: Date.now(), noRetry() {} }, {});
});
