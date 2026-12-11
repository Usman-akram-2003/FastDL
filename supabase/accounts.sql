-- FastDL accounts: who signs in (Google, through Supabase Auth), their devices, and what an admin did.
-- Paste the whole file into Supabase → SQL Editor → Run (once). Free for everyone: no plans yet.
--
-- The apps touch the database only through check_in(). The admin page reads through the rules at the bottom and acts
-- only through the admin_* functions, which check that the caller is in public.admins. Nobody can write the tables
-- directly: there are no insert/update/delete rules, so Row Level Security refuses it.

create table public.profiles (
  id uuid primary key references auth.users on delete cascade,
  email text,
  name text,
  status text not null default 'active' check (status in ('active', 'disabled')),
  created_at timestamptz not null default now(),
  last_seen timestamptz
);

create table public.devices (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles on delete cascade,
  device_key text not null check (length(device_key) between 16 and 64), -- random, made by the app; no hardware ID
  name text check (length(name) <= 80),
  platform text check (platform in ('windows', 'android')),
  app_version text check (length(app_version) <= 20),
  country text,                                      -- from the connection (two letters), never from GPS
  session_id uuid,                                   -- the sign-in this device uses (Sign out ends it)
  first_seen timestamptz not null default now(),
  last_seen timestamptz not null default now(),
  signed_out_at timestamptz,
  unique (user_id, device_key)
);

create table public.admins (user_id uuid primary key references auth.users on delete cascade);

create table public.admin_log (
  id bigint generated always as identity primary key,
  admin_id uuid not null,
  action text not null,
  user_id uuid,
  device_id uuid,
  at timestamptz not null default now()
);

create function public.is_admin() returns boolean
language sql stable security definer set search_path = '' as $$
  select exists (select 1 from public.admins where user_id = auth.uid())
$$;

-- every new Google sign-in gets a profile
create function public.new_user() returns trigger
language plpgsql security definer set search_path = '' as $$
begin
  insert into public.profiles (id, email, name)
  values (new.id, new.email, coalesce(new.raw_user_meta_data ->> 'full_name', new.raw_user_meta_data ->> 'name'));
  return new;
end $$;

create trigger fastdl_new_user after insert on auth.users for each row execute function public.new_user();

-- The apps call this at start and once a day. It records the device and answers:
-- 'active', 'disabled' (the admin deactivated the user) or 'signed_out' (this device's sign-in was ended).
create function public.check_in(p_device_key text, p_device_name text, p_platform text, p_app_version text) returns text
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  h json := nullif(current_setting('request.headers', true), '')::json;
  -- the relay (relay-worker.js) sends the caller's country; a direct connection has Cloudflare's own header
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

-- Admin: activate or deactivate a user. Deactivating also ends all their sign-ins at once.
create function public.admin_set_status(p_user uuid, p_status text) returns void
language plpgsql security definer set search_path = '' as $$
begin
  if not public.is_admin() then raise exception 'admins only'; end if;
  if p_user = auth.uid() then raise exception 'you can''t change your own account here'; end if;
  if p_status not in ('active', 'disabled') then raise exception 'status must be active or disabled'; end if;
  update public.profiles set status = p_status where id = p_user;
  if p_status = 'disabled' then delete from auth.sessions where user_id = p_user; end if;
  insert into public.admin_log (admin_id, action, user_id)
  values (auth.uid(), case p_status when 'active' then 'activated' else 'deactivated' end, p_user);
end $$;

-- Admin: sign one device out (its sign-in ends; the user can sign in on it again).
create function public.admin_sign_out_device(p_device uuid) returns void
language plpgsql security definer set search_path = '' as $$
declare dev public.devices;
begin
  if not public.is_admin() then raise exception 'admins only'; end if;
  select * into dev from public.devices where id = p_device;
  if not found then raise exception 'no such device'; end if;
  if dev.session_id is not null then delete from auth.sessions where id = dev.session_id; end if;
  update public.devices set signed_out_at = now() where id = p_device;
  insert into public.admin_log (admin_id, action, user_id, device_id) values (auth.uid(), 'signed out device', dev.user_id, p_device);
end $$;

-- The user's own "Delete my account" (FastDL's Options): the Google sign-in record, profile, devices and sign-ins go
-- at once (the tables follow auth.users: on delete cascade). The admin log keeps its lines without the user's ID.
create function public.delete_my_account() returns void
language plpgsql security definer set search_path = '' as $$
declare uid uuid := auth.uid();
begin
  if uid is null then raise exception 'not signed in'; end if;
  update public.admin_log set user_id = null where user_id = uid;
  delete from auth.users where id = uid;
