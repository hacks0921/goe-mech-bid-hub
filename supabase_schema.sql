-- ============================================================================
-- 경기도교육청 기계설비 입찰 비서 — Supabase 회원 · 접속이력 · 요청/개선 DB 스키마
-- 기존 프로젝트(Project_Blog)와 충돌을 방지하기 위해 모든 테이블·함수에 goe_ 접두어 적용
-- ============================================================================

-- 1) 회원 프로필 테이블 (auth.users와 1:1 연동)
create table if not exists public.goe_profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  email text not null,
  full_name text not null default '',
  company text not null default '',
  phone text not null default '',
  my_city text not null default '',
  privacy_agreed_at timestamptz,
  user_sync jsonb not null default '{}'::jsonb,
  role text not null default 'member' check (role in ('member', 'admin')),
  plan text not null default 'free' check (plan in ('free', 'vip')),
  status text not null default 'active' check (status in ('active', 'suspended')),
  created_at timestamptz not null default now(),
  last_login_at timestamptz
);

-- 2) 회원 접속 이력 테이블
create table if not exists public.goe_access_logs (
  id bigserial primary key,
  user_id uuid not null references public.goe_profiles(id) on delete cascade,
  email text not null,
  full_name text not null default '',
  company text not null default '',
  page_path text not null,
  page_title text not null default '',
  user_agent text not null default '',
  created_at timestamptz not null default now()
);

create index if not exists idx_goe_access_logs_created_at on public.goe_access_logs (created_at desc);
create index if not exists idx_goe_access_logs_user_id on public.goe_access_logs (user_id);

-- 3) 요청사항 · 개선사항 접수 테이블
create table if not exists public.goe_feedback_requests (
  id bigserial primary key,
  user_id uuid not null references public.goe_profiles(id) on delete cascade,
  author_name text not null default '',
  author_company text not null default '',
  category text not null default '기능 요청' check (category in ('기능 요청', '버그 제보', 'UI/UX 개선', '데이터 문의', '기타')),
  title text not null,
  content text not null,
  status text not null default 'OPEN' check (status in ('OPEN', 'REVIEWING', 'DONE')),
  admin_reply text not null default '',
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);

create index if not exists idx_goe_feedback_created_at on public.goe_feedback_requests (created_at desc);

-- 4) 관리자 판별 헬퍼 (RLS 무한 재귀 방지를 위한 SECURITY DEFINER 함수, authenticated 전용 실행 제한)
create or replace function public.goe_is_admin()
returns boolean
language sql
security definer
set search_path = public
stable
as $$
  select exists (
    select 1 from public.goe_profiles
    where id = (select auth.uid()) and role = 'admin' and status = 'active'
  );
$$;

revoke all on function public.goe_is_admin() from public, anon;
grant execute on function public.goe_is_admin() to authenticated;

-- 5) 신규 가입 시 goe_profiles 자동 생성 트리거 (최초 가입자 1명은 자동으로 admin 권한 부여)
create or replace function public.goe_handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
declare
  v_existing_count integer;
  v_role text;
begin
  select count(*) into v_existing_count from public.goe_profiles;
  v_role := case when v_existing_count = 0 then 'admin' else 'member' end;

  insert into public.goe_profiles (id, email, full_name, company, phone, my_city, privacy_agreed_at, role, status, last_login_at)
  values (
    new.id,
    coalesce(new.email, ''),
    coalesce(new.raw_user_meta_data ->> 'full_name', ''),
    coalesce(new.raw_user_meta_data ->> 'company', ''),
    coalesce(new.raw_user_meta_data ->> 'phone', ''),
    coalesce(new.raw_user_meta_data ->> 'my_city', ''),
    now(),
    v_role,
    'active',
    now()
  )
  on conflict (id) do nothing;
  return new;
end;
$$;

revoke all on function public.goe_handle_new_user() from public, anon, authenticated;

drop trigger if exists on_auth_user_created_goe on auth.users;
create trigger on_auth_user_created_goe
  after insert on auth.users
  for each row execute procedure public.goe_handle_new_user();

-- 6) Data API 접근 권한 명시 및 RLS(Row Level Security) 보안 정책
grant select, insert, update on public.goe_profiles to authenticated;
grant select, insert on public.goe_access_logs to authenticated;
grant usage, select on sequence public.goe_access_logs_id_seq to authenticated;
grant select, insert, update, delete on public.goe_feedback_requests to authenticated;
grant usage, select on sequence public.goe_feedback_requests_id_seq to authenticated;

