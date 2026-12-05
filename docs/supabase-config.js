/**
 * Supabase 클라이언트 공개 연결 설정.
 *
 * 참고:
 * - anonKey는 브라우저 클라이언트 전용 공개 키이며, 모든 데이터 보호는
 *   supabase_schema.sql의 RLS(Row Level Security) 정책으로 강제됩니다.
 * - service_role 키는 절대 이 파일에 넣지 마세요.
 * - 아래 두 값을 본인 Supabase 프로젝트의 Project URL / anon public key로 채우면
 *   회원가입·로그인·접속이력·회원관리·요청사항 접수가 즉시 실가동됩니다.
 */
window.__SUPABASE_CONFIG__ = {
  url: '',
  anonKey: '',
  // true로 두면 로그인하지 않은 사용자를 자동으로 로그인 페이지(auth.html)로 이동시킵니다.
  requireAuth: true,
};
