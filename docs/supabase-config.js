/**
 * Supabase 클라이언트 공개 연결 설정 (Project_Blog / goe_ 전용 테이블 분리).
 *
 * 참고:
 * - publishable key는 브라우저 클라이언트 전용 공개 키이며, 모든 데이터 보호는
 *   supabase_schema.sql의 RLS(Row Level Security) 정책으로 강제됩니다.
 * - service_role 키는 절대 이 파일에 포함하지 않습니다.
 */
window.__SUPABASE_CONFIG__ = {
  url: 'https://aoymvpbghpnhyujjifla.supabase.co',
  anonKey: 'sb_publishable_woN0LLwXoxbN8IyjBl3xrg_LjQqBE8J',
  // true로 설정 시 로그인하지 않은 사용자를 자동으로 로그인 페이지(auth.html)로 이동시킵니다.
  requireAuth: true,
};
