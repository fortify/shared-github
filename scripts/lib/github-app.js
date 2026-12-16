// Obtains a GitHub App installation token for an organization, using only Node.js built-ins.
function base64UrlEncode(buf) {
  return buf.toString('base64').replace(/=/g,'').replace(/\+/g,'-').replace(/\//g,'_');
}

function createJwt(appId, privateKey) {
  const header = { alg: 'RS256', typ: 'JWT' };
  const iat = Math.floor(Date.now() / 1000);
  const exp = iat + (9 * 60); // 9 minutes
  const payload = { iat, exp, iss: appId };
  const signingInput = `${base64UrlEncode(Buffer.from(JSON.stringify(header)))}.${base64UrlEncode(Buffer.from(JSON.stringify(payload)))}`;
  const crypto = require('crypto');
  const sign = crypto.createSign('RSA-SHA256');
  sign.update(signingInput);
  const signature = sign.sign(privateKey, 'base64');
  const signatureUrl = signature.replace(/=/g,'').replace(/\+/g,'-').replace(/\//g,'_');
  return `${signingInput}.${signatureUrl}`;
}

async function obtainAppInstallationToken(org, appId, privateKey) {
  if (!appId || !privateKey) return null;
  try {
    const jwt = createJwt(appId, privateKey);
    // find installation for org
    const installUrl = `https://api.github.com/orgs/${org}/installation`;
    const res = await fetch(installUrl, { headers: { Authorization: `Bearer ${jwt}`, Accept: 'application/vnd.github+json' } });
    if (!res.ok) {
      const txt = await res.text();
      console.warn(`Could not find installation for org ${org}: ${res.status} ${txt}`);
      return null;
    }
    const inst = await res.json();
    const iid = inst.id;
    const tokenUrl = `https://api.github.com/app/installations/${iid}/access_tokens`;
    const tokenRes = await fetch(tokenUrl, { method: 'POST', headers: { Authorization: `Bearer ${jwt}`, Accept: 'application/vnd.github+json' } });
    if (!tokenRes.ok) {
      const txt = await tokenRes.text();
      console.warn(`Could not create installation token: ${tokenRes.status} ${txt}`);
      return null;
    }
    const tok = await tokenRes.json();
    return tok.token;
  } catch (err) {
    console.warn('Error obtaining app installation token', err.message || err);
    return null;
  }
}

module.exports = { obtainAppInstallationToken };
