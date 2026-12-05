-- For a project that already ran accounts.sql before "Delete my account" existed: paste into SQL Editor → Run (once).
-- (A new project gets this from accounts.sql itself.)
create function public.delete_my_account() returns void
language plpgsql security definer set search_path = '' as $$
declare uid uuid := auth.uid();
begin
  if uid is null then raise exception 'not signed in'; end if;
  update public.admin_log set user_id = null where user_id = uid;
  delete from auth.users where id = uid;
end $$;

revoke execute on function public.delete_my_account() from public, anon;
grant execute on function public.delete_my_account() to authenticated;
