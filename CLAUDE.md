# SPD DC Calculator 작업 안내

## 릴리즈

태그와 GitHub Release는 `.github/workflows/release.yml`이 만든다. 세션에서 직접 만들지 않는다.

Claude Code 클라우드 세션에서는 릴리즈 생성·수정·삭제 API와 태그 푸시가 세션의 GitHub 프록시에서 403으로 거부된다. 계정 연결 문제가 아니고 GitHub 연결 설정을 바꿔도 풀리지 않으므로, 사용자에게 재연결을 안내하지 말고 아래 절차를 쓴다.

1. `spd_dc/__init__.py`의 `__version__`을 올린다. README의 설치 파일 이름도 같은 버전으로 맞춘다.
2. 필요하면 `CHANGELOG.md`에 `## [버전]` 절을 쓴다. 이 절이 릴리즈 노트가 된다. 없으면 GitHub 자동 생성 노트가 들어간다. 릴리즈 없이 병합한 변경은 `## [Unreleased]` 절에 있다. 릴리즈할 때 그 절의 제목을 `## [버전] - 날짜`로 바꾼다. 제목에 `[버전]`이 없으면 그 내용은 릴리즈 노트에 들어가지 않는다.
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

- 설치본은 인터넷이 없는 컴퓨터에 그것만으로 설치되어야 한다. 프로그램이 실행 중에 내려받아야 하는 것을 만들지 않는다.
- 빌드 환경은 `pip install -e ".[dev,bundle]"`로 만든다. `bundle`은 설치본에 넣는 GPU 호출용 Python 패키지(nvmath-python, CUDA Python)다. NVIDIA의 DLL(cuDSS, cuBLAS, NVRTC)은 pip로 설치하지 않는다. `packaging/build.ps1`이 PyInstaller 뒤에 `packaging/stage.py`를 불러, `spd_dc/runtime.py`에 적힌 휠 세 개(848 MB)를 PyPI에서 받아(또는 `-Wheels <폴더>`에서) 해시를 확인하고 `dist\SPD DC Calculator\_internal\gpu\cu12-1`에 푼다. 프로그램은 그 폴더에 온전한 세트가 있으면 그것을 쓰고(`runtime.bundled()`) 내려받기를 권하지 않는다. `build.ps1`은 NVIDIA DLL이 그 폴더 밖에 섞여 들어갔는지도 검사한다. `-SkipGpuBundle`은 라이브러리 없는 설치본을 만든다.
- cuDSS의 스레딩 계층이 쓰는 `vcomp140.dll`은 빌드 장비의 `System32`에서 가져와 `_internal`에 넣는다(`--add-binary`). 빌드 장비에 Visual C++ 재배포 가능 패키지가 없으면 `build.ps1`이 멈춘다.
- `packaging/build.ps1`은 패키징된 실행 파일로 `--self-test`와 `--self-test-gpu`를 실행한다. 라이브러리를 넣은 빌드에서는 둘 다 없는 프록시를 지정한 채 실행하므로 내려받기를 시도하면 실패한다. `-SkipGpuTest`로 뒤의 것을 건너뛴다. 실패하면 종료 코드가 단계를 가리킨다(`--self-test` 1–10 및 22–23, 25–30, `--self-test-gpu` 11–21 및 24, 예외는 99). 8–10은 해석 모드, 적응형 메시, 4단자 접속부 점검이다. 22는 계산 중 로그 기록, 23은 CPU 대형 도체 풀이, 24는 실제 GPU가 있을 때 다중격자 풀이, 25는 사다리꼴 배선 단면적, 26은 복수 Component의 단자 통합, 27은 입력·출력 핀이 하나씩인 NET의 길이(SPD에서 PowerNets로 분류된 NET의 길이 포함), 28은 공통 음각·미지정 구리 처리와 분할 구리면 저항 검산, 29는 `FullPath.spd`의 릴레이 접점·저항·비아를 포함한 전체 경로, 30은 라이브러리 불러오기와 스위치 상태별 DCR·Excel 검산 실패다. 18–20은 라이브러리를 넣은 프로그램의 것이다(18 세트가 온전하지 않거나 프로그램 폴더 밖, 19 사용자 폴더에 내려받은 것이 생김, 20 작업 프로세스의 `vcomp140.dll`이 프로그램 폴더의 것이 아님). 21은 작업 프로세스의 `msvcp140.dll`이 하나가 아니거나 프로그램에 든 것보다 오래되었다는 뜻이다. 자체 점검은 받은 프록시를 `proxy of this process` 줄로 남기고, `build.ps1`과 `verify-install.ps1`은 없는 프록시를 지정한 실행의 기록에 그 줄이 없으면 멈춘다. 뜻은 `packaging/launcher.py`의 `smoke_test`, `gpu_test`, `_carried`에 있고, 점검이 남긴 줄은 워크플로 로그에 찍힌다.
- 워크플로의 `Install, run and uninstall` 단계(`packaging/verify-install.ps1`)는 가장 최근 릴리즈의 설치 파일을 먼저 설치하고 그 위에 새 설치 파일을 설치한 다음, 설치된 프로그램의 `--self-test`와 `--self-test-gpu`를 없는 프록시를 지정한 채 실행하고 제거해서, 프로그램 폴더와 이전 버전이 내려받은 GPU 구성 요소 폴더가 지워지고 설정 파일이 남는지 본다. 프로그램을 실제로 설치했다가 지우므로 빌드 장비에서만 실행한다(프로그램이나 그 설정 폴더가 있으면 스크립트가 멈춘다). 이 스크립트에는 세트 이름 `cu12-1`과 설치본의 AppId가 적혀 있다.
- nvmath-python과 cuDSS가 이름으로 가져다 쓰는 `msvcp140.dll`은 설치본의 `_internal` 최상위에 없고 `PySide6`, `shiboken6` 폴더에만 있다(Qt가 가져온 14.44). 설치본에서는 PyInstaller의 PySide6 실행 시 훅(`_pyi_rth_utils/qt.py`의 `create_embedded_qt_conf`)이 작업 프로세스를 포함한 모든 프로세스에서 `PySide6.QtCore`를 먼저 가져오므로, 그때 `shiboken6` 폴더의 사본이 불러와지고 뒤에 오는 것은 모두 그것을 받는다. Windows 빌드 로그의 `C++ runtime of the worker process` 줄로 확인한다(빌드 장비의 `System32`에는 더 새 14.52가 있었고 작업 프로세스는 설치본의 14.44를 불러왔다). 이것이 깨지면 `--self-test-gpu`가 21로 끝난다. cuDSS(컴파일러 14.43)와 nvmath-python(14.44)이 14.40 이전 런타임을 받으면 뮤텍스가 널 포인터를 읽을 수 있으므로(Microsoft STL 변경 기록, VS 2022 17.10), PyInstaller나 PySide6를 올린 뒤에는 이 줄을 본다. 소스에서 실행하면 작업 프로세스에 Qt가 없으므로 `spd_dc/runtime.py`의 `_spare`가 Qt 옆의 사본과 `System32`의 것 가운데 버전이 높은 것을 경로로 불러온다(Windows에서만 도는 테스트가 실제 로더로 확인).
- 설치본의 프로세스가 쓰는 C 런타임(`vcruntime140.dll`, `vcruntime140_1.dll`)은 `_internal` 최상위의 것, 곧 PyInstaller가 Python 배포판에서 가져온 것이다(v0.4.0 빌드에서 14.42). Qt와 nvmath-python(14.44), cuDSS(14.43)의 컴파일러보다 조금 오래되어 Microsoft의 규칙(런타임이 구성 요소의 컴파일러 이상)에 엄밀히는 맞지 않는다. 컴퓨터마다 달라지지 않는 구성이고 빌드의 자체 점검은 이 조합으로 통과한다. 문제를 본 적은 없어 바꾸지 않았다. 로그의 `C runtime of this process`와 버전 줄에서 확인한다.
- `packaging/launcher.py`의 `streams()`는 빼지 않는다. 창 없는 프로그램(`--windowed`)의 프로세스에는 표준 출력이 없어서, 없으면 예외로 끝나는 작업 프로세스가 종료되지 않고 남는다(Windows 빌드에서 확인).
- `spd_dc/runtime.py`의 휠 목록(이름, 주소, SHA-256, 크기)을 바꾸면 `SET` 이름도 바꾼다(`packaging/verify-install.ps1`에도 적혀 있다). `tests/test_runtime.py`가 합계 크기와 주소 형식을 고정하고 있다. NVIDIA 파일을 더하거나 빼면 설치본의 고지문(`packaging/prepare.py`)이 그 목록에서 만들어지는지 확인한다.
- cuda-core의 휠은 `cuda/core/cu12` 같은 CUDA 버전별 폴더를 가져오기 시점에 자기 경로로 바꾼다. PyInstaller가 이 모듈을 찾도록 `packaging/hooks/hook-nvmath.py`가 파일 위치로 모듈을 수집한다. 같은 훅이 cuda-bindings와 cuda-core 휠이 각자 가져오는 C++ 런타임(`cuda_bindings.libs`, `cuda_core.libs`)도 수집한다. 빠지면 설치본에서만 GPU 패키지를 불러오지 못한다.

