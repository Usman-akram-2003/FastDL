// node test_relay.mjs - supabase/relay-worker.js: only the apps' whitelisted requests pass, with the caller's country.
import assert from "node:assert/strict";
const sent = [];
globalThis.fetch = async (url, init) => {
  sent.push({ url, init });
  if (url === "https://oauth2.googleapis.com/token") {
    return new Response(JSON.stringify({ id_token: "google.jwt.token" }), { status: 200, headers: { "content-type": "application/json" } });
  }
  return new Response('"active"', { status: 200, headers: { "content-type": "application/json" } });
};
const { default: relay } = await import("./supabase/relay-worker.js");
const call = (path, method = "POST", headers = {}, body = "{}", env = {}) => {
  const r = new Request("https://fastdl-api.example.workers.dev" + path, { method, headers, body: method === "POST" ? body : undefined });
  r.cf = { country: "PK" };
  return relay.fetch(r, env);
};
let r = await call("/rest/v1/rpc/check_in", "POST", { apikey: "k", authorization: "Bearer t", cookie: "secret=1", "x-fastdl-country": "US" });
assert.equal(r.status, 200);
assert.equal(sent[0].url, "https://viuochfrzqodtrvgmtij.supabase.co/rest/v1/rpc/check_in");
assert.equal(sent[0].init.headers.get("x-fastdl-country"), "PK", "the caller's real country, not what it claims");
assert.equal(sent[0].init.headers.get("authorization"), "Bearer t");
assert.equal(sent[0].init.headers.get("cookie"), null, "only the headers Supabase needs");
r = await call("/auth/v1/token?grant_type=id_token");
assert.equal(sent[1].url, "https://viuochfrzqodtrvgmtij.supabase.co/auth/v1/token?grant_type=id_token");
for (const path of [
  "/rest/v1/rpc/get_my_plan",
  "/rest/v1/rpc/sync_pull",
  "/rest/v1/rpc/sync_push",
  "/rest/v1/rpc/sync_clear_history",
  "/rest/v1/rpc/remote_heartbeat",
  "/rest/v1/rpc/remote_overview",
  "/rest/v1/rpc/remote_send_command",
  "/rest/v1/rpc/remote_ack_command",
]) {
  assert.equal((await call(path, "POST", { apikey: "k", authorization: "Bearer t" })).status, 200, `${path} must pass`);
}
// Google OAuth broker: capability check, unconfigured 503, bad redirect 400, valid exchange -> Google + Supabase
let gCap = await (await call("/auth/google-exchange", "GET")).json();
assert.equal(gCap.enabled, false);
assert.equal((await call("/auth/google-exchange", "POST", {}, JSON.stringify({ code: "c", code_verifier: "v", redirect_uri: "http://127.0.0.1:9614/auth/callback" }))).status, 503);
const gEnv = { GOOGLE_CLIENT_ID: "custom-desktop.apps.googleusercontent.com", GOOGLE_CLIENT_SECRET: "test-secret" };
gCap = await (await call("/auth/google-exchange", "GET", {}, undefined, gEnv)).json();
assert.equal(gCap.enabled, true);
assert.equal(gCap.client_id, "custom-desktop.apps.googleusercontent.com");
assert.equal((await call("/auth/google-exchange", "POST", {}, JSON.stringify({ code: "c", code_verifier: "v", redirect_uri: "https://evil.example/cb" }), gEnv)).status, 400);
r = await call("/auth/google-exchange", "POST", { apikey: "k" }, JSON.stringify({ code: "c", code_verifier: "v", redirect_uri: "http://127.0.0.1:9614/auth/callback", nonce: "n1" }), gEnv);
assert.equal(r.status, 200);
assert.equal(sent[sent.length - 2].url, "https://oauth2.googleapis.com/token");
assert.equal(sent[sent.length - 1].url, "https://viuochfrzqodtrvgmtij.supabase.co/auth/v1/token?grant_type=id_token");

for (const [path, method] of [["/rest/v1/profiles", "POST"], ["/rest/v1/user_settings", "POST"], ["/rest/v1/download_history", "POST"], ["/rest/v1/device_transfers", "POST"], ["/rest/v1/remote_commands", "POST"], ["/rest/v1/rpc/admin_set_status", "POST"], ["/auth/v1/token", "GET"], ["/auth/v1/admin/users", "POST"]]) {
  assert.equal((await call(path, method)).status, 404, `${method} ${path} must not pass`);
}
assert.equal(sent.length, 12);
r = await call("/auth/passkey", "GET");
assert.match(r.headers.get("content-security-policy"), /form-action http:\/\/127\.0\.0\.1:9614;/, "a passkey answer goes to FastDL's port only");
const page = await r.text();
assert.match(page, /port !== 9614/);
assert.doesNotMatch(page, /setTimeout\(run/, "never without the user's click");
console.log("relay: 26 scenarios passed");
