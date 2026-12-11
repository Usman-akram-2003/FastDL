-- FastDL Cross-Device Remote Control & Queue:
--   1. Send links from Phone -> PC or PC -> Phone (queued if offline, auto-starts when online).
--   2. Live transfer snapshots + remote Pause / Resume / Pause All / Cancel across signed-in devices.
-- Paste into Supabase → SQL Editor → Run (once). Safe to re-run.
--
-- Privacy & security:
-- - Locked strictly to user_id = auth.uid() (not even admins can read or control users' transfers).
-- - Local disk paths, browser cookies, passwords and credentials are NEVER stored here.
-- - Deleting an account (delete_my_account) cascades and removes all rows automatically.

create table if not exists public.device_transfers (
  user_id uuid not null references public.profiles(id) on delete cascade,
  device_key text not null check (length(device_key) between 16 and 64),
  transfers jsonb not null default '[]'::jsonb,
  total_speed bigint not null default 0 check (total_speed >= 0),
  active_count int not null default 0 check (active_count >= 0),
  updated_at timestamptz not null default now(),
  primary key (user_id, device_key)
);

create table if not exists public.remote_commands (
  id uuid primary key default gen_random_uuid(),
  user_id uuid not null references public.profiles(id) on delete cascade,
  from_device_key text not null check (length(from_device_key) between 16 and 64),
  from_device_name text check (from_device_name is null or length(from_device_name) <= 80),
  target_device_key text not null check (length(target_device_key) between 16 and 64),
  action text not null check (action in ('add', 'pause', 'resume', 'cancel', 'pause_all')),
  url text check (url is null or length(url) <= 2048),
  download_id text check (download_id is null or length(download_id) <= 64),
  status text not null default 'pending' check (status in ('pending', 'accepted', 'done', 'failed')),
  error text check (error is null or length(error) <= 300),
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists remote_commands_target_pending_idx
  on public.remote_commands (user_id, target_device_key, status, created_at);

create index if not exists remote_commands_user_created_idx
  on public.remote_commands (user_id, created_at desc);

-- Heartbeat from a signed-in device: updates its live transfer snapshot AND atomically claims any
-- pending remote commands addressed to this device (marking them 'accepted' so they never run twice).
create or replace function public.remote_heartbeat(
  p_device_key text,
  p_transfers jsonb default '[]'::jsonb,
  p_total_speed bigint default 0,
  p_active_count int default 0
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  clean jsonb := '[]'::jsonb;
  item jsonb;
  v_id text;
  v_name text;
  v_url text;
  v_size bigint;
  v_done bigint;
  v_speed bigint;
  v_status text;
  v_kind text;
  v_eta int;
  v_conns int;
  n int := 0;
  cmds jsonb;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;
  if p_device_key is null or length(p_device_key) < 16 or length(p_device_key) > 64 then
    raise exception 'invalid device_key';
  end if;

  if jsonb_typeof(p_transfers) = 'array' then
    for item in select * from jsonb_array_elements(p_transfers) loop
      n := n + 1;
      exit when n > 30;
      if jsonb_typeof(item) <> 'object' then continue; end if;

      v_id := left(trim(coalesce(item ->> 'id', '')), 64);
      if v_id = '' then continue; end if;
      v_name := left(coalesce(item ->> 'name', 'Download'), 260);
      v_url := left(trim(coalesce(item ->> 'url', '')), 2048);
      if not (v_url ~* '^(https?://|magnet:)') then v_url := ''; end if;
      v_size := case when (item ->> 'size') ~ '^\d+$' then (item ->> 'size')::bigint else null end;
      v_done := case when (item ->> 'done') ~ '^\d+$' then (item ->> 'done')::bigint else 0 end;
      v_speed := case when (item ->> 'speed') ~ '^\d+$' then (item ->> 'speed')::bigint else 0 end;
      v_status := case when (item ->> 'status') in ('downloading', 'queued', 'paused', 'done', 'error', 'connecting', 'merging')
                       then item ->> 'status' else 'downloading' end;
      v_kind := case when (item ->> 'kind') in ('download', 'video', 'torrent') then item ->> 'kind' else 'download' end;
      v_eta := case when (item ->> 'eta') ~ '^\d+$' then least((item ->> 'eta')::int, 8640000) else null end;
      v_conns := case when (item ->> 'conns') ~ '^\d+$' then least((item ->> 'conns')::int, 128) else 0 end;

      clean := clean || jsonb_build_array(jsonb_build_object(
        'id', v_id,
        'name', v_name,
        'url', v_url,
        'size', v_size,
        'done', v_done,
        'speed', v_speed,
        'status', v_status,
        'kind', v_kind,
        'eta', v_eta,
        'conns', v_conns
      ));
    end loop;
  end if;

  insert into public.device_transfers as dt (user_id, device_key, transfers, total_speed, active_count, updated_at)
  values (uid, p_device_key, clean, greatest(coalesce(p_total_speed, 0), 0), greatest(coalesce(p_active_count, 0), 0), now())
  on conflict (user_id, device_key) do update
    set transfers = excluded.transfers,
        total_speed = excluded.total_speed,
        active_count = excluded.active_count,
        updated_at = now();

  update public.devices set last_seen = now() where user_id = uid and device_key = p_device_key;

  with claimed as (
    update public.remote_commands rc
    set status = 'accepted', updated_at = now()
    where rc.id in (
      select id from public.remote_commands
      where user_id = uid and target_device_key = p_device_key and status = 'pending'
      order by created_at asc
      limit 20
      for update skip locked
    )
    returning rc.id, rc.from_device_key, rc.from_device_name, rc.action, rc.url, rc.download_id, rc.created_at
  )
  select coalesce(jsonb_agg(to_jsonb(claimed) order by claimed.created_at asc), '[]'::jsonb) into cmds from claimed;

  -- Prune commands older than 7 days for this user
  delete from public.remote_commands
  where user_id = uid and created_at < now() - interval '7 days';

  return jsonb_build_object('ok', true, 'commands', cmds, 'server_time', now());
end $$;

-- Read all signed-in devices for the caller joined with their live transfer snapshots & recent sent commands.
create or replace function public.remote_overview(p_device_key text default null) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  devs jsonb;
  cmds jsonb;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;

  select coalesce(jsonb_agg(to_jsonb(r) order by r.online desc, r.last_seen desc), '[]'::jsonb) into devs
  from (
    select
      d.device_key,
      coalesce(nullif(d.name, ''), case when d.platform = 'android' then 'Android phone' else 'Windows PC' end) as name,
      d.platform,
      d.app_version,
      d.country,
      d.last_seen,
      (p_device_key is not null and d.device_key = p_device_key) as is_self,
      (t.updated_at is not null and t.updated_at >= now() - interval '45 seconds') as online,
      t.updated_at as snapshot_at,
      coalesce(t.total_speed, 0) as total_speed,
      coalesce(t.active_count, 0) as active_count,
      coalesce(t.transfers, '[]'::jsonb) as transfers,
      (
        select count(*)::int from public.remote_commands rc
        where rc.user_id = uid and rc.target_device_key = d.device_key and rc.status = 'pending'
      ) as pending_count
    from public.devices d
    left join public.device_transfers t
      on t.user_id = d.user_id and t.device_key = d.device_key
    where d.user_id = uid and d.signed_out_at is null
  ) r;

  select coalesce(jsonb_agg(to_jsonb(c) order by c.created_at desc), '[]'::jsonb) into cmds
  from (
    select
      rc.id,
      rc.from_device_key,
      rc.from_device_name,
      rc.target_device_key,
      coalesce(td.name, 'Device') as target_device_name,
      td.platform as target_platform,
      rc.action,
      rc.url,
      rc.download_id,
      rc.status,
      rc.error,
      rc.created_at,
      rc.updated_at
    from public.remote_commands rc
    left join public.devices td
      on td.user_id = rc.user_id and td.device_key = rc.target_device_key
    where rc.user_id = uid
    order by rc.created_at desc
    limit 20
  ) c;

  return jsonb_build_object(
    'devices', devs,
    'commands', cmds,
    'server_time', now()
  );
end $$;

-- Queue a remote action (add URL, pause, resume, cancel, pause_all) for another device of the same user.
create or replace function public.remote_send_command(
  p_from_device_key text,
  p_target_device_key text,
  p_action text,
  p_url text default null,
  p_download_id text default null
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  v_from_name text;
  v_url text := nullif(left(trim(coalesce(p_url, '')), 2048), '');
  v_dl text := nullif(left(trim(coalesce(p_download_id, '')), 64), '');
  v_pending int;
  v_id uuid;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;
  if p_action not in ('add', 'pause', 'resume', 'cancel', 'pause_all') then
    raise exception 'invalid action';
  end if;
  if not exists (
    select 1 from public.devices
    where user_id = uid and device_key = p_target_device_key and signed_out_at is null
  ) then
    raise exception 'target device not found or signed out';
  end if;
  if p_action = 'add' and (v_url is null or not (v_url ~* '^(https?://|magnet:)')) then
    raise exception 'a valid http(s) or magnet URL is required';
  end if;
  if p_action in ('pause', 'resume', 'cancel') and v_dl is null then
    raise exception 'download_id is required';
  end if;

  select count(*) into v_pending
  from public.remote_commands
  where user_id = uid and status = 'pending';
  if v_pending >= 100 then
    raise exception 'too many queued remote commands (limit 100)';
  end if;

  select name into v_from_name
  from public.devices
  where user_id = uid and device_key = p_from_device_key;

  insert into public.remote_commands (
    user_id, from_device_key, from_device_name, target_device_key, action, url, download_id, status
  ) values (
    uid, p_from_device_key, left(coalesce(v_from_name, 'Device'), 80), p_target_device_key,
    p_action, case when p_action = 'add' then v_url else null end, v_dl, 'pending'
  ) returning id into v_id;

  return jsonb_build_object('ok', true, 'id', v_id, 'status', 'pending', 'server_time', now());
end $$;

-- Mark a claimed command as done or failed after execution on the target device.
create or replace function public.remote_ack_command(
  p_command_id uuid,
  p_status text,
  p_error text default null
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;
  if p_status not in ('done', 'failed') then
    raise exception 'status must be done or failed';
  end if;

  update public.remote_commands
  set status = p_status,
      error = nullif(left(coalesce(p_error, ''), 300), ''),
      updated_at = now()
  where id = p_command_id and user_id = uid;

  return jsonb_build_object('ok', true, 'server_time', now());
end $$;

-- Execute permissions: signed-in users only, never anonymous visitors.
revoke execute on function public.remote_heartbeat(text, jsonb, bigint, int) from public, anon;
grant execute on function public.remote_heartbeat(text, jsonb, bigint, int) to authenticated;

revoke execute on function public.remote_overview(text) from public, anon;
grant execute on function public.remote_overview(text) to authenticated;

revoke execute on function public.remote_send_command(text, text, text, text, text) from public, anon;
grant execute on function public.remote_send_command(text, text, text, text, text) to authenticated;

revoke execute on function public.remote_ack_command(uuid, text, text) from public, anon;
grant execute on function public.remote_ack_command(uuid, text, text) to authenticated;

-- Strict owner-only RLS (not even admins can read or mutate users' private live transfers or commands).
alter table public.device_transfers enable row level security;
alter table public.remote_commands enable row level security;

drop policy if exists "own device transfers" on public.device_transfers;
create policy "own device transfers" on public.device_transfers
  for select to authenticated using (user_id = auth.uid());

drop policy if exists "own remote commands" on public.remote_commands;
create policy "own remote commands" on public.remote_commands
  for select to authenticated using (user_id = auth.uid());
