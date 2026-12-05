-- For the relay (relay-worker.js): the country comes from the relay's x-fastdl-country header when it is there,
-- else from Cloudflare's own header (a direct connection). Paste into SQL Editor → Run, once.
-- (accounts.sql already has this for a new project.)
create or replace function public.check_in(p_device_key text, p_device_name text, p_platform text, p_app_version text) returns text
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  h json := nullif(current_setting('request.headers', true), '')::json;
  v_country text := nullif(upper(left(coalesce(nullif(h ->> 'x-fastdl-country', ''), h ->> 'cf-ipcountry'), 2)), 'XX');
  st text;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then return 'signed_out'; end if;
  insert into public.devices as d (user_id, device_key, name, platform, app_version, country, session_id)
  values (uid, p_device_key, left(p_device_name, 80), p_platform, left(p_app_version, 20), v_country, sid)
  on conflict (user_id, device_key) do update
    set name = excluded.name, platform = excluded.platform, app_version = excluded.app_version,
        country = coalesce(excluded.country, d.country), session_id = excluded.session_id,
        last_seen = now(), signed_out_at = null;
  update public.profiles set last_seen = now() where id = uid returning status into st;
  return case when st = 'active' then 'active' else 'disabled' end;
end $$;
