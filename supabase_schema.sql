-- ============================================================================
-- 경기도교육청 기계설비 입찰 비서 — Supabase 회원 · 접속이력 · 요청/개선 DB 스키마
-- 사용법: Supabase 대시보드 > SQL Editor > New query 에 전체 붙여넣기 후 Run 실행
-- ============================================================================

-- 1) 회원 프로필 테이블 (auth.users와 1:1 연동)
create table if not exists public.profiles (
  id uuid primary key references auth.users(id) on delete cascade,
  email text not null,
  full_name text not null default '',
  company text not null default '',
  role text not null default 'member' check (role in ('member', 'admin')),
  status text not null default 'active' check (status in ('active', 'suspended')),
  created_at timestamptz not null default now(),
  last_login_at timestamptz
);

-- 2) 회원 접속 이력 테이블
create table if not exists public.access_logs (
  id bigserial primary key,
  user_id uuid not null references public.profiles(id) on delete cascade,
  email text not null,
  full_name text not null default '',
  company text not null default '',
  page_path text not null,
  page_title text not null default '',
  user_agent text not null default '',
  created_at timestamptz not null default now()
);

create index if not exists idx_access_logs_created_at on public.access_logs (created_at desc);
create index if not exists idx_access_logs_user_id on public.access_logs (user_id);

-- 3) 요청사항 · 개선사항 접수 테이블
create table if not exists public.feedback_requests (
  id bigserial primary key,
  user_id uuid not null references public.profiles(id) on delete cascade,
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

create index if not exists idx_feedback_created_at on public.feedback_requests (created_at desc);

-- 4) 관리자 판별 헬퍼 (RLS 무한 재귀 방지를 위한 SECURITY DEFINER 함수, authenticated 전용 실행 제한)
create or replace function public.is_admin()
returns boolean
language sql
security definer
set search_path = public
stable
as $$
  select exists (
    select 1 from public.profiles
    where id = (select auth.uid()) and role = 'admin' and status = 'active'
  );
$$;

revoke execute on function public.is_admin() from public;
grant execute on function public.is_admin() to authenticated;

-- 5) 신규 가입 시 profiles 자동 생성 트리거 (최초 가입자 1명은 자동으로 admin 권한 부여)
create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
declare
  v_existing_count integer;
  v_role text;
begin
  select count(*) into v_existing_count from public.profiles;
  v_role := case when v_existing_count = 0 then 'admin' else 'member' end;

  insert into public.profiles (id, email, full_name, company, role, status, last_login_at)
  values (
    new.id,
    coalesce(new.email, ''),
    coalesce(new.raw_user_meta_data ->> 'full_name', ''),
    coalesce(new.raw_user_meta_data ->> 'company', ''),
    v_role,
    'active',
    now()
  )
  on conflict (id) do nothing;
  return new;
end;
$$;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created
  after insert on auth.users
  for each row execute procedure public.handle_new_user();

-- 6) RLS (Row Level Security) 활성화 및 보안 정책
alter table public.profiles enable row level security;
alter table public.access_logs enable row level security;
alter table public.feedback_requests enable row level security;

-- profiles 정책: 본인 조회·수정(권한/상태 제외), 관리자는 전체 조회·수정
drop policy if exists "profiles_select_own_or_admin" on public.profiles;
create policy "profiles_select_own_or_admin" on public.profiles
  for select to authenticated
  using ((select auth.uid()) = id or public.is_admin());

drop policy if exists "profiles_update_own_last_login" on public.profiles;
create policy "profiles_update_own_last_login" on public.profiles
  for update to authenticated
  using ((select auth.uid()) = id)
  with check (
    (select auth.uid()) = id
    and role = (select role from public.profiles where id = (select auth.uid()))
    and status = (select status from public.profiles where id = (select auth.uid()))
  );

drop policy if exists "profiles_admin_update_all" on public.profiles;
create policy "profiles_admin_update_all" on public.profiles
  for update to authenticated
  using (public.is_admin())
  with check (public.is_admin());

-- access_logs 정책: 본인이 접속 이력 기록, 본인 또는 관리자만 조회
drop policy if exists "access_logs_insert_own" on public.access_logs;
create policy "access_logs_insert_own" on public.access_logs
  for insert to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "access_logs_select_own_or_admin" on public.access_logs;
create policy "access_logs_select_own_or_admin" on public.access_logs
  for select to authenticated
  using ((select auth.uid()) = user_id or public.is_admin());

-- feedback_requests 정책: 로그인 회원은 전체 목록 조회 및 본인 글 등록·삭제, 관리자는 상태·답변 수정
drop policy if exists "feedback_select_authenticated" on public.feedback_requests;
create policy "feedback_select_authenticated" on public.feedback_requests
  for select to authenticated
  using ((select auth.uid()) is not null);

drop policy if exists "feedback_insert_own" on public.feedback_requests;
create policy "feedback_insert_own" on public.feedback_requests
  for insert to authenticated
  with check ((select auth.uid()) = user_id);

drop policy if exists "feedback_delete_own_or_admin" on public.feedback_requests;
create policy "feedback_delete_own_or_admin" on public.feedback_requests
  for delete to authenticated
  using ((select auth.uid()) = user_id or public.is_admin());

drop policy if exists "feedback_admin_update" on public.feedback_requests;
create policy "feedback_admin_update" on public.feedback_requests
  for update to authenticated
  using (public.is_admin())
  with check (public.is_admin());
