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

### 선폭 (Sigrity 2025.1판)

- `Trace Description Lines`와 `Signal Layer Description Lines`의 `Width` 항목에 따라 개별 Trace, 해당 층, 100 µm 순으로 적용합니다. `EndingWidth`를 생략하면 양 끝의 선폭이 같습니다.
- PowerDC와 PowerSI에서 같은 시험 도면을 저장해 확인했습니다. 층 선폭이 80 µm일 때 80 µm 배선은 `Width`가 생략되고 100 µm 배선은 기록됩니다. 층 선폭을 생략하면 100 µm 배선의 `Width`가 생략됩니다.

### 절과 쪽 번호 (16.6판)

| 절 | 쪽 |
| --- | --- |
| Package Shape Description Lines (`.Shape`, Box, Polygon, Circle) | 18–21 |
| UnionizedShape Lines, Cutting Polygon | 22 |
| Plane Layer Description Lines | 24 |
| Signal Layer Description Lines | 27 |
| Medium Description Lines | 28 |
| Patch Description Lines | 30 |
| Padstack Description Lines, PadDef | 33–35 |
| Node Description Lines | 38–39 |
| Via Description Lines | 39–40 |
| Trace Description Lines | 45–47 |
| `.Connect` | 68 |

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

### 문서에 없는 것

- Trace의 끝 Node가 다른 Node를 가진 비아의 배럴 안에 있을 때의 연결. 위 세 절에는 좌표가 겹친 도체를 연결로 본다는 말도, 보지 않는다는 말도 없습니다.
- 비아의 두 Node 사이에 있는 층(비아가 지나가기만 하는 층)에서 그 비아가 다른 도체와 이어지는지.
- NET 이름을 생략한 도형이 어느 NET에 속하는지. 문서는 NET 이름이 선택 항목이라고만 적습니다.
- `-` 도형이 빼는 대상인 "metals"의 범위. 문구에는 같은 NET으로 한정한다는 말이 없습니다.
- `Anti` 패드를 어느 구리에 적용하는지. 문서는 패드의 종류를 가리키는 낱말이라고만 적습니다.
- Plane Layer, Patch 절에는 층이 `Shape = 이름`으로 Shape 구간을 가리킨다는 것 외에 도형의 NET에 관한 내용이 없습니다.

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