alter table public.goe_profiles enable row level security;
alter table public.goe_access_logs enable row level security;
alter table public.goe_feedback_requests enable row level security;

-- goe_profiles 정책: 본인 조회·수정(권한/상태 제외), 관리자는 전체 조회·수정
drop policy if exists "goe_profiles_select_own_or_admin" on public.goe_profiles;
create policy "goe_profiles_select_own_or_admin" on public.goe_profiles
  for select to authenticated
  using ((select auth.uid()) = id or public.goe_is_admin());

drop policy if exists "goe_profiles_insert_own" on public.goe_profiles;
create policy "goe_profiles_insert_own" on public.goe_profiles
  for insert to authenticated
  with check ((select auth.uid()) = id and role = 'member' and plan = 'free' and status = 'active');

create or replace function public.goe_own_privilege_unchanged(
  p_role text,
  p_status text,
  p_plan text
)
returns boolean
language sql
security definer
set search_path = public
stable
as $$
  select exists (
    select 1 from public.goe_profiles
    where id = (select auth.uid())
      and role = p_role
      and status = p_status
      and plan = p_plan
  );
$$;

revoke all on function public.goe_own_privilege_unchanged(text, text, text) from public, anon;
grant execute on function public.goe_own_privilege_unchanged(text, text, text) to authenticated;

drop policy if exists "goe_profiles_update_own_last_login" on public.goe_profiles;
drop policy if exists "goe_profiles_update_own" on public.goe_profiles;
create policy "goe_profiles_update_own" on public.goe_profiles
  for update to authenticated
  using ((select auth.uid()) = id)
  with check (
    (select auth.uid()) = id
    and public.goe_own_privilege_unchanged(role, status, plan)
  );

drop policy if exists "goe_profiles_admin_update_all" on public.goe_profiles;
create policy "goe_profiles_admin_update_all" on public.goe_profiles
  for update to authenticated
  using (public.goe_is_admin())
  with check (public.goe_is_admin());

-- goe_access_logs 정책: 본인이 접속 이력 기록, 본인 또는 관리자만 조회
drop policy if exists "goe_access_logs_insert_own" on public.goe_access_logs;
create policy "goe_access_logs_insert_own" on public.goe_access_logs
  for insert to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "goe_access_logs_select_own_or_admin" on public.goe_access_logs;
create policy "goe_access_logs_select_own_or_admin" on public.goe_access_logs
  for select to authenticated
  using ((select auth.uid()) = user_id or public.goe_is_admin());

-- goe_feedback_requests 정책: 로그인 회원은 전체 목록 조회 및 본인 글 등록·삭제, 관리자는 상태·답변 수정
drop policy if exists "goe_feedback_select_authenticated" on public.goe_feedback_requests;
create policy "goe_feedback_select_authenticated" on public.goe_feedback_requests
  for select to authenticated
  using ((select auth.uid()) is not null);

drop policy if exists "goe_feedback_insert_own" on public.goe_feedback_requests;
create policy "goe_feedback_insert_own" on public.goe_feedback_requests
  for insert to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "goe_feedback_delete_own_or_admin" on public.goe_feedback_requests;
create policy "goe_feedback_delete_own_or_admin" on public.goe_feedback_requests
  for delete to authenticated
  using ((select auth.uid()) = user_id or public.goe_is_admin());

drop policy if exists "goe_feedback_admin_update" on public.goe_feedback_requests;
create policy "goe_feedback_admin_update" on public.goe_feedback_requests
  for update to authenticated
  using (public.goe_is_admin())
  with check (public.goe_is_admin());

-- 7) 관리자 전용 즉시 비밀번호 재설정 및 회원 완전 삭제 RPC (재가입 허용)
create or replace function public.goe_admin_reset_password(
  target_user_id uuid,
  new_password text
)
returns void
language plpgsql
security definer
set search_path = public, extensions
as $$
begin
  if not public.goe_is_admin() then
    raise exception '관리자 권한이 필요합니다.';
  end if;
  if length(coalesce(new_password, '')) < 6 then
    raise exception '새 비밀번호는 6자 이상이어야 합니다.';
  end if;

  update auth.users
  set encrypted_password = extensions.crypt(new_password, extensions.gen_salt('bf')),
      email_confirmed_at = coalesce(email_confirmed_at, now()),
      updated_at = now()
  where id = target_user_id;

  if not found then
    raise exception '대상 회원을 찾을 수 없습니다.';
  end if;
