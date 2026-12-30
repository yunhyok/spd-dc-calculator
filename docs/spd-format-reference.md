# SPD 형식 참고 문서

도면 판독 규칙의 근거로 삼는 문서와, 그 문서에서 확인한 것·문서에 없는 것을 적습니다. 판독 규칙을 고칠 때 먼저 볼 것.

## SPD File Format Reference Guide (Cadence)

| 항목 | 내용 |
| --- | --- |
| 문서 | *SPD File Format Reference Guide*, Cadence Design Systems |
| 읽은 판 | Product Version 16.6, January 2014 (2014-05-07 갱신, 256쪽) |
| 사본 위치 | <https://file-host.wiki-power.com/circuit-design/Cadence%E4%BB%BF%E7%9C%9F%E7%9B%B8%E5%85%B3%E6%8C%87%E5%8D%97/SPD_File_Format_RG.pdf> (공개 검색으로 찾은 제3자 사이트의 사본. 2026-12-28에 받아 읽음. 2,394,171바이트, SHA-256 `328d61396922637e7756edbb9852dfdd96d60beb68021f5d640dc4307e6f5cd1`) |
| 최신판 | Sigrity와 함께 설치되는 문서, Cadence 지원 사이트. README 03의 단위·형상 해석은 Sigrity 2025.1 판 기준 |

원문 PDF는 이 저장소에 넣지 않습니다. 문서의 권리 고지가 Cadence의 서면 허락 없는 복제·게시·배포를 금지하고, 이 저장소는 공개 저장소입니다. 아래에는 쪽 번호와 판독 규칙에 필요한 짧은 인용만 적습니다. 위 사본이 없어지면 설치된 Sigrity의 문서 폴더에서 같은 이름의 가이드를 찾을 것. 16.6판은 2014년 판이므로, 최신판과 다른 부분이 있을 수 있습니다.

### PCB 전체 경로 · 부품 회로 (Sigrity 2025.1판)

설치 문서 `doc/spdformat`의 다음 절과 텍스트 SPD의 실제 기록을 대조했습니다. 이 프로그램의 DC 해석 규칙이며 Cadence 엔진과의 일치 검증은 하지 않았습니다.

| 근거 절 | 판독과 적용 범위 |
| --- | --- |
| Partial Circuit Command, .Connect - Circuit Package Connection Lines | `.PartialCkt`부터 `.EndPartialCkt` 또는 `.EndP`까지 모델 정의. `.Connect RefDes 모델명` 아래 첫 토큰을 회로 핀으로 사용. ExtNode 순번으로 재배열하지 않음 |
| Partial Circuit And Package Connection Description Lines | `패키지.Node:NET`과 `패키지.Node::NET` 모두 판독. NET 표기가 없으면 패키지의 같은 이름 Node에 지정된 고유 NET 사용. 미배선 Node는 제외. 대응 Node가 없으면 경고, 후보 NET이 여러 개면 오류 |
| .Component Description Lines | 실장층은 StartLayer 우선, 없으면 AttachLayer로 표시. 실제 전기적 접속은 Node와 Via 정보 사용 |
| Subcircuit Command, Nested Subcircuit Definition | X 인수와 `.SUBCKT` 외부 노드를 순서대로 대응. 내부 노드는 호출마다 분리. 0은 한 부품 회로 내부에서 공유하되 다른 RefDes의 0이나 보드의 GND와 자동 연결하지 않음 |
| R - Resistor Description Lines, L - Inductor Description Lines, R, L, and C Components | R은 Ω 단위. M 접미사는 밀리, MEG는 메가. L의 DC 저항 R_0 기본값 0.0001 Ω. TYPE=HSPICE의 이상 인덕터를 단락으로 읽는 것은 프로그램 규칙 |

**프로그램이 정한 범위**

- 도면별 모델은 해석 시 해당 Component의 원본 회로를 대체합니다. 라이브러리의 `.SUBCKT`, `.PartialCkt` 외부 핀은 입력한 도면 핀 순서로 대응합니다. 기본 순서는 SPD ExtNode, 생략 시 해당 Component의 연결 핀 등장 순서입니다. 헤더 없는 본문은 도면 핀 이름으로 대응합니다. 일반 SPICE `.SUBCKT`의 이상 인덕터는 0 Ω, SPD 본문은 기본 0.1 mΩ입니다. 명시한 `R_0`을 우선합니다.
- `spd_dc/library.py`의 검색 대상은 mod, lib, cir, sp, spi, spice, ckt, net, txt, inc, sub 확장자의 UTF-8·CP949·BOM이 있는 UTF-16 텍스트입니다. 파일당 최대 8 MiB, 링크·정션 제외. 회로 헤더와 일부 저항·스위치 본문을 색인합니다. 검색 결과는 최대 200개 표시. 파일과 회로는 각각 최대 10만 개, 도면별 설정은 64 MiB까지 저장합니다. 검색 후 각 상태의 **검사**로 회로 지원 여부를 확인할 것.
- `spd_dc/profiles.py`의 Relay·Switch는 RefDes마다 하나의 상태를 가집니다. 모든 상태에서 가능한 접점 연결의 합집합으로 NET 쌍별 관련 부품을 찾습니다. 고정 조건으로 분리된 경로는 조합에서 제외합니다. 계산 시에는 선택한 상태의 접점과 저항만으로 연결을 다시 구성합니다. 코일과 접점, 같은 부품의 독립된 극 사이에 임의 연결을 추가하지 않습니다.