end $$;

-- who may call what: signed-in users only, never anonymous visitors
revoke execute on function public.delete_my_account() from public, anon;
grant execute on function public.delete_my_account() to authenticated;
revoke execute on function public.new_user() from public, anon, authenticated;
revoke execute on function public.is_admin(), public.check_in(text, text, text, text),
  public.admin_set_status(uuid, text), public.admin_sign_out_device(uuid) from public, anon;
grant execute on function public.is_admin(), public.check_in(text, text, text, text),
  public.admin_set_status(uuid, text), public.admin_sign_out_device(uuid) to authenticated;

-- reading: your own profile and devices; admins read everything
-- (new Supabase projects don't grant table access by default; the rules below still decide which rows anyone sees)
grant select on public.profiles, public.devices, public.admins, public.admin_log to authenticated;
alter table public.profiles enable row level security;
alter table public.devices enable row level security;
alter table public.admins enable row level security;
alter table public.admin_log enable row level security;
create policy "own or admin" on public.profiles for select to authenticated using (id = auth.uid() or public.is_admin());
create policy "own or admin" on public.devices for select to authenticated using (user_id = auth.uid() or public.is_admin());
create policy "self or admin" on public.admins for select to authenticated using (user_id = auth.uid() or public.is_admin());
create policy "admins" on public.admin_log for select to authenticated using (public.is_admin());

-- Plans (for a paid plan later; same as plans.sql)
alter table public.profiles
  add column if not exists plan text not null default 'free' check (plan in ('free', 'pro')),
  add column if not exists plan_until timestamptz;

create or replace function public.admin_set_plan(p_user uuid, p_plan text, p_until timestamptz) returns void
language plpgsql security definer set search_path = '' as $$
begin
  if not public.is_admin() then raise exception 'admins only'; end if;
  if p_plan not in ('free', 'pro') then raise exception 'plan must be free or pro'; end if;
  update public.profiles set plan = p_plan, plan_until = case when p_plan = 'free' then null else p_until end where id = p_user;
  if not found then raise exception 'no such user'; end if;
  insert into public.admin_log (admin_id, action, user_id)
  values (auth.uid(), 'plan: ' || p_plan || coalesce(case when p_plan = 'pro' then ' until ' || to_char(p_until, 'YYYY-MM-DD') end, ''), p_user);
end $$;
revoke execute on function public.admin_set_plan(uuid, text, timestamptz) from public, anon;
grant execute on function public.admin_set_plan(uuid, text, timestamptz) to authenticated;

create or replace function public.get_my_plan() returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  v_plan text;
  v_until timestamptz;
begin
  if uid is null then raise exception 'not signed in'; end if;
  select plan, plan_until into v_plan, v_until from public.profiles where id = uid;
  if v_plan = 'pro' and (v_until is null or v_until > now()) then
    return jsonb_build_object('plan', 'pro', 'plan_until', v_until);
  end if;
  return jsonb_build_object('plan', 'free', 'plan_until', null);
end $$;
revoke execute on function public.get_my_plan() from public, anon;
grant execute on function public.get_my_plan() to authenticated;

-- AFTER your first sign-in on the admin page, make yourself the admin (your Google email):
--   insert into public.admins (user_id) select id from auth.users where email = 'you@gmail.com';
-- For optional Cloud Sync (portable settings + download history per account), also run supabase/sync.sql once.
