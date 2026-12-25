# SPD DC Calculator 작업 안내

## 릴리즈

태그와 GitHub Release는 `.github/workflows/release.yml`이 만든다. 세션에서 직접 만들지 않는다.

Claude Code 클라우드 세션에서는 릴리즈 생성·수정·삭제 API와 태그 푸시가 세션의 GitHub 프록시에서 403으로 거부된다. 계정 연결 문제가 아니고 GitHub 연결 설정을 바꿔도 풀리지 않으므로, 사용자에게 재연결을 안내하지 말고 아래 절차를 쓴다.

1. `spd_dc/__init__.py`의 `__version__`을 올린다. README의 설치 파일 이름도 같은 버전으로 맞춘다.
2. 필요하면 `CHANGELOG.md`에 `## [버전]` 절을 쓴다. 이 절이 릴리즈 노트가 된다. 없으면 GitHub 자동 생성 노트가 들어간다.
3. PR을 `main`에 병합한다. PR 단계에서 같은 워크플로가 테스트와 설치 파일 빌드를 검증한다.
4. `main`에서 워크플로를 실행한다.

   ```bash
   gh api -X POST repos/yunhyok/spd-dc-calculator/actions/workflows/release.yml/dispatches -f ref=main -f "inputs[publish_release]=true"
   ```

5. 실행 결과와 릴리즈를 확인한다.

   ```bash
   gh api "repos/yunhyok/spd-dc-calculator/actions/workflows/release.yml/runs?per_page=1" --jq '.workflow_runs[0] | {status, conclusion, html_url}'
   ```

   ```bash
   gh api repos/yunhyok/spd-dc-calculator/releases/latest --jq '{tag_name, html_url, assets: [.assets[].name]}'
   ```

이미 게시된 버전으로 실행하면 워크플로가 덮어쓰지 않고 실패한다.

## 클라우드 세션의 GitHub 사용

- GraphQL이 막혀 있어 `gh auth status`, `gh pr list`, `gh pr create`, `gh release list`는 403으로 실패한다. `gh auth status`의 "token is invalid"는 이 때문에 나오는 오탐이다. `gh api repos/yunhyok/spd-dc-calculator/...` 형태의 REST 호출을 쓴다.
- 세션에 연결된 저장소만 API로 접근할 수 있다.
