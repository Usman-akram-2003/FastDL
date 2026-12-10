-- FastDL Cloud Sync: portable user settings + download history (latest 500 per account).
-- Paste into Supabase → SQL Editor → Run (once). Safe to re-run.
--
-- Privacy & security:
-- - Locked strictly to user_id = auth.uid() (not even admins can read users' private history or settings).
-- - Passwords, OAuth tokens, cookies, proxy credentials and local disk paths are NEVER stored here.
-- - Deleting an account (delete_my_account) cascades and removes all rows automatically.

create table if not exists public.user_settings (
  user_id uuid primary key references public.profiles(id) on delete cascade,
  shared jsonb not null default '{}'::jsonb,
  windows jsonb not null default '{}'::jsonb,
  android jsonb not null default '{}'::jsonb,
  updated_at timestamptz not null default now()
);

create table if not exists public.download_history (
  user_id uuid not null references public.profiles(id) on delete cascade,
  item_id text not null check (length(item_id) between 1 and 64),
  url text not null default '' check (length(url) <= 2048),
  name text not null default '' check (length(name) <= 260),
  size bigint check (size is null or size >= 0),
  kind text not null default 'download' check (kind in ('download', 'video', 'torrent')),
  category text check (category is null or length(category) <= 60),
  status text not null default 'done' check (status in ('downloading', 'queued', 'paused', 'done', 'error')),
  platform text not null default 'windows' check (platform in ('windows', 'android')),
  device_name text check (device_name is null or length(device_name) <= 80),
  added_at timestamptz not null default now(),
  updated_at timestamptz not null default now(),
  deleted boolean not null default false,
  primary key (user_id, item_id)
);

create index if not exists download_history_user_updated_idx
  on public.download_history (user_id, updated_at desc);

create index if not exists download_history_user_added_idx
  on public.download_history (user_id, added_at desc);

-- Pull settings + download history for the signed-in user.
-- When p_since is null (full pull), deleted tombstones are omitted; incremental pulls include them.
create or replace function public.sync_pull(p_since timestamptz default null) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  s_row public.user_settings;
  hist jsonb;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;

  select * into s_row from public.user_settings where user_id = uid;

  select coalesce(jsonb_agg(to_jsonb(r) order by r.added_at desc), '[]'::jsonb) into hist
  from (
    select item_id, url, name, size, kind, category, status, platform, device_name, added_at, updated_at, deleted
    from public.download_history
    where user_id = uid
      and (
        (p_since is null and not deleted)
        or (p_since is not null and updated_at >= p_since)
      )
    order by added_at desc
    limit 500
  ) r;

  return jsonb_build_object(
    'settings', case when s_row.user_id is null then null else jsonb_build_object(
      'shared', s_row.shared,
      'windows', s_row.windows,
      'android', s_row.android
    ) end,
    'settings_updated_at', s_row.updated_at,
    'history', hist,
    'server_time', now()
  );
end $$;

-- Push portable settings (last-write-wins by timestamp) and upsert up to 200 history rows.
create or replace function public.sync_push(
  p_shared jsonb default null,
  p_platform text default null,
  p_platform_settings jsonb default null,
  p_settings_at timestamptz default null,
  p_history jsonb default null
) returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
  s_at timestamptz := least(coalesce(p_settings_at, now()), now() + interval '5 minutes');
  item jsonb;
  v_id text;
  v_url text;
  v_name text;
  v_size bigint;
  v_kind text;
  v_cat text;
  v_status text;
  v_plat text;
  v_dev text;
  v_added timestamptz;
  v_upd timestamptz;
  v_del boolean;
  n int := 0;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;

  if (p_shared is not null or p_platform_settings is not null)
     and (p_platform is null or p_platform in ('windows', 'android')) then
    insert into public.user_settings as u (user_id, shared, windows, android, updated_at)
    values (
      uid,
      case when jsonb_typeof(p_shared) = 'object' then p_shared else '{}'::jsonb end,
      case when p_platform = 'windows' and jsonb_typeof(p_platform_settings) = 'object' then p_platform_settings else '{}'::jsonb end,
      case when p_platform = 'android' and jsonb_typeof(p_platform_settings) = 'object' then p_platform_settings else '{}'::jsonb end,
      s_at
    )
    on conflict (user_id) do update
      set shared = case when excluded.updated_at >= u.updated_at and jsonb_typeof(p_shared) = 'object'
                        then u.shared || p_shared else u.shared end,
          windows = case when excluded.updated_at >= u.updated_at and p_platform = 'windows' and jsonb_typeof(p_platform_settings) = 'object'
                         then p_platform_settings else u.windows end,
          android = case when excluded.updated_at >= u.updated_at and p_platform = 'android' and jsonb_typeof(p_platform_settings) = 'object'
                         then p_platform_settings else u.android end,
          updated_at = greatest(u.updated_at, excluded.updated_at);
  end if;

  if jsonb_typeof(p_history) = 'array' then
    for item in select * from jsonb_array_elements(p_history) loop
      n := n + 1;
      exit when n > 200;
      if jsonb_typeof(item) <> 'object' then continue; end if;

      v_id := left(trim(coalesce(item ->> 'item_id', '')), 64);
      if v_id = '' then continue; end if;
      v_del := coalesce((item ->> 'deleted')::boolean, false);
      v_url := left(trim(coalesce(item ->> 'url', '')), 2048);
      if not v_del and not (v_url ~* '^(https?://|magnet:)') then continue; end if;
      v_name := left(coalesce(item ->> 'name', ''), 260);
      v_size := case when (item ->> 'size') ~ '^\d+$' then (item ->> 'size')::bigint else null end;
      v_kind := case when (item ->> 'kind') in ('download', 'video', 'torrent') then item ->> 'kind' else 'download' end;
      v_cat := nullif(left(coalesce(item ->> 'category', ''), 60), '');
      v_status := case when (item ->> 'status') in ('downloading', 'queued', 'paused', 'done', 'error') then item ->> 'status' else 'done' end;
      v_plat := case when (item ->> 'platform') in ('windows', 'android') then item ->> 'platform'
                     when p_platform in ('windows', 'android') then p_platform else 'windows' end;
      v_dev := nullif(left(coalesce(item ->> 'device_name', ''), 80), '');
      v_added := coalesce(nullif(item ->> 'added_at', '')::timestamptz, now());
      v_upd := least(coalesce(nullif(item ->> 'updated_at', '')::timestamptz, now()), now() + interval '5 minutes');

      insert into public.download_history as h (
        user_id, item_id, url, name, size, kind, category, status, platform, device_name, added_at, updated_at, deleted
      ) values (
        uid, v_id, case when v_del then '' else v_url end, case when v_del then '' else v_name end,
        case when v_del then null else v_size end, v_kind, v_cat, v_status, v_plat, v_dev, v_added, v_upd, v_del
      )
      on conflict (user_id, item_id) do update
        set url = case when excluded.deleted then '' else excluded.url end,
            name = case when excluded.deleted then '' else excluded.name end,
            size = case when excluded.deleted then null else coalesce(excluded.size, h.size) end,
            kind = excluded.kind,
            category = coalesce(excluded.category, h.category),
            status = excluded.status,
            platform = excluded.platform,
            device_name = coalesce(excluded.device_name, h.device_name),
            updated_at = excluded.updated_at,
            deleted = excluded.deleted
        where excluded.updated_at >= h.updated_at;
    end loop;

    -- Keep at most 500 newest rows per account
    delete from public.download_history
    where user_id = uid
      and item_id in (
        select item_id from public.download_history
        where user_id = uid
        order by added_at desc
        offset 500
      );
  end if;

  return jsonb_build_object('ok', true, 'server_time', now());
end $$;

-- Wipe all cloud download history URLs/names for the signed-in user (leaves tombstones so other devices clear too).
create or replace function public.sync_clear_history() returns jsonb
language plpgsql security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  sid uuid := nullif(auth.jwt() ->> 'session_id', '')::uuid;
begin
  if uid is null then raise exception 'not signed in'; end if;
  if sid is null or not exists (select 1 from auth.sessions s where s.id = sid) then
    return jsonb_build_object('error', 'signed_out');
  end if;

  update public.download_history
  set deleted = true, url = '', name = '', size = null, category = null, updated_at = now()
  where user_id = uid and not deleted;

  return jsonb_build_object('ok', true, 'server_time', now());
end $$;

revoke execute on function public.sync_pull(timestamptz) from public, anon;
grant execute on function public.sync_pull(timestamptz) to authenticated;

revoke execute on function public.sync_push(jsonb, text, jsonb, timestamptz, jsonb) from public, anon;
grant execute on function public.sync_push(jsonb, text, jsonb, timestamptz, jsonb) to authenticated;

revoke execute on function public.sync_clear_history() from public, anon;
grant execute on function public.sync_clear_history() to authenticated;

grant select on public.user_settings, public.download_history to authenticated;
alter table public.user_settings enable row level security;
alter table public.download_history enable row level security;

drop policy if exists "own settings only" on public.user_settings;
create policy "own settings only" on public.user_settings for select to authenticated using (user_id = auth.uid());

drop policy if exists "own history only" on public.download_history;
create policy "own history only" on public.download_history for select to authenticated using (user_id = auth.uid());
