// FastDL's relay to its Supabase project, for networks that block supabase.co (seen: a mobile carrier in Pakistan).
// Cloudflare (free plan): Workers & Pages → Create → Worker → name it "fastdl" → Deploy → Edit code → replace
// everything with this file → Deploy. Its address (FastDL's: https://fastdl.usmanakrammu.workers.dev) goes into the apps.
//
// It passes on only what the apps use, as POST: sign-in tokens, check-in, deleting the account, signing out. Anything
// else gets 404. It holds no secrets: the apps send their own publishable key and sign-in token, as they would to
// Supabase directly. It adds the caller's country (x-fastdl-country), because Supabase would otherwise see the relay's.
// ponytail: Supabase rate-limits sign-ins per address and sees Cloudflare's here; fine at FastDL's size, revisit if
// sign-ins ever get "too many requests".
const SUPABASE = "https://viuochfrzqodtrvgmtij.supabase.co";
const GOOGLE_DESKTOP_CLIENT_ID = "486367362053-5ma8qkhv8hpanrkr9bnql4hg59v0aasr.apps.googleusercontent.com";
const LOOPBACK_CB = /^http:\/\/127\.0\.0\.1:\d{2,5}\/auth\/callback$/;
const ALLOWED = new Set([
  "/auth/v1/token",
  "/auth/v1/logout",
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

function jsonRes(obj, status = 200) {
  return new Response(JSON.stringify(obj), { status, headers: { "content-type": "application/json" } });
}

export default {
  async fetch(request, env = {}) {
    const url = new URL(request.url);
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

    if (request.method !== "POST" || !ALLOWED.has(url.pathname)) return new Response("Not found", { status: 404 });
    const headers = new Headers();
    for (const name of ["apikey", "authorization", "content-type"]) {
      const value = request.headers.get(name);
      if (value) headers.set(name, value);
    }
    headers.set("x-fastdl-country", (request.cf && request.cf.country) || "");
    const answer = await fetch(SUPABASE + url.pathname + url.search, { method: "POST", headers, body: request.body });
    return new Response(answer.body, {
      status: answer.status,
      headers: { "content-type": answer.headers.get("content-type") || "application/json" },
    });
  },
};
