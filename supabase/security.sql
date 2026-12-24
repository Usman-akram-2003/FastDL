-- FastDL: 2FA and "deactivated" enforced by the server, for every request.
-- Paste the whole file into Supabase → SQL Editor → Run. Safe to run again. Run accounts.sql first.
--
-- Until now only the apps asked for the 2FA code, and only check_in() looked at a deactivated account: someone with a
-- stolen Google session, or a deactivated user with an hour-old token, could call the other functions directly.
-- PostgREST runs this function before every request to the data API (tables and functions), so it is one check for all.
--
-- To undo:  alter role authenticator reset pgrst.db_pre_request;  notify pgrst, 'reload config';

create or replace function public.check_request() returns void
language plpgsql stable security definer set search_path = '' as $$
declare
  uid uuid := auth.uid();
  path text := coalesce(current_setting('request.path', true), '');
  why text;
begin
  if uid is null then return; end if; -- not signed in: the functions and rules refuse that themselves
  if coalesce(auth.jwt() ->> 'aal', 'aal1') <> 'aal2'
     and exists (select 1 from auth.mfa_factors f where f.user_id = uid and f.status = 'verified') then
    why := 'Enter your 2FA code first.';
  elsif path !~ '(^|/)rpc/(check_in|delete_my_account)$' -- check_in tells the app "disabled"; everyone may delete their data
     and exists (select 1 from public.profiles p where p.id = uid and p.status = 'disabled') then
    why := 'This account was deactivated.';
  end if;
  if why is not null then
    raise sqlstate 'PGRST' using
      message = json_build_object('code', 'FDL403', 'message', why)::text,
      detail = json_build_object('status', 403, 'headers', json_build_object())::text;
  end if;
end $$;

grant execute on function public.check_request() to anon, authenticated, service_role;
alter role authenticator set pgrst.db_pre_request = 'public.check_request';
notify pgrst, 'reload config';