## SPD 형식 참고 문서

- 도면 판독 규칙을 고치기 전에 `docs/spd-format-reference.md`를 본다. Cadence의 *SPD File Format Reference Guide*(16.6판) 출처, 판독에 쓰는 문구와 쪽 번호, 문서에 없어서 프로그램이 정한 부분, 문서의 문구와 다르게 읽는 부분이 적혀 있다. 원문 PDF는 권리 고지가 복제·게시를 금지하므로 저장소에 넣지 않는다.
- 판독 규칙을 바꾸거나 가이드에서 새로 확인한 내용이 있으면 그 파일의 대응 표와 README 03을 함께 고친다.

## 클라우드 세션의 GitHub 사용

- GraphQL이 막혀 있어 `gh auth status`, `gh pr list`, `gh pr create`, `gh release list`는 403으로 실패한다. `gh auth status`의 "token is invalid"는 이 때문에 나오는 오탐이다. `gh api repos/yunhyok/spd-dc-calculator/...` 형태의 REST 호출을 쓴다.
- 세션에 연결된 저장소만 API로 접근할 수 있다.
- 실행 중인 워크플로의 작업 목록(`actions/runs/<id>/jobs`)이 404를 낼 때가 있었다. 그때도 `actions/runs/<id>/attempts/1/jobs`는 동작했다. 작업 로그(`actions/jobs/<id>/logs`)는 작업이 끝난 뒤에 받아진다.
