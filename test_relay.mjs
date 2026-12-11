// node test_relay.mjs - supabase/relay-worker.js: only the apps' four requests pass, with the caller's country.
import assert from "node:assert/strict";
const sent = [];
globalThis.fetch = async (url, init) => { sent.push({ url, init }); return new Response('"active"', { status: 200, headers: { "content-type": "application/json" } }); };
const { default: relay } = await import("./supabase/relay-worker.js");
const call = (path, method = "POST", headers = {}) => {
  const r = new Request("https://fastdl-api.example.workers.dev" + path, { method, headers, body: method === "POST" ? "{}" : undefined });
  r.cf = { country: "PK" };
  return relay.fetch(r);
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
for (const [path, method] of [["/rest/v1/profiles", "POST"], ["/rest/v1/user_settings", "POST"], ["/rest/v1/download_history", "POST"], ["/rest/v1/device_transfers", "POST"], ["/rest/v1/remote_commands", "POST"], ["/rest/v1/rpc/admin_set_status", "POST"], ["/auth/v1/token", "GET"], ["/auth/v1/admin/users", "POST"]]) {
  assert.equal((await call(path, method)).status, 404, `${method} ${path} must not pass`);
}
assert.equal(sent.length, 9);
console.log("relay: 17 scenarios passed");
