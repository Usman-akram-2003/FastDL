-- Plans (for a paid plan later): each account is 'free' (the default) or 'pro', optionally until a date. Only an admin
-- changes it (admin page → Change plan), and each change is logged. The apps don't use it yet: FastDL is free for
-- everyone. Paste into SQL Editor → Run, once. (accounts.sql already has this for a new project.)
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