- `Absent=1`은 모델 제외. Usage는 도구별로 다른 값입니다. SPD Model Injector의 활성화 표기에 맞춰 `0b1000`은 모델 사용, `0b111000`은 제외로 처리합니다. 생략한 경우 모델 본문을 읽습니다. 다른 도구의 활성화 상태와 릴레이의 실제 접점 상태를 동일시하지 않습니다.
- Sigrity의 S-parameter 소자와 구별하기 위해 S는 명시적 `.MODEL 이름 SW(...)`와 별도의 고정 전압 제어 쌍이 함께 있을 때만 저항으로 변환합니다. 문턱과 히스테리시스 범위 안에서는 초기 ON/OFF 표기만으로 정상 상태를 정하지 않습니다.
- `spd_dc/spice.py`는 텍스트 상수만 판독합니다. `spd_dc/paths.py`는 모델의 도통 그룹을 나누고 각 그룹의 핀을 해당 NET의 개별 구리 접점에 연결합니다. 모델 누락 가능성은 경로 검사에서만 사용하며 전도도를 가정하지 않습니다. 동일 핀에 연결된 복수의 보드 접점과 0 Ω은 등전위로 합칩니다.
- `tests/test_spice.py`, `tests/test_full_path.py` 및 `spd_dc/FullPath.spd`에 모델 검증, 단자 묶기, 병렬 접점과 배선 검산을 포함합니다.

### 선폭 (Sigrity 2025.1판)

- `Trace Description Lines`와 `Signal Layer Description Lines`의 `Width` 항목에 따라 개별 Trace, 해당 층, 100 µm 순으로 적용합니다. `EndingWidth`를 생략하면 양 끝의 선폭이 같습니다.
- PowerDC와 PowerSI에서 같은 시험 도면을 저장해 확인했습니다. 층 선폭이 80 µm일 때 80 µm 배선은 `Width`가 생략되고 100 µm 배선은 기록됩니다. 층 선폭을 생략하면 100 µm 배선의 `Width`가 생략됩니다.

### 절과 쪽 번호 (16.6판)

| 절 | 쪽 |
| --- | --- |
| General Format of .spd Files (파일 형식, 이어지는 줄) | 3 |
| Naming Conventions | 5 |
| `.MaterialFileName` Description Lines | 12 |
| Package Shape Description Lines (`.Shape`, Box, Polygon, Circle) | 18–21 |
| UnionizedShape Lines, Cutting Polygon | 22 |
| Plane Layer Description Lines | 24 |
| Signal Layer Description Lines | 27 |
| Medium Description Lines | 28–29 |
| Patch Description Lines | 30 |
| Padstack Description Lines, PadDef | 33–35 |
| Material Description Lines (`.Material`, `.DielectricModel`, `.MetalModel`) | 36–37 |
| Node Description Lines | 38–39 |
| Via Description Lines | 39–40 |
| Trace Description Lines | 45–47 |
| `.Connect` | 68 |

### General Format, Naming Conventions (3, 5쪽)

- 파일 형식(3쪽): "The .spd file is an ASCII formatted text file that can be read by text editors." ASCII 밖의 글자나 인코딩에 관한 내용은 문서에 없습니다.
- 이어지는 줄(3쪽): "A line which is a continuation of the previous line is marked by the plus symbol (+) at the first column of the continued line and at least one blank space right after the symbol."
- 이름 규칙(5쪽): "When providing names for package and circuit components, the following conventions apply:"
  - "Alphabetical characters are case insensitive."
  - "Total length of the name should not exceed 255."
  - "Reserved characters (which you should not use) are: space, =, comma, { }, :: and !!"
  - 쓰지 말라는 글자 조합: `CCCS`, `CCVS`, `POLY`, `PWL(1)`, `VCCAP`, `VCCS`, `VCR`, `VCVS`.

### Package Shape Description Lines (18–21쪽)

- 구간은 `.Shape ShapeName [Color = s1]`로 시작해 `.EndShape`로 끝납니다. 도형은 box, polygon, circle 세 가지입니다.
- 문법 줄
  - `Box[Affix]xxx[::NetName]{+|-} [Special void type] [PadShape][Sub-element] Color = s1 x0 y0 w h` (x0, y0는 왼쪽 아래 모서리)
  - `Polygon[Affix]xxx[::NetName] [{+|-}] [Special void type] [PadShape] [Sub-element] Color = s1 x1 y1 x2 y2 ... xn yn`
  - `Circle[Affix]xxx[::NetName] [{+|-}] [Special void type] [PadShape] [Sub-element] Color = s1 x0 y0 R` (x0, y0는 중심)