end;
$$;

revoke all on function public.goe_admin_reset_password(uuid, text) from public, anon;
grant execute on function public.goe_admin_reset_password(uuid, text) to authenticated;

create or replace function public.goe_admin_delete_user(
  target_user_id uuid
)
returns void
language plpgsql
security definer
set search_path = public
as $$
begin
  if not public.goe_is_admin() then
    raise exception '관리자 권한이 필요합니다.';
  end if;
  if target_user_id = (select auth.uid()) then
    raise exception '관리자 본인 계정은 삭제할 수 없습니다.';
  end if;

  delete from auth.users where id = target_user_id;

  if not found then
    raise exception '대상 회원을 찾을 수 없습니다.';
  end if;
end;
$$;

revoke all on function public.goe_admin_delete_user(uuid) from public, anon;
grant execute on function public.goe_admin_delete_user(uuid) to authenticated;

-- 8) 회원 본인 즉시 탈퇴 RPC (Google Play 계정 삭제 정책 대응)
create or replace function public.goe_delete_my_account()
returns void
language plpgsql
security definer
set search_path = public
as $$
declare
  v_uid uuid;
  v_role text;
  v_other_admins integer;
begin
  v_uid := (select auth.uid());
  if v_uid is null then
    raise exception '로그인이 필요합니다.';
  end if;

  select role into v_role from public.goe_profiles where id = v_uid;
  if v_role = 'admin' then
    select count(*) into v_other_admins
    from public.goe_profiles
    where role = 'admin' and status = 'active' and id <> v_uid;
    if v_other_admins = 0 then
      raise exception '다른 관리자를 지정한 뒤 탈퇴해 주세요.';
    end if;
  end if;

  delete from auth.users where id = v_uid;
end;
$$;

revoke all on function public.goe_delete_my_account() from public, anon;
grant execute on function public.goe_delete_my_account() to authenticated;

-- 9) Pro(VIP)·관리자 전용 개찰 인텔리전스 테이블 및 RLS (비로그인·Free 회원 원천 차단)
create or replace function public.goe_is_vip_or_admin()
returns boolean
language sql
security definer
set search_path = public
stable
as $$
  select exists (
    select 1 from public.goe_profiles
    where id = (select auth.uid())
      and status = 'active'
      and (role = 'admin' or plan = 'vip')
  );
$$;

revoke all on function public.goe_is_vip_or_admin() from public, anon;
grant execute on function public.goe_is_vip_or_admin() to authenticated;

create table if not exists public.goe_awards (
  bid_no text primary key,
  open_date date not null,
  open_time text not null default '',
  bid_type text not null default '',
  org text not null default '',
  sector text not null default '',
  region text not null default '',
  bssamt bigint not null default 0,
  est_price bigint not null default 0,
  first_price bigint not null default 0,
  winner text not null default '',
  winner_bizno text not null default '',
  rate numeric(8,4),
  first_rate numeric(8,4),
  lwlt_rate numeric(8,4),
  floor_price bigint,
  margin_pct numeric(8,4),
  bidders integer not null default 0,
  title text not null default '',
  source text not null default 'g2b',
  updated_at timestamptz not null default now()
);

create index if not exists idx_goe_awards_open_date on public.goe_awards (open_date desc);
create index if not exists idx_goe_awards_winner on public.goe_awards (winner);
create index if not exists idx_goe_awards_sector_date on public.goe_awards (sector, open_date desc);

revoke all on public.goe_awards from public, anon;
grant select, insert, update, delete on public.goe_awards to authenticated;

alter table public.goe_awards enable row level security;

drop policy if exists "goe_awards_select_vip_or_admin" on public.goe_awards;
create policy "goe_awards_select_vip_or_admin" on public.goe_awards
  for select to authenticated
  using (public.goe_is_vip_or_admin());

drop policy if exists "goe_awards_admin_insert" on public.goe_awards;
create policy "goe_awards_admin_insert" on public.goe_awards
  for insert to authenticated
  with check (public.goe_is_admin());

drop policy if exists "goe_awards_admin_update" on public.goe_awards;
create policy "goe_awards_admin_update" on public.goe_awards
  for update to authenticated
  using (public.goe_is_admin())
  with check (public.goe_is_admin());

drop policy if exists "goe_awards_admin_delete" on public.goe_awards;
create policy "goe_awards_admin_delete" on public.goe_awards
  for delete to authenticated
  using (public.goe_is_admin());
