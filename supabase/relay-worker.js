// FastDL's relay to its Supabase project, for networks that block supabase.co (seen: a mobile carrier in Pakistan).
// Cloudflare (free plan): Workers & Pages → Create → Worker → name it "fastdl" → Deploy → Edit code → replace
// everything with this file → Deploy. Its address (FastDL's: https://fastdl.usmanakrammu.workers.dev) goes into the apps.
//
// It passes on only what the apps use: sign-in tokens, MFA (TOTP), Passkeys (WebAuthn), check-in, sync, remote control,
// deleting the account, and signing out. Anything else gets 404. It also serves /.well-known/assetlinks.json for Android
// Credential Manager Passkeys and /auth/passkey as the HTTPS Windows Hello bridge.
const SUPABASE = "https://viuochfrzqodtrvgmtij.supabase.co";
const GOOGLE_DESKTOP_CLIENT_ID = "486367362053-5ma8qkhv8hpanrkr9bnql4hg59v0aasr.apps.googleusercontent.com";
const LOOPBACK_CB = /^http:\/\/127\.0\.0\.1:\d{2,5}\/auth\/callback$/;

const ANDROID_ASSET_LINKS = [
  {
    relation: [
      "delegate_permission/common.handle_all_urls",
      "delegate_permission/common.get_login_creds",
    ],
    target: {
      namespace: "android_app",
      package_name: "dev.fastdl.android",
      sha256_cert_fingerprints: [ // debug key, then the release key (signs the GitHub release APKs)
        "3E:3F:19:19:9C:59:8C:FA:5D:38:A7:3E:A5:D2:DE:7C:A5:85:BB:AA:D7:54:CF:AB:A8:19:08:61:C7:36:52:71",
        "22:B7:54:7E:AD:0B:FD:79:CE:50:4B:27:0D:A2:5A:C8:2D:0B:F2:9A:1E:F6:85:EC:8D:58:93:4A:4D:82:12:00",
      ],
    },
  },
];

const ALLOWED_POST = new Set([
  "/auth/v1/token",
  "/auth/v1/logout",
  "/auth/v1/factors",
  "/auth/v1/passkeys/registration/options",
  "/auth/v1/passkeys/registration/verify",
  "/auth/v1/passkeys/authentication/options",
  "/auth/v1/passkeys/authentication/verify",
  "/rest/v1/rpc/check_in",
  "/rest/v1/rpc/get_my_plan",
  "/rest/v1/rpc/delete_my_account",
  "/rest/v1/rpc/sync_pull",
  "/rest/v1/rpc/sync_push",
  "/rest/v1/rpc/sync_clear_history",
  "/rest/v1/rpc/remote_heartbeat",
  "/rest/v1/rpc/remote_overview",
  "/rest/v1/rpc/remote_send_command",
  "/rest/v1/rpc/remote_ack_command",
]);

const ALLOWED_GET = new Set([
  "/auth/v1/user",
  "/auth/v1/settings",
  "/auth/v1/passkeys",
]);

const UUID_RE = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
const FACTOR_ACTION_RE = new RegExp(`^/auth/v1/factors/${UUID_RE}/(challenge|verify)$`);
const FACTOR_ID_RE = new RegExp(`^/auth/v1/factors/${UUID_RE}$`);
const PASSKEY_ID_RE = new RegExp(`^/auth/v1/passkeys/${UUID_RE}$`);

function isAllowedProxy(method, pathname) {
  if (method === "POST") {
    return ALLOWED_POST.has(pathname) || FACTOR_ACTION_RE.test(pathname);
  }
  if (method === "GET") {
    return ALLOWED_GET.has(pathname);
  }
  if (method === "DELETE") {
    return FACTOR_ID_RE.test(pathname) || PASSKEY_ID_RE.test(pathname);
  }
  if (method === "PUT") {
    return PASSKEY_ID_RE.test(pathname);
  }
  return false;
}

function jsonRes(obj, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json", ...extraHeaders },
  });
}