- 예시 줄은 부호를 이름에 붙여 씁니다: `Box8Zgx34::VSS- …`, `Circle8Zgx32::VDD- …`, 부호 없는 `Polygon8Zgx01234::VSS …`.
- NET 이름: "Optional net name associated with the object." 선택 항목이므로 NET 이름 없는 행은 문법에 맞는 행입니다.
- 부호: "A + sign means add an object. A - sign means subtract the object from metals. If no sign is provided, the spacing is preserved and the default adds an Object. The order of the objects is important." Polygon과 Circle에도 같은 뜻의 설명이 있습니다.
- Special void type의 값: `NormalHole_M`, `SmallHole_A`, `SmallHole_M`, `DoglegHole_A`, `DoglegHole_M`, `ThermalViaHole_A`, `ThermalViaHole_M`, `ViaHole_A`, `ViaHole_M`.
- PadShape: "Indicates that the shape element is inside a special void." 자동 생성 항목이며 편집하지 말라고 적혀 있습니다. Sub-element도 자동 생성 항목입니다.
- `UnionizedShape = …` 줄과 `CuttingPolygon…` 줄은 Shape 설명 **뒤에** 오는 줄입니다(22쪽). `.Shape` 구간 안의 행이 아닙니다.

### Padstack Description Lines (33–35쪽)

- `.PadStackDef PadStackName [OuterRadius] [InnerRadius] [Material = …]` … `.EndPadStackDef` 안에 층별 `.PadDef LayerName` … `.EndPadDef`가 들어갑니다.
- `.PadDef` 안의 줄은 `Regular`, `Anti`, `Thermal` 세 종류이고, 모양은 `Circle r | Box w h | Square a | RoundedRect_X w h | RoundedRect_Y w h | Polygon {x, y}`, 뒤에 `offSetX`, `offSetY`가 붙습니다.
- `DefaultLibLayer`로 적은 정의는 모든 층에 적용되고, 층 이름으로 적은 정의가 그것을 대신합니다.
- Thermal: "Thermal pad information is currently ignored in SPDSIM."

### Node, Via, Trace Description Lines (38–40, 45–47쪽)

- Node(38–39쪽): `Node[Affix]xxx[!!PinName][::NetName] [PolygonVertex] x = f1 y = f2 Layer = s1 [Contact = n1] [Padstack = PadStackName] [AbsoluteRotation = Angle]`.
  - "A Node can only be on a Plane or a Signal layer. If the Node is an end Node of a Trace, electric contact with the Trace is assumed, and the Contact option does not need to be specified."
  - 비아의 위 끝이나 아래 끝인 Node가 plane이나 patch 위에 있으면 금속과 접촉한 경우와 접촉하지 않은 경우가 있다고 적습니다. `Contact = 1`(기본값)은 "The Node has electric contact with the metal shape or patch", `Contact = 0`은 접촉이 없다는 뜻입니다. 대상은 Shape와 Patch의 금속입니다.
  - `PolygonVertex`: "If PolygonVertex is present, the node coincides with a polygon vertex. The Trace, of which the Node is a terminal, connects to a metal patch." 프로그램은 이 낱말을 읽지 않고, Trace가 같은 NET의 구리면과 겹치는지를 좌표로 판정합니다.
- Via(39–40쪽): `Via[Affix]xxx[::NetName] UpperNode = s1 LowerNode = s2 [Conductivity = f1] [Color = s4] [Padstack = PadStackName] [AbsoluteRotation = Angle]`.
  - `UpperNode`는 "Name of the node at the upper end of the Via", `LowerNode`는 "Name of the node at the lower end of the Via"입니다.
  - "Radius information is stored in Padstack."
  - 예시는 두 줄입니다: `Via8Zgx0100::GND UpperNode = Node04227 LowerNode = Node3373 …`, `Via1:GND UpperNode = Node13815::GND LowerNode = Node13816::GND … PadStack = PAD60SQ36D …`. 두 Node가 어느 층에 있는지, 이웃한 층이어야 하는지, 두 Node 사이의 층에서 비아가 무엇과 이어지는지는 적혀 있지 않습니다.
- Trace(45–47쪽): `Trace[Affix]xxx[::NetName] [Thermal] StartingNode = s1 EndingNode = s2 [Width = f1] [EndingWidth = f2] [Thickness = f3] [Conductivity = f4] …`.
  - `StartingNode`는 "Name of the Node at one end of the Trace", `EndingNode`는 "Name of the Node at the other end of the Trace"입니다.
- 세 절은 연결을 이름으로 가리킨 Node로 적습니다. Trace와 구리면의 연결을 말하는 문구는 위의 `PolygonVertex` 하나이고, Trace와 Via가 좌표의 겹침으로 이어진다는 문구는 없습니다(본문에서 overlap, coincide, barrel을 찾아 확인. overlap은 층의 `AreaAdj` 조정 영역 설명과 MOSFET 모델 변수에만, coincide는 `PolygonVertex` 설명에만 나오고 barrel은 나오지 않습니다).

### Medium, Material Description Lines (12, 28–29, 36–37쪽)

특성 임피던스 계산(v0.12.0)에 쓰는 유전율의 출처입니다.

