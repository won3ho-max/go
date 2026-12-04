# 유튜브 검색 도구 (yt_search)

뷰트랩 대체용 키워드·핫 비디오·스테디셀러 검색 도구. 파이썬 기본 기능만 쓴다.

- 서버 주소: https://34-57-78-164.sslip.io (비밀번호 필요)
- 배포: `yt_search/**`를 main에 푸시하면 `.github/workflows/yt_search_deploy.yml`이 미국 서버(news-bot VM)에 올린다
  - 파이썬 서버는 VM 안에서만 127.0.0.1:8765로 열리고, Caddy가 https + 비밀번호로 받아 넘긴다
  - GitHub Secrets: `YOUTUBE_API_KEY`, `YT_PASSWORD` (선택 `YT_USER`, 기본 wonho)
  - 매일 03:00 UTC(한국 12:00) `server.py --track`으로 내 영상 창고 조회수 기록 (systemd timer `yt_search_track`)
- `seed/`: PC에서 쌓은 영상 창고·조회수 기록·채널 기준값. 서버에 없을 때 처음 한 번만 들어간다
- 로그: VM의 `/home/won3ho/yt_search.log`, 조회수 기록 로그 `yt_search/cache/track.log`
- PC에서 그대로 돌릴 때: `api_key.txt`에 키를 넣고 `python server.py`