// Self-contained Windows Hello / WebAuthn bridge page served over HTTPS on the Relying Party domain.
// Receives only public WebAuthn challenge options via URL #fragment (never access tokens) and posts the
// signed assertion/attestation back to FastDL on 127.0.0.1:9614/auth/passkey-callback with the state nonce.
const PASSKEY_BRIDGE_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>FastDL Passkey</title>
<style>
  :root { --bg:#0d1117; --card:#161b22; --line:#2a313c; --text:#e6edf3; --muted:#8b949e; --accent:#2f81f7; --err:#f85149; }
  @media (prefers-color-scheme: light) {
    :root { --bg:#f3f5f8; --card:#ffffff; --line:#d4dce6; --text:#161b22; --muted:#59636e; --accent:#2563eb; --err:#cf222e; }
  }
  * { box-sizing:border-box; font-family:"Segoe UI",system-ui,-apple-system,sans-serif; }
  body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:24px; background:var(--bg); color:var(--text); }
  .card { width:100%; max-width:380px; background:var(--card); border:1px solid var(--line); border-radius:16px; padding:28px 24px; text-align:center; }
  .badge { width:52px; height:52px; border-radius:14px; background:var(--accent); color:#fff; font-weight:800; font-size:20px; display:inline-flex; align-items:center; justify-content:center; margin-bottom:14px; }
  h1 { margin:0 0 8px; font-size:20px; }
  p { margin:0 0 18px; color:var(--muted); font-size:13.5px; line-height:1.45; }
  .err { color:var(--err); margin-bottom:14px; font-size:13px; display:none; }
  button { width:100%; height:42px; border-radius:10px; border:0; background:var(--accent); color:#fff; font-weight:600; font-size:14px; cursor:pointer; }
  button:disabled { opacity:.6; cursor:default; }
</style>
</head>
<body>
<div class="card">
  <div class="badge">FD</div>
  <h1 id="title">FastDL Passkey</h1>
  <p id="msg">Preparing Windows Hello / Security Key...</p>
  <div id="err" class="err"></div>
  <button id="go" type="button">Continue with Passkey</button>
</div>
<form id="cb" method="POST" style="display:none">
  <input type="hidden" name="state" id="fState">
  <input type="hidden" name="mode" id="fMode">
  <input type="hidden" name="payload" id="fPayload">
  <input type="hidden" name="error" id="fError">
</form>
<script>
(function() {
  const b64uToBuf = (s) => {
    const pad = "=".repeat((4 - (s.length % 4)) % 4);
    const raw = atob(s.replace(/-/g, "+").replace(/_/g, "/") + pad);
    const out = new Uint8Array(raw.length);
    for (let i = 0; i < raw.length; i++) out[i] = raw.charCodeAt(i);
    return out;
  };
  const bufToB64u = (buf) => {
    const bytes = buf instanceof Uint8Array ? buf : new Uint8Array(buf);
    let s = "";
    for (let i = 0; i < bytes.length; i++) s += String.fromCharCode(bytes[i]);
    return btoa(s).replace(/\\+/g, "-").replace(/\\//g, "_").replace(/=+$/, "");
  };
  const hash = new URLSearchParams(location.hash.replace(/^#/, ""));
  const mode = hash.get("mode");
  const port = Number(hash.get("port"));
  const state = hash.get("state") || "";
  const optsRaw = hash.get("opts") || "";
  const titleEl = document.getElementById("title");
  const msgEl = document.getElementById("msg");
  const errEl = document.getElementById("err");
  const goBtn = document.getElementById("go");

  function showErr(t) {
    errEl.textContent = t;
    errEl.style.display = "block";
    goBtn.disabled = false;
  }

  if ((mode !== "signin" && mode !== "register") || port !== 9614 || state.length < 16 || !optsRaw) {
    titleEl.textContent = "Invalid Passkey request";
    msgEl.textContent = "Please start Passkey sign-in again from FastDL.";
    goBtn.style.display = "none";
    return;
  }

  let parsed;
  try {
    parsed = JSON.parse(new TextDecoder().decode(b64uToBuf(optsRaw)));
  } catch (e) {
    titleEl.textContent = "Invalid Passkey challenge";
    msgEl.textContent = "Please start again from FastDL.";
    goBtn.style.display = "none";
    return;
  }
  const pub = parsed.publicKey || parsed.options || parsed;
  titleEl.textContent = mode === "register" ? "Add a Passkey to FastDL" : "Sign in to FastDL";
  msgEl.textContent = mode === "register"
    ? "Only continue if you just chose to add a passkey in FastDL. Windows Hello (PIN, fingerprint, face) or a security key comes next."
    : "Only continue if you just chose passkey sign-in in FastDL. Didn't? Close this tab: someone else may be trying to sign in as you.";

  function postBack(payloadObj, errorText) {
    const form = document.getElementById("cb");
    form.action = "http://127.0.0.1:" + port + "/auth/passkey-callback";
    document.getElementById("fState").value = state;
    document.getElementById("fMode").value = mode;
    document.getElementById("fPayload").value = payloadObj ? JSON.stringify(payloadObj) : "";
    document.getElementById("fError").value = errorText || "";
    form.submit();
  }

  function serializeCredential(cred) {
    if (typeof cred.toJSON === "function") return cred.toJSON();
    const res = cred.response;
    const out = {
      id: cred.id,
      rawId: bufToB64u(cred.rawId),
      type: cred.type,
      clientExtensionResults: cred.getClientExtensionResults ? cred.getClientExtensionResults() : {},
      response: { clientDataJSON: bufToB64u(res.clientDataJSON) },
    };
    if (cred.authenticatorAttachment) out.authenticatorAttachment = cred.authenticatorAttachment;
    if (res.attestationObject) {
      out.response.attestationObject = bufToB64u(res.attestationObject);
      if (typeof res.getTransports === "function") out.response.transports = res.getTransports();
    } else {
      out.response.authenticatorData = bufToB64u(res.authenticatorData);
      out.response.signature = bufToB64u(res.signature);
      if (res.userHandle) out.response.userHandle = bufToB64u(res.userHandle);
    }
    return out;
  }

  async function run() {
    if (!window.PublicKeyCredential || !navigator.credentials) {
      showErr("This browser doesn't support Passkeys. Try Microsoft Edge or Chrome.");
      return;
    }
    errEl.style.display = "none";
    goBtn.disabled = true;
    try {
      const pk = JSON.parse(JSON.stringify(pub));
      if (typeof pk.challenge === "string") pk.challenge = b64uToBuf(pk.challenge);
      if (pk.user && typeof pk.user.id === "string") pk.user.id = b64uToBuf(pk.user.id);
      if (Array.isArray(pk.excludeCredentials)) {
        pk.excludeCredentials = pk.excludeCredentials.map((c) => ({ ...c, id: typeof c.id === "string" ? b64uToBuf(c.id) : c.id }));
      }
      if (Array.isArray(pk.allowCredentials)) {
        pk.allowCredentials = pk.allowCredentials.map((c) => ({ ...c, id: typeof c.id === "string" ? b64uToBuf(c.id) : c.id }));
      }
      const cred = mode === "register"
        ? await navigator.credentials.create({ publicKey: pk })
        : await navigator.credentials.get({ publicKey: pk });
      if (!cred) throw new Error("No passkey returned.");
      msgEl.textContent = "Verified! Returning to FastDL...";
      postBack(serializeCredential(cred), "");
    } catch (e) {
      const m = (e && e.name === "NotAllowedError") ? "Passkey prompt was cancelled or timed out. Click below to try again." : (e && e.message) || "Passkey failed.";
      showErr(m);
    }
  }

  goBtn.addEventListener("click", run); // never by itself: any website can open this page
})();
</script>
</body>
</html>`;

export default {
  async fetch(request, env = {}) {
    const url = new URL(request.url);

    // Android Digital Asset Links for native Credential Manager Passkeys
    if (request.method === "GET" && url.pathname === "/.well-known/assetlinks.json") {
      return jsonRes(ANDROID_ASSET_LINKS, 200, { "cache-control": "public, max-age=3600" });
    }

    // Windows HTTPS Passkey bridge (Windows Hello / Security Keys)
    if (request.method === "GET" && url.pathname === "/auth/passkey") {
      return new Response(PASSKEY_BRIDGE_HTML, {
        status: 200,
        headers: {
          "content-type": "text/html; charset=utf-8",
          "cache-control": "no-store",
          "x-frame-options": "DENY",
          "content-security-policy": "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; form-action http://127.0.0.1:9614; frame-ancestors 'none'",
        },
      });
    }

    // Clean Google Sign-In broker for Windows ("Sign in to FastDL" instead of supabase.co):
    // holds GOOGLE_CLIENT_SECRET strictly as an encrypted Cloudflare Worker Secret, never in GitHub or FastDL.exe.
    if (url.pathname === "/auth/google-exchange") {
      const clientId = (env && env.GOOGLE_CLIENT_ID) || GOOGLE_DESKTOP_CLIENT_ID;
      const configured = Boolean(env && env.GOOGLE_CLIENT_SECRET && clientId);
      if (request.method === "GET") return jsonRes({ enabled: configured, client_id: clientId });
      if (request.method !== "POST") return new Response("Not found", { status: 404 });
      if (!configured) return jsonRes({ error: "google_exchange_unconfigured" }, 503);
      let body;
      try { body = await request.json(); } catch { return jsonRes({ error: "bad_json" }, 400); }
      const { code, code_verifier, redirect_uri, nonce } = body || {};
      if (!code || !code_verifier || !LOOPBACK_CB.test(String(redirect_uri || ""))) {
        return jsonRes({ error: "invalid_request" }, 400);
      }
      const gParams = new URLSearchParams({
        code: String(code),
        client_id: clientId,
        client_secret: env.GOOGLE_CLIENT_SECRET,
        redirect_uri: String(redirect_uri),
        grant_type: "authorization_code",
        code_verifier: String(code_verifier),
      });
      const gRes = await fetch("https://oauth2.googleapis.com/token", {
        method: "POST",
        headers: { "content-type": "application/x-www-form-urlencoded" },
        body: gParams.toString(),
      });
      const gJson = await gRes.json().catch(() => ({}));
      if (!gRes.ok || !gJson.id_token) {
        return jsonRes({ error: gJson.error || "google_exchange_failed", msg: gJson.error_description || "" }, 400);
      }
      const headers = new Headers({ "content-type": "application/json" });
      for (const name of ["apikey", "authorization"]) {
        const value = request.headers.get(name);
        if (value) headers.set(name, value);
      }
      headers.set("x-fastdl-country", (request.cf && request.cf.country) || "");
      const sbBody = { provider: "google", id_token: gJson.id_token };
      if (nonce) sbBody.nonce = String(nonce);
      const answer = await fetch(SUPABASE + "/auth/v1/token?grant_type=id_token", {
        method: "POST", headers, body: JSON.stringify(sbBody),
      });
      return new Response(answer.body, {
        status: answer.status,
        headers: { "content-type": answer.headers.get("content-type") || "application/json" },
      });
    }

    if (!isAllowedProxy(request.method, url.pathname)) return new Response("Not found", { status: 404 });
    const headers = new Headers();
    for (const name of ["apikey", "authorization", "content-type"]) {
      const value = request.headers.get(name);
      if (value) headers.set(name, value);
    }
    headers.set("x-fastdl-country", (request.cf && request.cf.country) || "");
    const init = { method: request.method, headers };
    if (request.method === "POST" || request.method === "PUT") init.body = request.body;
    const answer = await fetch(SUPABASE + url.pathname + url.search, init);
    return new Response(answer.body, {
      status: answer.status,
      headers: { "content-type": answer.headers.get("content-type") || "application/json" },
    });
  },
};