- Medium(28–29쪽): `MediumXXXX thickness = f1 [Permittivity = f2] [LossTangent = f3] [Material = s1] [Conductivity = f4] [File = s1 Model = s2] [AreaAdj=< … >]`.
  - `Permittivity`: "Relative permittivity of the dielectric medium". `LossTangent`("Default is 0")와 `Conductivity`에는 기본값이 적혀 있고 `Permittivity`에는 기본값이 없습니다.
  - `Material`: "Material of medium". 예시 `Medium03 Thickness = 5.000000e+002u Material = FR4`.
  - `File`: "Character string for the name of the data file that stores the dielectric model.", `Model`: "Character string for the name of the model in the data file s1".
- Material(36–37쪽): "The Material description lines section begins with the command .Material and ends with the command .EndMaterial." 유전체 모델은 `.DielectricModel ModeName` / `*CommentLine` / `FrequencyValue PermittivityValue LossTangentValue` / `.EndDielectricModel`.
  - 예시: `.DielectricModel FR4_4.2`, `*Frequency(MHz) Permittivity LossTangent`, `1.000000e+002 4.200000e+000 2.300000e-002`. 주파수의 단위는 매개변수 설명에 없고 예시의 주석 줄에만 MHz로 적혀 있습니다.
- `.MaterialFileName`(12쪽): "The .MaterialFileName description line specifies the material file name." 형식은 `.MaterialFileName "path / material_file_name"`. 재질 파일의 형식은 이 문서에 없습니다.
- Signal(27쪽): `Signalxxxx thickness = f1 [Conductivity = f2] [Material = f1] [Width = f3] [Color = s2]`. 같은 도체층에서 배선 옆을 채우는 유전체에 관한 항목은 없습니다.
- Trace(45–47쪽)의 `BreakPoint = r1 r2 ... rn`, `UpperRef = LayerNameU1 … LayerNameUn+1`, `LowerRef = …`: "Name of the upper reference plane for the Trace section", "Name of the lower reference plane for the Trace section". 예시에는 구간마다 층 이름 또는 `N/A`가 적혀 있습니다. `Thermal` 낱말이 없는 Trace에 이 구간들이 있다고 적혀 있습니다.

### 문서에 없는 것

- Trace의 끝 Node가 다른 Node를 가진 비아의 배럴 안에 있을 때의 연결. 위 세 절에는 좌표가 겹친 도체를 연결로 본다는 말도, 보지 않는다는 말도 없습니다.
- 비아의 두 Node 사이에 있는 층(비아가 지나가기만 하는 층)에서 그 비아가 다른 도체와 이어지는지.
- NET 이름을 생략한 도형이 어느 NET에 속하는지. 문서는 NET 이름이 선택 항목이라고만 적습니다.
- `-` 도형이 빼는 대상인 "metals"의 범위. 문구에는 같은 NET으로 한정한다는 말이 없습니다.
- `Anti` 패드를 어느 구리에 적용하는지. 문서는 패드의 종류를 가리키는 낱말이라고만 적습니다.
- Plane Layer, Patch 절에는 층이 `Shape = 이름`으로 Shape 구간을 가리킨다는 것 외에 도형의 NET에 관한 내용이 없습니다.
- 같은 도체층에서 배선 옆을 채우는 유전체와, 적층의 맨 위·맨 아래 도체층 바깥의 매질.
- `.DielectricModel` 표의 여러 주파수 행 가운데 어느 것을 쓰는지, `Permittivity`와 `Material`이 함께 있을 때의 우선순위.
- ASCII가 아닌 바이트를 어떻게 읽는지. 문서는 파일이 ASCII 텍스트라고만 적습니다. 한글 이름이 든 도면의 인코딩과, 어느 인코딩으로도 풀리지 않는 바이트의 처리는 문서에 없습니다.

## 프로그램의 판독과 문서의 대응

Shape 행과 안티패드의 규칙은 v0.7.0부터의 것이고, 설명은 README 03의 **NET 이름이 없는 도형과 비아 절연 간격**에 있습니다. 배럴 안에서 끝나는 배선의 규칙은 README 03의 **비아 배럴 안에서 끝나는 배선**에 있습니다.

