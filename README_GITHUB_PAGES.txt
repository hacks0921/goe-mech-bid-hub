[GitHub Actions + GitHub Pages 단독 배포 가이드]

1. 저장소 공개(Public) 전환 (GitHub 무료 계정 필수)
   - 저장소 Settings -> 맨 아래 Danger Zone -> Change repository visibility -> Public
   (API 키는 코드에 없고 Secrets에만 들어가므로 안전합니다.)

2. API 키를 GitHub Secrets에 등록
   - 저장소 Settings -> Secrets and variables -> Actions -> New repository secret
   - Name: DATA_GO_KR_API_KEY
   - Secret: 발급받은 공공데이터포털 일반인증키

3. 파일 업로드
   - fetch_bids.py 와 docs 폴더(index.html, data.json)를 저장소 최상단에 업로드
   - .github/workflows/sync-bids.yml 은 GitHub에서
     [Add file -> Create new file]을 눌러 파일명에
     .github/workflows/sync-bids.yml
     을 입력하고 내용을 붙여넣어 커밋하세요.

4. GitHub Pages 켜기
   - 저장소 Settings -> Pages -> Build and deployment
   - Source: Deploy from a branch
   - Branch: main / Folder: /docs -> Save

5. 첫 수집 실행
   - 저장소 상단 Actions 탭 -> Sync GOE Mechanical Bids -> Run workflow 클릭
   - 1~2분 뒤 https://hacks0921.github.io/goe-mech-bid-hub/ 접속!
