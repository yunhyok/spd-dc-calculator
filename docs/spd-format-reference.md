# SPD 형식 참고 문서

도면 판독 규칙의 근거로 삼는 문서와, 그 문서에서 확인한 것·확인하지 못한 것을 적습니다. 판독 규칙을 고칠 때 먼저 볼 것.

## SPD File Format Reference Guide (Cadence)

| 항목 | 내용 |
| --- | --- |
| 문서 | *SPD File Format Reference Guide*, Cadence Design Systems |
| 공개 검색으로 찾은 판 | Product Version 16.6, January 2014 |
| 사본 위치 | <https://file-host.wiki-power.com/circuit-design/Cadence%E4%BB%BF%E7%9C%9F%E7%9B%B8%E5%85%B3%E6%8C%87%E5%8D%97/SPD_File_Format_RG.pdf> (Cadence가 아닌 제3자 사이트. 2026-12-28 검색) |
| 최신판 | Sigrity와 함께 제공되는 문서, Cadence 지원 사이트. README 03의 단위·형상 해석은 Sigrity 2025.1 판 기준 |

원문 PDF는 Cadence의 저작물이므로 이 저장소(공개)에 넣지 않고 출처만 적습니다. 위 사본이 없어지면 설치된 Sigrity의 문서에서 같은 이름의 가이드를 찾을 것.

### 확인한 것 (2026-12-28)

검색 결과의 발췌로 확인한 내용이며 문서 전체를 읽은 것은 아닙니다. 작업 환경의 네트워크 설정에서 위 사이트가 열리지 않았습니다.

- Shape는 **Package Shape Description Lines** 절에 있습니다. 구간은 `.Shape`로 시작해 `.EndShape`로 끝나고, 도형은 Box, Circle, Polygon입니다.
- 문법 줄(발췌): `Box[Affix]xxx[::NetName]{+|-} [Special void type] [PadShape][Sub-element] Color = s1`, `Circle[Affix]xxx[::NetName] [{+|-}] [Special void type] [PadShape] [Sub-element] Color = …`
- `::NetName`은 대괄호 안의 선택 항목이고, 표에는 도형에 붙는 NET 이름(선택)으로 설명되어 있습니다. NET 이름 없는 Shape 행은 문법에 맞는 행입니다.
- **Package Layout Description Lines**에서 층은 `Shape = 이름`으로 Shape 구간을 가리킵니다.

### 확인하지 못한 것

- `::NetName`을 생략한 행이 어느 NET에 속하는지.
- 제거 행(`-`)이 자르는 범위(같은 NET의 도형만인지, 그 앞에 적힌 모든 도형인지)와 행 순서의 뜻.
- Special void type, PadShape, Sub-element의 뜻. Polygon 행의 문법 줄.

## 프로그램의 판독 규칙과의 관계

- NET 이름 없는 Shape 행을 읽는 규칙과 그 근거(실제 도면 한 건의 구조)는 README 03의 **NET 이름 없는 Shape 행**에 있습니다. 위의 확인하지 못한 항목 때문에 이 규칙은 문서로 뒷받침된 것이 아닙니다.
- 구현은 `spd_dc/spd.py`의 `scan`(행의 색인), `spd_dc/sheet.py`의 `copper`, `_survey`, `_pierce`(구리 윤곽), 시험은 `tests/test_shapes.py`입니다.
