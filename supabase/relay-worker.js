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
const ALLOWED = new Set([
  "/auth/v1/token",
  "/auth/v1/logout",
  "/rest/v1/rpc/check_in",
  "/rest/v1/rpc/delete_my_account",
  "/rest/v1/rpc/sync_pull",
  "/rest/v1/rpc/sync_push",
  "/rest/v1/rpc/sync_clear_history",
  "/rest/v1/rpc/remote_heartbeat",
  "/rest/v1/rpc/remote_overview",
  "/rest/v1/rpc/remote_send_command",
  "/rest/v1/rpc/remote_ack_command",
]);

export default {
  async fetch(request) {
    const url = new URL(request.url);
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