| 프로그램의 판독 | 근거 |
| --- | --- |
| 부호가 없거나 `+`인 행은 추가, `-`로 끝나는 행은 제거 | 문서의 부호 설명 |
| 제거 행은 그보다 앞에 적힌 구리만 자르고, 뒤에 적힌 추가 행은 그 자리를 다시 채움 | 문서 "The order of the objects is important" |
| NET 이름 없는 제거 행(공통 음각)은 같은 Shape의 모든 NET에서 앞서 그린 구리를 뺌 | 문서 "subtract the object from metals". NET을 가리지 않는 문구. 실제 도면 한 건에서 층마다 같은 자리의 구멍 199개가 구간 끝에 이름 없이 적혀 있던 것과도 맞음 |
| NET 이름 없는 추가 행(미지정 양각)은 같은 층에서 접촉한 NET이 하나이면 그 NET에 포함, 접촉이 없으면 제외, 여러 NET에 닿으면 그 NET들에 ERROR | 문서에 없음. 프로그램이 정한 규칙. 같은 층에서 맞닿은 구리는 한 도체라는 물리적 판단 |
| NET 이름이 있는 제거 행은 그 NET의 구리에만 적용. 다른 NET의 구리와 이름 없는 구리는 자르지 않음 | 문서의 문구("metals")는 NET을 가리지 않음. 프로그램은 구리를 NET별로 만들기 때문에 이렇게 읽음. 이름 있는 음각으로 다른 NET이나 이름 없는 구리와의 간격을 낸 도면에서는 PowerDC와 다르게 읽힘. 조사한 실제 도면의 한 구간에서는 이름 있는 제거 행 1,427개 가운데 다른 NET의 구리에 걸친 것이 없었음 |
| Special void type, PadShape, Sub-element, `Color = …`은 건너뜀 | 좌표가 아닌 낱말과 `이름 = 값` 쌍은 읽지 않음. 구멍의 종류에 따른 처리는 없음 |
| Box, Polygon, Circle이 아닌 행, 좌표 개수가 맞지 않는 행, 반지름이 0 이하인 Circle은 판독 오류 | 문서의 도형은 세 가지뿐 |
| `Regular`는 접점 크기와 접촉 판정에 사용, `Thermal`은 읽지 않음 | 문서 33–35쪽. Thermal은 문서도 무시한다고 적음 |
| `Anti Circle`은 Plane층에서 그 층을 지나는 다른 NET의 비아와 NET 미지정 비아에 적용. 같은 NET의 비아에는 적용하지 않음. 편심(`offSetX`, `offSetY`)과 원이 아닌 모양은 적용하지 않음 | 문서에는 문법만 있음. 적용 대상은 프로그램이 정한 규칙 |
| Trace와 Via는 `StartingNode`·`EndingNode`, `UpperNode`·`LowerNode`로 가리킨 Node에서 이어짐. 같은 층·같은 좌표·같은 `Contact`의 Node는 한 점으로 봄 | 문서 38–40, 45–47쪽. 좌표가 같은 Node를 한 점으로 보는 것은 프로그램이 정한 규칙 |
| Trace의 끝 Node가 같은 NET 비아의 Node와 다른 점이라도, 그 비아가 Node를 가진 층에서 배럴 반경 안에 있으면 비아에 연결. 끝나는 Trace의 수와 그 Node의 패드 유무는 가리지 않고, 끝점을 안에 둔 배럴이 여럿이면 모두 연결 | 문서에 없음. 프로그램이 정한 규칙. 같은 층에서 겹친 같은 NET의 구리는 한 도체라는 물리적 판단. PowerDC가 같은 도면을 연결로 읽는지는 확인하지 못함 |
| 비아가 Node 없이 지나가기만 하는 층에서는 그 배럴 안의 Trace 끝점을 연결하지 않음. 그 층에 있는 같은 NET의 구리면은 비아의 PadStack에 그 층에 적용되는 `Regular` 패드 정의가 있을 때만 연결 | 문서에 없음. 프로그램이 정한 규칙. 실제 도면에서 비아가 층마다 Node를 두고 이웃한 층 사이의 구간으로 적히는지, 여러 층을 건너뛰는 Via 행이 있는지는 확인하지 못함 |

- 구현은 `spd_dc/spd.py`의 `scan`(행의 색인), `spd_dc/ownership.py`(이름 없는 구리의 소속, 안티패드), `spd_dc/sheet.py`의 `copper`(구리 윤곽), `spd_dc/model.py`의 `build`(Node·Trace·Via의 연결, 패드와 배럴이 묶는 끝점)입니다.
- PowerDC의 계산값과 대조한 것은 아닙니다.

### 특성 임피던스에 쓰는 판독

v0.12.0부터의 규칙입니다. 설명은 README 02의 **배선 길이와 특성 임피던스**에 있습니다.

