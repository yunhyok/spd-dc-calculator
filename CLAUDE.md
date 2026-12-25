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

## 설치본 빌드

- 빌드 환경은 `pip install -e ".[dev,bundle]"`로 만든다. `bundle`은 설치본에 넣는 GPU 호출용 Python 패키지(nvmath-python, CUDA Python)다. NVIDIA의 DLL(cuDSS, cuBLAS, NVRTC)은 설치본에 넣지 않으며, `packaging/build.ps1`이 섞여 들어갔는지 검사한다.
- `packaging/build.ps1`은 패키징된 실행 파일로 `--self-test`와 `--self-test-gpu`를 실행한다. 뒤의 것은 PyPI에서 NVIDIA 휠 세 개(848 MB)를 내려받으므로 인터넷이 필요하다. 건너뛰려면 `-SkipGpuTest`. 실패하면 종료 코드가 단계를 가리킨다(`--self-test` 1–6, `--self-test-gpu` 11–17, 예외는 99). 뜻은 `packaging/launcher.py`의 `smoke_test`와 `gpu_test`에 있고, 점검이 남긴 줄은 워크플로 로그에 찍힌다.
- 워크플로의 `Install, run and uninstall` 단계(`packaging/verify-install.ps1`)는 만든 설치 파일을 설치하고, 설치된 프로그램의 `--self-test`를 실행한 뒤 제거해서 프로그램 폴더와 GPU 구성 요소 폴더가 지워지고 설정 파일이 남는지 본다. 프로그램을 실제로 설치했다가 지우므로 빌드 장비에서만 실행한다(프로그램이나 그 설정 폴더가 있으면 스크립트가 멈춘다).
- `packaging/launcher.py`의 `streams()`는 빼지 않는다. 창 없는 프로그램(`--windowed`)의 프로세스에는 표준 출력이 없어서, 없으면 예외로 끝나는 작업 프로세스가 종료되지 않고 남는다(Windows 빌드에서 확인).
- `spd_dc/runtime.py`의 휠 목록(이름, 주소, SHA-256, 크기)을 바꾸면 `SET` 이름도 바꾼다. `tests/test_runtime.py`가 합계 크기와 주소 형식을 고정하고 있다.
- cuda-core의 휠은 `cuda/core/cu12` 같은 CUDA 버전별 폴더를 가져오기 시점에 자기 경로로 바꾼다. PyInstaller가 이 모듈을 찾도록 `packaging/hooks/hook-nvmath.py`가 파일 위치로 모듈을 수집한다. 같은 훅이 cuda-bindings와 cuda-core 휠이 각자 가져오는 C++ 런타임(`cuda_bindings.libs`, `cuda_core.libs`)도 수집한다. 빠지면 설치본에서만 GPU 패키지를 불러오지 못한다.

## 클라우드 세션의 GitHub 사용

- GraphQL이 막혀 있어 `gh auth status`, `gh pr list`, `gh pr create`, `gh release list`는 403으로 실패한다. `gh auth status`의 "token is invalid"는 이 때문에 나오는 오탐이다. `gh api repos/yunhyok/spd-dc-calculator/...` 형태의 REST 호출을 쓴다.
- 세션에 연결된 저장소만 API로 접근할 수 있다.
- 실행 중인 워크플로의 작업 목록(`actions/runs/<id>/jobs`)이 404를 낼 때가 있었다. 그때도 `actions/runs/<id>/attempts/1/jobs`는 동작했다. 작업 로그(`actions/jobs/<id>/logs`)는 작업이 끝난 뒤에 받아진다.
