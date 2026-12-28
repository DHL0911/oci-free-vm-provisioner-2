// Only the Cloudflare scheduler can invoke this Worker. No public fetch handler.
const repository = 'oci-free-vm-provisioner-2';
const root = '/repos/DHL0911/' + repository;
const workflow = root + '/actions/workflows/oci-provision.yml';
const encoder = new TextEncoder();
const encode = bytes => btoa(String.fromCharCode(...bytes))
  .replace(/=/g, '').replace(/\+/g, '-').replace(/\//g, '_');
const part = obj => encode(encoder.encode(JSON.stringify(obj)));

async function appJWT(app, now) {
  const key = await crypto.subtle.importKey('pkcs8',
    Uint8Array.from(atob(app.key), c => c.charCodeAt(0)),
    { name: 'RSASSA-PKCS1-v1_5', hash: 'SHA-256' }, false, ['sign']);
  const seconds = Math.floor(now / 1000);
  const body = part({ alg: 'RS256', typ: 'JWT' }) + '.' +
    part({ iat: seconds - 60, exp: seconds + 300, iss: app.client });
  const signature = await crypto.subtle.sign(key.algorithm.name, key, encoder.encode(body));
  return body + '.' + encode(new Uint8Array(signature));
}

async function github(auth, path, payload) {
  const response = await fetch('https://api.github.com' + path, {
    // Workers supports manual mode. All 3xx responses fail the ok check below.
    method: payload ? 'POST' : 'GET', redirect: 'manual',
    headers: {
      'User-Agent': 'DHL0911-OCI-Clock', Accept: 'application/vnd.github+json',
      'Content-Type': 'application/json', Authorization: 'Bearer ' + auth,
      'X-GitHub-Api-Version': '2026-03-10'
    },
    body: payload && JSON.stringify(payload)
  });
  // Do not log API bodies, credentials or request headers.
  if (!response.ok) throw new Error('GitHub HTTP ' + response.status + ' for ' + path);
  return response.status === 204 ? null : response.json();
}

export async function tick(api, jwt, scheduledTime, now) {
  if (!Number.isSafeInteger(scheduledTime) ||
      now - scheduledTime > 300000 || scheduledTime > now + 60000) return 'stale';
  const install = await api(jwt, root + '/installation');
  if (install.repository_selection !== 'selected' || install.suspended_at) {
    throw new Error('Expected a selected-repository installation');
  }
  const { token } = await api(jwt, '/app/installations/' + install.id + '/access_tokens', {
    repositories: [repository], permissions: { actions: 'read', contents: 'write' }
  });
  const info = await api(token, workflow);
  if (info.state !== 'active') return 'disabled';
  const runs = await api(token, workflow + '/runs?per_page=10');
  // Queue one run behind an overrunning one; the workflow concurrency group serializes them.
  if (runs.workflow_runs.some(run => !['completed', 'in_progress'].includes(run.status))) return 'busy';
  for (const run of runs.workflow_runs) {
    if (run.conclusion === 'skipped' || now - Date.parse(run.created_at) >= 14 * 60000) continue;
    if (run.event !== 'schedule') return 'busy';
    // A backup that only ran the gate must not suppress the next regular tick.
    const { jobs } = await api(token, root + '/actions/runs/' + run.id + '/jobs');
    if (!jobs.some(job => job.steps?.some(step =>
      step.name === 'Attempt OCI Always Free A1.Flex launch loop' && step.conclusion === 'skipped'
    ))) return 'busy';
  }
  await api(token, root + '/dispatches', {
    event_type: 'oci-clock', client_payload: { scheduled_at: scheduledTime }
  });
  return 'sent';
}

export default {
  async scheduled(controller, env) {
    controller.noRetry();
    if (controller.cron !== '10,25,40,55 * * * *') return;
    const now = Date.now();
    const jwt = await appJWT(JSON.parse(env.GH_APP), now);
    const result = await tick(github, jwt, controller.scheduledTime, now);
    console.log('oci-clock', result, controller.scheduledTime);
  }
};