| 프로그램의 판독 | 근거 |
| --- | --- |
| Medium의 비유전율은 `Permittivity`. 없거나 읽을 수 없으면 `Material`이 가리키는 `.DielectricModel` 표에서 1000(MHz)에 가장 가까운 주파수 행의 둘째 값 | 문서 28–29, 36–37쪽. 둘이 함께 있을 때 `Permittivity`를 먼저 보는 것과 1 GHz 행을 고르는 것은 프로그램이 정한 규칙. 주파수 단위 MHz는 문서 예시의 주석 줄에 근거 |
| `.DielectricModel`의 행은 다음 명령 줄(`.`과 글자로 시작하는 줄)까지. 앞의 두 값이 숫자가 아닌 줄에서 표를 끝냄 | 문서 36–37쪽의 General Form. 모델 이름은 대소문자를 구분하지 않음(재질 이름의 기존 규칙) |
| 비유전율이 1 미만이거나 도면에서 찾을 수 없는 Medium은 유전율 미상. 그 층이 필요한 구간은 특성 임피던스를 내지 않음 | 문서에 기본값이 없음. 프로그램이 값을 가정하지 않음 |
| Medium의 `File = … Model = …`과 `.MaterialFileName`의 외부 파일은 읽지 않음 | 문서 12, 29쪽. 외부 파일의 형식이 문서에 없음 |
| 도체층에서 배선 옆과 구리가 없는 자리는 바로 위·아래 Medium 비유전율의 평균. 적층의 맨 바깥 도체층은 공기(1) | 문서에 없음. 프로그램이 정한 규칙. 프리프레그가 배선 사이를 채우고 바깥층은 공기에 닿는다는 일반적인 구조를 가정. 솔더 마스크는 도면에 Medium으로 적힌 경우에만 반영 |
| 기준면은 다른 NET의 추가 행(부호가 없거나 `+`인 Box·Circle·Polygon)의 윤곽으로 판정. 제거 행(`-`)은 읽지 않음. NET 이름 없는 행과 Trace는 기준면으로 보지 않음 | 프로그램이 정한 규칙. 큰 Plane층은 추가 행 한 개와 제거 행 수십만 개로 적혀 있어, 구멍까지 읽으면 NET마다 다른 NET의 구리를 모두 만들어야 함 |
| Trace 행의 `BreakPoint`, `UpperRef`, `LowerRef`는 읽지 않음 | 문서 45–47쪽에 있는 항목. 이 값이 적힌 도면을 확인하지 못해 형상으로 판정. 구멍 위의 구간을 가려야 하면 이 항목을 읽는 것이 다음 단계 |
| 도체 두께는 층의 `Thickness`. Trace 행의 `Thickness`와 `.TrapezoidalTraceAngle`은 특성 임피던스에 쓰지 않음(직사각형 단면) | 프로그램이 정한 범위. DCR 계산에는 두 값을 모두 씀 |

- 구현은 `spd_dc/spd.py`의 `_metadata`·`_permittivity`(적층과 유전율), `scan`(추가 행의 색인 `Board.solids`), `spd_dc/impedance.py`(기준면 판정과 단면 풀이)입니다. 시험은 `tests/test_impedance.py`입니다.
- 단면 풀이는 닫힌 식 두 개에 대조했습니다. 마이크로스트립은 두께 보정을 넣은 Hammerstad–Jensen 식(Qucs 기술 문서 *Single microstrip line*의 식 11.4–11.25)과 세 단면에서 0.12 % 이내입니다. 대칭 스트립라인은 Qucs-S 전송선 계산기의 식(`qucs-transcalc/stripline.cpp`의 `getZ0fromWidth`. 두께가 있는 도체의 근사식이고, 소스는 출처를 "[1], eq. 4.80-4.84"로만 적음)과 여섯 단면(w/b 0.1–2, t/b 0.002–0.05)에서 −0.10 %부터 +0.39 % 사이입니다.
- 두께 없는 대칭 스트립라인의 등각사상 해(Z0 = 30π·K(k′)/K(k)/√εr, k = tanh(πw/2b))는 원문을 받아 확인하지 못했습니다. 격자 해석이 두께를 줄일수록 이 값에 접근하는 것만 확인했습니다(w = b, εr = 4에서 t/b = 0.008, 0.002, 0.0005, 0.000125일 때 −1.80 %, −0.59 %, −0.24 %, −0.14 %. 격자 자체의 치우침이 약 −0.1 %).
- PowerSI·SPEED2000 등 Cadence 도구나 상용 필드 솔버의 값과 대조한 것은 아닙니다.

### 이름의 바이트와 글자

v0.8.0 다음 릴리즈부터의 규칙입니다. v0.8.0까지는 줄마다(도형, Node, 배선의 행은 이어지는 줄까지 한 덩어리로) UTF-8로, 안 되면 CP949로 읽었고, 둘 다 안 되면 도면을 읽지 못했습니다. NET의 색인 키와 `.Shape` 줄의 Shape 이름만 이름 하나씩 같은 순서로 읽었습니다. 규칙의 설명은 README 03의 **이름의 글자**에 있습니다.

