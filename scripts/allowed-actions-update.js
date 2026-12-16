#!/usr/bin/env node
// For each open Renovate PR that updates wrapper action pins, posts (or updates) a PR comment
// containing the full organization allow-list with the proposed pins applied, ready to be copied
// into the organization's Actions settings. Renovate PRs are notifications only; the allow-list
// remains the source of truth for the generated wrappers. Uses only Node.js built-ins.
const fs = require('fs');
const path = require('path');
const { obtainAppInstallationToken } = require('./lib/github-app');

const OUTPUT_DIR = process.env.OUTPUT_DIR || 'actions/3rdparty';
const MARKER = '<!-- allowed-actions-update -->';
const USES_LINE = /^([+-])\s*uses:\s*([^/\s]+\/[^@\s]+)@([0-9a-f]{40})(?:\s+#\s*(\S+))?\s*$/i;

const WRAPPER_USES_LINE = /^\s*uses:\s*([^/\s]+\/[^@\s]+)@([0-9a-f]{40})(?:\s+#\s*(\S+))?\s*$/im;

// Returns the upstream pin of each generated wrapper under <dir>/<owner>/<repo>/v<major>/action.yml.
function readWrapperPins(dir) {
  const pins = [];
  if (!fs.existsSync(dir)) return pins;
  for (const owner of fs.readdirSync(dir)) {
    for (const repo of fs.readdirSync(path.join(dir, owner))) {
      for (const major of fs.readdirSync(path.join(dir, owner, repo))) {
        const file = path.join(dir, owner, repo, major, 'action.yml');
        if (!/^v\d+$/.test(major) || !fs.existsSync(file)) continue;
        const m = fs.readFileSync(file, 'utf8').match(WRAPPER_USES_LINE);
        pins.push({ action: `${owner}/${repo}`, major: parseInt(major.slice(1), 10), file: path.posix.join(dir, owner, repo, major, 'action.yml'),
          sha: m ? m[2].toLowerCase() : null, version: m ? m[3] || null : null });
      }
    }
  }
  return pins;
}

// Renovate package rules disabling major updates for every wrapper that has a newer major wrapper
// next to it; the newest wrapper already reports new major versions.
function olderMajorRules(pins) {
  const newest = {};
  for (const p of pins) newest[p.action] = Math.max(newest[p.action] ?? -1, p.major);
  const files = pins.filter(p => p.major < newest[p.action]).map(p => p.file).sort();
  return files.length ? [{ description: 'Generated: older major wrappers that have a newer major wrapper',
    matchManagers: ['github-actions'], matchFileNames: files, matchUpdateTypes: ['major'], enabled: false }] : [];
}

function majorOf(version) {
  const m = (version || '').match(/^v?(\d+)/);
  return m ? parseInt(m[1], 10) : null;
}

// Extracts old/new `uses:` pins from the unified-diff patches of the PR's changed files.
function parseChanges(files) {
  const changes = [];
  for (const file of files) {
    if (!/^actions\/3rdparty\/.+\/action\.ya?ml$/.test(file.filename) || !file.patch) continue;
    const removed = [];
    const added = [];
    for (const line of file.patch.split('\n')) {
      const m = line.match(USES_LINE);
      if (!m) continue;
      const pin = { action: m[2], sha: m[3].toLowerCase(), version: m[4] || null };
      (m[1] === '-' ? removed : added).push(pin);
    }
    for (const from of removed) {
      const idx = added.findIndex(a => a.action === from.action);
      if (idx < 0) continue;
      const [to] = added.splice(idx, 1);
      const oldMajor = majorOf(from.version);
      const newMajor = majorOf(to.version);
      changes.push({ file: file.filename, action: from.action, from, to,
        major: oldMajor !== null && newMajor !== null && newMajor !== oldMajor });
    }
  }
  return changes;
}

// Minor/patch updates replace the old pin in place; major updates add the new pin and keep the old
// one, so the generator produces a new v<major> wrapper without removing the existing one.
function computeAllowList(patterns, changes) {
  const result = [...patterns];
  const rows = [];
  for (const c of changes) {
    const oldPattern = `${c.action}@${c.from.sha}`;
    const newPattern = `${c.action}@${c.to.sha}`;
    const oldIdx = result.indexOf(oldPattern);
    const alreadyAllowed = result.includes(newPattern);
    let change;
    if (c.major) {
      if (!alreadyAllowed) result.push(newPattern);
      change = alreadyAllowed ? 'already allowed' : 'add (new major version)';
    } else if (alreadyAllowed) {
      if (oldIdx >= 0) result.splice(oldIdx, 1);
      change = oldIdx >= 0 ? 'remove old pin (new pin already allowed)' : 'already allowed';
    } else if (oldIdx >= 0) {
      result[oldIdx] = newPattern;
      change = 'replace';
    } else {
      result.push(newPattern);
      change = 'add (old pin not found in allow-list)';
    }
    rows.push({ ...c, oldPattern, newPattern, change });
  }
  return { patterns: result, rows, changed: JSON.stringify(result) !== JSON.stringify(patterns) };
}

// Lists actions with multiple entries in the proposed allow-list, so an admin can decide whether
// older major versions (or superseded pins that no wrapper uses) can be removed.
function multiEntryActions(patterns, wrapperPins, changes) {
  const known = {};
  for (const p of wrapperPins) if (p.sha) known[`${p.action}@${p.sha}`] = { version: p.version, usage: `v${p.major} wrapper` };
  for (const c of changes) known[`${c.action}@${c.to.sha}`] = { version: c.to.version, usage: `v${majorOf(c.to.version) ?? '?'} wrapper (proposed${c.major ? ', new major version' : ''})` };
  const byAction = {};
  for (const pattern of patterns) {
    const m = pattern.match(/^([^@*]+)@([0-9a-f]{40})$/i);
    if (m) (byAction[m[1]] = byAction[m[1]] || []).push(pattern);
  }
  return Object.entries(byAction).filter(([, entries]) => entries.length > 1).map(([action, entries]) => ({
    action, entries: entries.map(pattern => ({ pattern, ...(known[pattern] || { version: null, usage: 'not used by any wrapper (superseded pin)' }) }))
  }));
}

function renderComment({ org, repo, settings, result, multiEntries = [] }) {
  const lines = [MARKER, '## Proposed organization allow-list update', ''];
  lines.push('**Do not merge this PR.** Wrapper actions are generated from the organization allow-list;',
    'this PR only signals that newer releases (at least 7 days old) are available.', '');
  lines.push('| Action | Current | Proposed | Allow-list change |', '| --- | --- | --- | --- |');
  for (const r of result.rows) {
    lines.push(`| \`${r.action}\` | ${r.from.version || '?'} \`${r.from.sha}\` | ${r.to.version || '?'} \`${r.to.sha}\` | ${r.change} |`);
  }
  lines.push('');
  if (multiEntries.length) {
    lines.push('### Actions with multiple allow-list entries', '',
      'Consider removing entries for older major versions that are no longer needed by consumer repositories',
      '(the corresponding wrapper is removed by the next generator run), and superseded pins that no wrapper uses.', '',
      '| Action | Entry | Version | Used by |', '| --- | --- | --- | --- |');
    for (const a of multiEntries) {
      for (const e of a.entries) lines.push(`| \`${a.action}\` | \`${e.pattern}\` | ${e.version || '?'} | ${e.usage} |`);
    }
    lines.push('');
  }
  if (!result.changed) {
    lines.push('The organization allow-list already contains all proposed pins. Run the generator workflow (see below)',
      'to update the wrapper actions; this PR is closed automatically once they are up to date.');
  } else {
    lines.push(`### Steps`, '',
      `1. Replace the allowed actions list at https://github.com/organizations/${org}/settings/actions with the`,
      '   block below (or run the `gh api` command, which requires org admin permissions).',
      `2. Run the generator: \`gh workflow run local-generate-composites.yml -R ${repo}\` (also runs daily).`,
      '3. Review and merge the resulting `chore: update generated composite actions` PR.',
      '4. Renovate closes this PR automatically once `main` contains the updated pins.', '',
      '<details><summary>Full allowed actions list</summary>', '', '```text',
      result.patterns.join(',\n'), '```', '</details>', '',
      '<details><summary>Equivalent <code>gh api</code> command</summary>', '', '```bash',
      `gh api -X PUT orgs/${org}/actions/permissions/selected-actions --input - <<'EOF'`,
      JSON.stringify({ github_owned_allowed: settings.github_owned_allowed,
        verified_allowed: settings.verified_allowed, patterns_allowed: result.patterns }, null, 2),
      'EOF', '```', '</details>');
  }
  return lines.join('\n') + '\n';
}

async function main() {
  const { ORG, GITHUB_REPOSITORY: repo, GH_TOKEN, GH_APP_ID, GH_APP_PRIVATE_KEY } = process.env;
  if (!ORG || !repo || !GH_TOKEN) throw new Error('ORG, GITHUB_REPOSITORY and GH_TOKEN are required');
  const api = async (token, url, opts = {}) => {
    const res = await fetch(url.startsWith('http') ? url : `https://api.github.com/${url}`, {
      ...opts,
      headers: { Accept: 'application/vnd.github+json', Authorization: `Bearer ${token}`,
        'User-Agent': 'fortify-allowed-actions-update', ...(opts.headers || {}) }
    });
    if (!res.ok) throw new Error(`HTTP ${res.status} for ${url}: ${await res.text()}`);
    return res.json();
  };
  const paged = async (token, url) => {
    const all = [];
    for (let page = 1; ; page++) {
      const items = await api(token, `${url}${url.includes('?') ? '&' : '?'}per_page=100&page=${page}`);
      all.push(...items);
      if (items.length < 100) return all;
    }
  };

  const prs = (await paged(GH_TOKEN, `repos/${repo}/pulls?state=open`))
    .filter(pr => pr.head.ref.startsWith('renovate/') && pr.head.repo && pr.head.repo.full_name === repo);
  if (!prs.length) {
    console.log('No open Renovate PRs');
    return;
  }

  const appToken = await obtainAppInstallationToken(ORG, GH_APP_ID, GH_APP_PRIVATE_KEY);
  if (!appToken) throw new Error('Failed to obtain GitHub App installation token for reading the allow-list');
  const settings = await api(appToken, `orgs/${ORG}/actions/permissions/selected-actions`);
  const patterns = Array.isArray(settings.patterns_allowed) ? settings.patterns_allowed : [];

  const wrapperPins = readWrapperPins(OUTPUT_DIR);
  for (const pr of prs) {
    const changes = parseChanges(await paged(GH_TOKEN, `repos/${repo}/pulls/${pr.number}/files`));
    if (!changes.length) {
      console.log(`PR #${pr.number}: no wrapper pin changes found`);
      continue;
    }
    const result = computeAllowList(patterns, changes);
    const multiEntries = multiEntryActions(result.patterns, wrapperPins, changes);
    const body = renderComment({ org: ORG, repo, settings, result, multiEntries });
    const comments = await paged(GH_TOKEN, `repos/${repo}/issues/${pr.number}/comments`);
    const existing = comments.find(c => c.body && c.body.startsWith(MARKER));
    if (existing && existing.body === body) {
      console.log(`PR #${pr.number}: allow-list comment is up to date`);
    } else if (existing) {
      await api(GH_TOKEN, `repos/${repo}/issues/comments/${existing.id}`, { method: 'PATCH', body: JSON.stringify({ body }) });
      console.log(`PR #${pr.number}: updated allow-list comment`);
    } else {
      await api(GH_TOKEN, `repos/${repo}/issues/${pr.number}/comments`, { method: 'POST', body: JSON.stringify({ body }) });
      console.log(`PR #${pr.number}: added allow-list comment`);
    }
  }
}

module.exports = { parseChanges, computeAllowList, readWrapperPins, olderMajorRules, multiEntryActions, renderComment, main };

if (require.main === module) {
  // `--renovate-config` prints the generated Renovate global config instead of commenting on PRs.
  const run = process.argv[2] === '--renovate-config'
    ? async () => console.log(JSON.stringify({ packageRules: olderMajorRules(readWrapperPins(OUTPUT_DIR)) }))
    : main;
  run().catch(err => {
    console.error(err.message || err);
    process.exit(1);
  });
}
