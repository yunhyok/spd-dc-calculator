# SPD DC Calculator

Cadence PowerSI / PowerDC 텍스트 SPD에서 **같은 NET의 두 단자 사이 직류 저항**을 추정하는 Windows 도구. Signal을 PWR로 재지정하거나 원본 도면을 저장할 필요가 없습니다. 비활성 NET도 도체 데이터가 남아 있으면 선택할 수 있습니다.

[Windows x64 설치 프로그램](https://github.com/yunhyok/spd-dc-calculator/releases/latest) · [합성 예제](spd_dc/Demo.spd)

![합성 예제의 핀별 저항 계산 화면](docs/results.png)

## 01 / 설치 및 측정

1. Releases에서 `SPD-DC-Calculator-Setup-0.1.0-x64.exe` 실행. 기본 설치 폴더는 `C:\Program Files\SPD DC Calculator`. 설치 화면에서 드라이브와 폴더 변경 가능.
2. **예제 열기** 또는 **SPD 열기** 선택. 탐색기에서 파일을 창으로 끌어 놓아도 됩니다. 계산과 저장은 로컬에서 진행됩니다.
3. 입력과 출력의 **Component → RefDes → Pins** 지정. 기본값은 DUT와 LGA 계열을 우선 선택합니다.
   - **전체 · RefDes별**은 같은 NET에 연결된 서로 다른 RefDes 쌍마다 계산합니다.
   - **전체 · 하나로 묶기**는 여러 RefDes의 핀을 한 그룹으로 취급합니다. 같은 Component가 양쪽에 중복되는 조합은 제외합니다.
   - 특정 RefDes를 고르면 핀 이름이나 NET으로 검색하고 개별 핀을 선택할 수 있습니다. 핀 선택을 비우면 해당 NET의 전체 연결 핀을 사용합니다.
4. **NET 선택**에서 Signal, PWR 또는 GND 필터와 검색 사용. 여러 행을 선택한 후 Space로 체크 전환. **표시 NET 선택**은 현재 보이는 항목을 기존 선택에 추가합니다. 검색으로 숨긴 체크도 유지됩니다.
5. 모드와 단위를 정하고 **DCR 계산** 실행. 결과 행을 선택해 도면 정보와 경고 확인. **Excel 저장**은 현재 결과 전체를 .xlsx로 내보냅니다. 단위만 바꾸면 재계산 없이 변환됩니다.

| 측정 모드 | 입력 M핀, 출력 N핀 | 결과 수 |
| --- | --- | ---: |
| Lumped to Lumped | 입력 전체 ↔ 출력 전체 | 1 |
| Lumped to Multiple | 입력 전체 ↔ 개별 출력 | N |
| Multiple to Lumped | 개별 입력 ↔ 출력 전체 | M |
| Multiple to Multiple | 개별 입력 ↔ 개별 출력 | M × N |

Lumped 단자의 핀은 등전위로 묶습니다. 개별 핀을 측정할 때는 다른 핀에 외부 전류를 인가하지 않습니다. 도체의 분기와 병렬 경로는 계산에 포함됩니다.

## 02 / 결과와 해석 조건

| 시트 | 내용 |
| --- | --- |
| DCR | NET, 구분, 입출력 RefDes와 핀, 저항 숫자값, 상태 |
| NET | SPD 활성 여부, 도면 객체 수, 기본 폭 적용 수, 평면 요소 수, 물성 경고와 해석 오류 |
| Pins | 각 단자에 포함된 실제 핀 및 SPD Node 목록 |

- **OK**는 모델에서 전류 경로가 확인된 경우입니다. **OPEN**은 두 단자 사이 경로가 없는 경우, **ERROR**는 참조 누락이나 지원 범위 초과 등으로 계산하지 못한 경우입니다. 두 경우 모두 저항 칸은 비워 둡니다. Lumped 그룹의 일부 핀만 연결돼 있어도 그룹 전체에는 저항이 나올 수 있습니다. 개별 접속 확인에는 Multiple 모드를 사용하세요.
- 1 Ohm = 1,000 mOhm. 화면의 표시 자릿수와 계산 정확도는 다릅니다. 설계 판정 전에 같은 단자와 온도에서 기준 해석 또는 실측으로 검증할 것.
- **기본 조건**은 25 °C, 폭 미지정 시 100 µm, 평면 메시 간격 0.35 mm입니다. 측정 설정에서 변경 가능합니다. 메시 간격을 절반으로 줄이고 결과의 변화량을 확인하는 방법을 권장합니다.

## 03 / 계산 모델 및 적용 범위

| 요소 | 계산 방법 |
| --- | --- |
| 배선 | 중심선 길이와 단면으로 R = L / (σwt) 계산. 폭은 Trace → Signal 레이어 → 기본값 순. EndingWidth가 있는 선형 테이퍼는 폭의 역수를 적분 |
| 비아 | 상하 도체층 중심 간 거리, PadStackDef 외반경과 내반경으로 도체 단면 계산. 내반경 생략 시 실체 도체로 가정 |
| 도체 물성 | 명시 전도도 또는 MetalModel의 온도별 전도도 선형 보간. 범위 밖은 가까운 끝값 사용. 별도 정보가 없으면 5.8 × 10⁷ S/m |
| 구리면 | Box, Circle, Polygon의 추가·제거 순서를 적용. 경계를 따르는 삼각형 2D 유한요소로 면 전도도 σt 계산. 면 내부에 겹친 배선 중심선의 중복 계산 방지 |
| 단자·접점 | 원형·사각형 패드에 들어온 같은 층의 접점을 등전위 처리. 면 접촉은 유효 반경을 적용한 전극 근사. 비아와 별도 배선 끝점의 도체 접촉 반영 |
| 저항망 | 연결 성분별 접지 후 희소 행렬 분해. 단위 전류 응답과 상호성을 사용해 핀 조합별 등가 저항 계산 |

**지원 범위**는 단일 .Package의 텍스트 SPD와 .Connect에 매핑된 동일 NET의 Partial 측정입니다. 서로 다른 NET 사이의 귀환 루프, VRM 단락, 부품 내부 저항, 본딩 와이어 및 전기·열 연성 해석은 포함하지 않습니다. Cadence 해석 엔진을 호출하지 않습니다.

일반 배선은 Node 연결과 패드 접촉을 기준으로 해석합니다. 임의의 배선 교차, 외부 물성 파일, 복합 패드, 자동 생성되는 안티패드, 레이어별 특수 도금 및 백드릴 형상은 완전하게 재현하지 않습니다. 누락된 형상은 원본 설계에서 확인할 것. 가느다란 목, 작은 절연 간격, 촘촘한 핀의 전류 집중에는 메시 의존성이 있습니다.

단일 NET의 Node·Trace·Via 합계 80만 개 초과 또는 대형 평면의 메시 한도 초과 시 오류 사유를 기록합니다. 대형 도면은 NET 또는 분석 영역을 분리해 주세요. 한 NET에서 핀 조합이 1천만 건을 넘으면 핀 범위를 줄여 주세요. 엑셀 시트 하나에 들어가지 않는 결과는 같은 통합 문서의 DCR, DCR 2 등으로 자동 분할됩니다.

포트 설정은 [SPD Model Injector v0.15.0](https://github.com/yunhyok/spd-model-injector/commit/7fc6c886960640afe3bd81a3dd4affc639a002fd)의 Component·RefDes별 매칭 방식을 참고했습니다. 네 가지 모드는 [Cadence의 Resistance Measurements 설명](https://community.cadence.com/cadence_blogs_8/b/pcb/posts/sigrity-and-systems-analysis-2024-0-release-now-available)을 참고했습니다. 단위와 형상 해석은 *SPD File Format Reference Guide*, Sigrity 2025.1의 Default Units, Signal Layer, Node, Trace, Via, Padstack 및 Package Shape 항목 기준입니다.

## 04 / 개발 및 검증

Windows x64, Python 3.12, Inno Setup 6 기준. 설치본 실행 시 Python, Cadence 및 Excel은 필요하지 않습니다.

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m spd_dc.app
.\packaging\build.ps1 -Compiler "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
```

합성 예제의 DATA는 길이 10 mm, 폭 0.2 mm, 두께 35 µm, 전도도 5.8 × 10⁷ S/m 조건에서 약 **24.630542 mOhm**입니다. VDD의 2 × 3핀은 네 모드에서 각각 1, 3, 2, 6개 결과를 생성합니다. 설치 파일은 `dist/installer`에 생성됩니다. 설치된 실행 파일에 `--self-test`를 주면 내장 예제의 계산과 임시 통합 문서 저장을 확인합니다. 성공 종료 코드는 0입니다.

공개 예제는 기능 검증용으로 직접 만든 자료입니다. 실제 프로젝트 도면과 측정 결과는 저장소에 포함하지 않습니다. 설치본에 포함한 외부 구성 요소의 고지는 설치 폴더의 `notices`에서 확인할 수 있습니다.