| 프로그램의 판독 | 근거 |
| --- | --- |
| UTF-8로 풀리는 줄은 UTF-8. 그렇지 않은 줄은 이름마다 UTF-8, 안 되면 CP949 | 문서에 없음(3쪽은 ASCII 파일이라고만 적음). 프로그램이 정한 규칙. UTF-8 다음 CP949라는 순서는 v0.8.0까지와 같고, 읽는 단위를 줄에서 이름으로 바꿈. 줄 단위로는 같은 이름이 같은 줄의 다른 이름에 따라 다른 글자가 되어, 색인 키와 행에서 읽은 이름이 어긋났음 |
| 이름이 끝나는 곳은 공백, `=`, `,`, `{`, `}`, `::`, `!!`, 큰따옴표, `->`, `\|\|` | 문서 5쪽의 Reserved characters. 큰따옴표는 문서의 목록에 없고 값을 둘러싸는 표기라서, `->`와 `\|\|`는 프로그램이 `.NetList` 행에서 NET 이름을 자르는 자리라서 넣음(넣지 않으면 CP949 NET 이름 뒤에 `->`와 풀리지 않는 바이트가 올 때 NET 이름까지 `\xhh`로 표기되어 없는 NET이 하나 더 생김). Python의 CP949 표에서 둘째 바이트는 0x41–0x5A, 0x61–0x7A, 0x81–0xFE이므로 이 글자들은 CP949 글자의 일부가 아니고, UTF-8에서도 아님. 이름 뒤에 붙는 `+`, `-`도 같음 |
| UTF-8로도 CP949로도 풀리는 이름에서 어느 한쪽 읽기에 ASCII 밖의 공백 문자가 있으면, UTF-8이 아닌 줄에서는 CP949로 읽음. 줄 전체가 UTF-8이면 전과 같이 UTF-8 | 문서에 없음. 줄이 낱말로 나뉘는 자리를 v0.8.0과 같게 두는 규칙. Python은 글자를 낱말로 나눌 때 U+0085, U+00A0, U+3000 등도 공백으로 봄. CP949의 `혻`(C2 A0)과 `혚`(C2 85)는 UTF-8로 U+00A0, U+0085이고(양쪽에서 한 글자인 두 바이트 1,027가지 가운데 이 둘뿐. 세 글자 이상이 겹치는 조합에서는 U+205F도 가능), CP949가 읽는 ASCII 밖의 공백은 U+3000(A1 A1) 하나임. v0.8.0은 UTF-8이 아닌 줄을 통째로 CP949로 읽었으므로, 이 규칙이 있으면 CP949이고 UTF-8이 아닌 줄은 전과 같은 바이트 자리에서 낱말이 나뉨(그런 줄 40만 개로 확인). 대가로 이 바이트가 든 이름은 줄에 따라 달리 읽히는 예외로 남음(v0.8.0과 같음). KS X 1001의 한글과 한자만으로 된 이름에는 0x80–0xA0의 바이트가 없어 UTF-8로 읽어도 공백 문자가 생기지 않음 |
| 핀의 `$Package.Node…`에서는 `.Node`(대소문자 무관) 앞까지가 Package 이름 | 문서에 없음. 프로그램은 `.Connect`의 핀에서 Package 이름 뒤의 Node 이름만 취해 Node 행의 이름과 맞춤. 둘을 한 이름으로 읽으면 Package 이름의 바이트에 따라 Node 이름이 달라져 `도면 참조 누락`이 됨(CP949 Package 이름과 `Node호7` 같은 Node 이름으로 확인) |
| 두 인코딩 어느 쪽도 아닌 이름은 UTF-8로 풀리는 부분을 그대로 두고, 나머지 바이트를 `\xb5`처럼 `\x`와 소문자 16진수 두 자리로 표기. UTF-8로 풀리는 부분이 ASCII 밖의 공백 문자이면 그 바이트도 같은 방식으로 표기(U+00A0은 `\xc2\xa0`) | 문서에 없음. 프로그램이 정한 규칙. 표기는 Python의 `backslashreplace` 오류 처리기. 바이트마다 표기가 다르므로 바이트가 다른 이름은 다른 글자가 됨. 표기에서 원래 바이트를 되찾을 수 있음. 공백 문자를 표기하는 것은 이름이 그 자리에서 끊기지 않게 하려는 것임: 글자로 읽은 줄은 U+00A0, U+3000 등에서도 낱말로 나뉘는데, 색인의 NET 이름과 `.Shape` 줄의 이름은 바이트로 나누므로 표기하지 않으면 같은 이름이 두 곳에서 달리 끊김. v0.8.0에서는 읽지 못하던 이름이라 전과 달라지는 도면은 없음. ASCII의 0x1C–0x1F는 표기하지 않음(ASCII 이름에서와 같이 글자로 읽은 줄에서만 공백임. 아래). 읽는 단위는 이름이 끝나는 곳 사이의 부분이므로, 가운데에 `->`나 `\|\|`가 든 이름은 앞뒤를 따로 읽음(앞쪽이 CP949의 전각 공백 A1 A1로 풀리면 그 공백은 남음) |
| 도면에 글자로 적힌 `\x80`–`\xff` 꼴(`x`와 16진수의 대소문자 무관) 앞의 `\`는 `\x5c`로 표기. 이렇게 표기한 것과 같아질 `\x5cx…` 꼴 앞의 `\`도 같음 | 문서에 없음. 글자로 적힌 이름과 바이트를 표기한 이름이 같은 글자가 되지 않게 함. 재질 이름은 대소문자를 구분하지 않고 비교하므로 대문자로 적힌 `\XB5`도 포함. 그 밖의 `\`는 그대로(`C:\x64\bin`) |
| 같은 글자를 한 곳은 UTF-8, 다른 곳은 CP949로 적은 이름은 한 이름. 두 표기의 행을 도면에 적힌 순서대로 모두 그 NET에 넣음. 자기 NET을 적지 않은 배선과 비아는 양 끝 Node가 적은 NET 이름을 글자로 비교 | 문서에 없음. 프로그램이 정한 규칙. 글자로는 구분할 수 없는 두 이름임. Python의 CP949 표는 글자마다 바이트가 하나뿐이어서(2바이트 글자 17,048개가 모두 다른 글자), 대소문자를 구분하는 이름에서 서로 다른 바이트가 한 이름이 되는 경우는 이것뿐임. CP949 표기가 UTF-8로도 풀리는 이름은 UTF-8의 글자로 읽으므로(아래), UTF-8로 적은 같은 한글과 한 이름이 되지 않음. Cadence의 프로그램이 이 둘을 같은 이름으로 읽는지는 확인하지 못함 |
| NET, 레이어, Shape, PadStack 이름은 대소문자를 구분. 재질 이름과 `.Shape`, `.EndShape`, `.Connect`, `Thickness` 같은 키워드는 구분하지 않음 | 문서 5쪽 "Alphabetical characters are case insensitive"와 다르게 읽는 부분. 한 이름을 대소문자만 달리 적은 예제 도면에서 NET, 레이어, Shape는 그 NET이 ERROR(`도면 참조 누락`, `적층 정보가 없는 레이어`, `레이어에 대응하지 않는 Shape`)가 되고, PadStack은 정의를 찾지 못해 값이 달라지며 `정의되지 않은 PadStack 참조 Node`로 표시됨(2026-12-28 확인). 이 판독은 바꾸지 않았음. 재질 이름은 Python의 `casefold`로 비교하므로 유니코드의 대소문자 쌍도 한 이름임. UTF-8로도 풀리는 CP949 이름은 UTF-8의 글자로 읽으므로, 그 글자가 대소문자 쌍인 두 재질은 한 재질이 됨(KS X 1001 한글 61쌍. 예: `칩`·`칫`은 `Ĩ`·`ĩ`, `칙`·`친`은 `Ģ`·`ģ`). v0.8.0에서도 그 줄에 다른 CP949 글자가 없으면 같았음. `casefold`가 한 글자를 여러 글자로 펴는 경우(합자 `ﬀ`는 `ff`)에는 글자로 적힌 `\xﬀ`와 바이트 0xFF의 표기 `\xff`도 접으면 같아짐 |

- CP949 도면에서 UTF-8로도 풀리는 바이트만으로 된 이름은 UTF-8의 글자로 읽습니다(`호` → `ȣ`, `칩` → `Ĩ`). 두 바이트가 CP949와 UTF-8 양쪽에서 한 글자인 경우는 1,027가지이고, 그 가운데 한글은 345자, KS X 1001 한글 2,350자 가운데서는 217자(`징`부터 `효`까지의 일부. `창`, `책`, `체`, `치`, `칩`, `카`, `크`, `키`, `타`, `트`, `표`, `호`, `화`, `회` 등)입니다. `전`, `원`, `상`, `부`, `층`, `판`처럼 나머지 글자가 하나라도 든 이름은 CP949로 읽습니다. 어느 자리에서나 같은 글자로 읽으므로 이름끼리의 대응은 유지되고 표시만 다릅니다(공백 문자와 재질 이름의 대소문자는 위 표의 예외). v0.8.0에서도 계산되는 NET과 Shape의 이름은 이렇게 표시됐습니다(색인 키를 이름 하나씩 읽었으므로). 도면 전체의 인코딩을 먼저 판정하면 피할 수 있지만, 그러면 한 이름의 글자가 도면의 다른 곳에 있는 바이트에 따라 달라집니다.
- ASCII 밖의 공백 문자와 ASCII의 0x1C–0x1F는 줄을 글자로 읽은 뒤 낱말로 나눌 때만 공백입니다. 행의 첫 낱말(객체 이름과 NET)과 `.Shape` 줄의 이름은 바이트로 나누며 ASCII의 공백과 탭만 구분자로 봅니다. 그래서 이런 글자가 UTF-8이나 CP949로 풀리는 NET 이름 안이나 첫 낱말 바로 뒤에 있으면 색인의 NET 이름과 행에서 읽은 이름이 어긋나 그 NET이 ERROR가 됩니다(예: CP949의 전각 공백 A1 A1이 든 NET 이름은 `선택한 NET에 Node 데이터가 없습니다`). 핀 이름 안에 있으면 그 핀이 알림 없이 빠져 값이 달라집니다(예제 도면의 핀 `B2`를 A1 A1로 시작하는 이름으로 바꾸면 VDD가 60 °C에서 1.07898 mΩ이 아니라 1.11234 mΩ). 속성과 값 사이에서는 공백으로 읽힙니다. v0.8.0과 같고 바꾸지 않았습니다. 이런 글자만 있는 줄은 빈 줄로 읽습니다(v0.9.0까지는 그런 줄이 `.Connect`, `.NetList`, `.PadStackDef`, `.MetalModel` 구역이나 도체층의 `.Shape` 안에 있으면 도면을 열지 못했습니다). 가이드 5쪽은 공백을 이름에 쓸 수 없는 글자로 적습니다.
- 구현은 `spd_dc/spd.py`의 `decode`, `_utf8`과 `scan`의 색인 키 변환입니다. 시험은 `tests/test_encoding.py`입니다.
- Cadence의 프로그램이 ASCII 밖의 바이트를 어떻게 읽는지와 대조한 것은 아닙니다.
