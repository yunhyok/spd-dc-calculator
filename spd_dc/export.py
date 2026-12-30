"""Stream a self-contained, numeric Excel report without requiring Microsoft Office."""

from pathlib import Path
from tempfile import NamedTemporaryFile

from xlsxwriter import Workbook

from . import __version__
from .model import ANALYSIS_MODES

SHEET_ROWS = 1_048_576 - 4
UNITS = {"mOhm": 1000, "Ohm": 1}


def analysis_summary(report):
    """Keep the requested pitch distinct from the actual use of adaptive meshing."""
    opts = report.settings
    used = sum(stats.get("adaptive_sheets", 0) for stats, _ in report.stats.values())
    adaptive = f"켬 ({used:,}면 적용)" if opts.adaptive else "끔"
    finish = f"  ·  Finish 선폭 {len(opts.finish_um):,}종" if opts.finish else ""
    angle = f"  ·  단면 각도 {len(opts.angles_deg):,}층 지정" if opts.angles else ""
    return f"{ANALYSIS_MODES[opts.analysis]}  ·  요청 간격 {opts.pitch_mm:g} mm  ·  적응형 메시 {adaptive}{finish}{angle}"


def export(report, path, unit, check=lambda: None, progress=lambda percent, text: None):
    path = Path(path)
    if path.suffix.lower() != ".xlsx" or path.resolve() == report.board.path or path.is_symlink():
        raise ValueError("새 .xlsx 파일 경로를 선택해 주세요.")
    if not report.rows or unit not in UNITS:
        raise ValueError("결과와 단위를 확인해 주세요.")
    try:
        with NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as temp:
            tmp = Path(temp.name)
    except OSError as error:
        raise ValueError(f"저장 폴더에 쓸 수 없습니다 · {path.parent}") from error
    try:
        with Workbook(
            tmp, {"constant_memory": True, "strings_to_urls": False, "strings_to_formulas": False}
        ) as book:
            _write(book, report, unit, check, progress)
        check()
        try:
            tmp.replace(path)
        except PermissionError as error:
            raise ValueError(
                f"파일을 바꿀 수 없습니다. Excel 등에서 열려 있으면 닫고 다시 저장해 주세요 · {path.name}"
            ) from error
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _write(book, report, unit, check, progress):
    def style(**kwargs):
        return book.add_format(
            {
                "font_name": "맑은 고딕",
                "font_size": 10,
                "align": "center",
                "valign": "vcenter",
                **kwargs,
            }
        )

    title = style(
        font_size=14, bold=True, bg_color="#20354E", font_color="white", align="left", indent=1
    )
    detail = style(align="left", indent=1, font_color="#334155")
    heading = style(bg_color="#DAE9F9", bold=True, bottom=1)
    cell = style(bottom=1, bottom_color="#D9DFE7")
    numeric = style(
        num_format="0.000000000###", bold=True, font_color="#204E80", bottom=1, bottom_color="#D9DFE7"
    )
    warning = style(bold=True, font_color="#B42121", bottom=1, bottom_color="#D9DFE7")
    distance = style(num_format="0.000###", bottom=1, bottom_color="#D9DFE7")
    ohms = style(num_format="0.00", bottom=1, bottom_color="#D9DFE7")

    def table(name, caption, info, headers, widths, count):
        page = book.add_worksheet(name)
        page.hide_gridlines(2)
        page.freeze_panes(4, 1)
        page.set_default_row(19)
        for i, width in enumerate(widths):
            page.set_column(i, i, width)
        page.set_row(0, 30)
        page.set_row(3, 24)
        page.merge_range(0, 0, 0, len(headers) - 1, caption, title)
        page.merge_range(1, 0, 1, len(headers) - 1, info, detail)
        page.merge_range(2, 0, 2, len(headers) - 1, report.board.path.name, detail)
        page.write_row(3, 0, headers, heading)
        page.autofilter(3, 0, 3 + count, len(headers) - 1)
        page.set_landscape()
        page.repeat_rows(0, 3)
        page.fit_to_pages(1, 0)
        return page

    def pages(rows, name, caption, info, headers, widths, count=None):
        count = len(rows) if count is None else count
        for index, item in enumerate(rows):
            page, offset = divmod(index, SHEET_ROWS)
            if not offset:
                title = name if not page else f"{name} {page + 1}"
                tab = table(title, caption, info, headers, widths, min(SHEET_ROWS, count - index))
            if index % 1024 == 0:
                check()
                if name == "DCR":
                    progress(95 * index / len(rows), f"Excel 저장   ·   {index:,} / {len(rows):,}건")
            yield tab, offset + 4, item

    opts = report.settings
    summary = ("PCB 전체 경로 · SPICE  ·  " if report.paths else "") + analysis_summary(report)
    src, dst = report.source, report.destination
    full = bool(report.paths)
    switching = report.switching
    states = ["릴레이·스위치 상태"] if switching else []
    state_width = [50] if switching else []
    # Rows without a length are ruled like the others where a row beside them has one. A
    # result that has none at all, as of power NETs, is written as fast as it was.
    ruled = any(row.length is not None for row in report.rows)
    info = f"{src.label} → {dst.label}    |    {report.mode}    |    {opts.temperature:g} °C    |    {len(report.rows):,}건"
    for results, i, row in pages(
        report.rows,
        "DCR",
        f"01 / 직류 저항   ·   {unit}      |      {summary}",
        info,
        [
            "입력 NET" if full else "NET",
            "입력 분류" if full else "분류",
            "입력 단자" if src.multiple else "입력 RefDes",
            "입력 핀",
            "출력 단자" if dst.multiple else "출력 RefDes",
            "출력 핀",
            f"DCR ({unit})",
            "상태",
            # The earlier columns stay where they were. A length is that of the shortest way
            # between the two pins, and the two after it are its parts.
            "출력 NET" if full else "길이 (mm)",
            "출력 분류" if full else "배선 (mm)",
            "포함 NET 수" if full else "비아 (mm)",
        ]
        # The characteristic impedance of the traces of that way: their mean by length, the
        # least and the most, and how much of the traces has one.
        + ([] if full else ["Z0 (Ω)", "Z0 최소 (Ω)", "Z0 최대 (Ω)", "Z0 구간 (mm)"])
        + states,
        [
            39,
            14,
            38 if src.multiple else 20,
            19,
            38 if dst.multiple else 20,
            19,
            24,
            13,
            39 if full else 15,
            15,
            15,
        ]
        + ([] if full else [13, 13, 13, 13])
        + state_width,
    ):
        path = report.paths.get(row.net)
        net = path.start if path else row.net
        results.write_row(
            i,
            0,
            [net, report.board.nets[net], row.src, row.src_pin, row.dst, row.dst_pin],
            cell,
        )
        if row.ohm is not None:
            results.write_number(i, 6, row.ohm * UNITS[unit], numeric)
        else:
            results.write_blank(i, 6, None, cell)
        results.write_string(i, 7, row.status, cell if row.status == "OK" else warning)
        if path:
            results.write_row(
                i,
                8,
                [
                    path.end,
                    report.board.nets[path.end],
                    len(path.nets) if row.status != "ERROR" else None,
                ]
                + ([path.condition] if switching else []),
                cell,
            )
        elif row.length is not None:
            for column, metres in enumerate((row.length.total, *row.length), 8):
                results.write_number(i, column, metres * 1000, distance)
            if row.impedance is not None:
                results.write_row(i, 11, row.impedance[:3], ohms)
                results.write_number(i, 14, row.impedance.metres * 1000, distance)
            else:
                results.write_row(i, 11, [None] * 4, cell)
        elif ruled:
            for column in range(8, 15):
                results.write_blank(i, column, None, cell)
    info = (
        f"{summary}    |    도면 · {report.board.angle_summary}    |    도면 선폭 (Trace → 층 → 100 µm)    |    OPEN  연결 경로 없음"
        f"    |    ERROR  해석 불가    |    SPD DC Calculator {__version__}"
    )
    for audit, i, (net, (stats, notes)) in pages(
        report.stats.items(),
        "NET",
        "02 / 계산 조건 및 도면 정보",
        info,
        [
            "입력 NET → 출력 NET" if full else "NET",
            "SPD 활성",
            "Node",
            "Trace",
            "SPD 기본 폭 참조" if opts.finish else "SPD 기본 폭 적용",
            "Via",
            "패드 접촉",
            "면 영역",
            "삼각 요소",
            "참고 사항",
            "적응형 적용 면 수",
            "4단자 구간 수",
            "경사층 Trace 수",
        ]
        + states,
        [39, 13, 12, 12, 16, 12, 14, 12, 15, 76, 21, 18, 20] + state_width,
    ):
        values = [
            stats.get(k, 0) if stats else None
            for k in ("nodes", "traces", "default_width", "vias", "pad_contacts", "sheets", "triangles")
        ]
        members = report.paths[net].nets if full else (net,)
        active = not any(n in report.board.inactive for n in members)
        label = report.paths[net].label if full else net
        audit.write_row(i, 0, [label, "예" if active else "아니요", *values], cell)
        if switching:
            audit.write_string(i, 13, report.paths[net].condition, cell)
        audit.write_string(i, 9, notes, detail if stats else warning)
        # Preserve the existing columns, including notes in column J.
        audit.write_row(
            i,
            10,
            [
                stats.get(k, 0) if stats else None
                for k in ("adaptive_sheets", "local_cells", "angled_traces")
            ],
            cell,
        )

    pins = []
    for role, port in (("입력", src), ("출력", dst)):
        selected = (
            {p.start if role == "입력" else p.end for p in report.paths.values()}
            if full
            else report.stats
        )
        for component, ref, net, group in port.connections(report.board):
            if net in selected:
                layer = (report.board.placements.get(ref, ""),) if full else ()
                pins.extend((net, role, component, ref, pin.name, pin.node, *layer) for pin in group)
    for page, i, row in pages(
        pins,
        "Pins",
        "03 / 측정 핀",
        "Lumped 측정 시 같은 단자의 선택 핀을 등전위로 연결",
        ["NET", "구분", "Component", "RefDes", "핀", "Node"] + (["실장층"] if full else []),
        [39, 12, 28, 20, 20, 38] + ([24] if full else []),
    ):
        page.write_row(i, 0, row, cell)

    def devices():
        for path in report.paths.values():
            check()
            suffix = (path.condition,) if switching else ()
            members = set(path.nets)
            for part in path.parts:
                terminals = {}
                for net, node, pin in part.contacts:
                    if net in members or part.error:
                        terminals.setdefault(pin, []).append(f"{net} / {node}")
                prefix = (
                    path.label,
                    part.ref,
                    part.component,
                    report.board.placements.get(part.ref, ""),
                )
                if not part.edges:
                    yield *prefix, "", "", "", None, part.error or "동일 핀 연결", *suffix
                for a, b, ohm, element in part.edges:
                    left, right = (", ".join(terminals.get(pin, [pin])) for pin in (a, b))
                    yield *prefix, element, left, right, ohm * UNITS[unit], "", *suffix

    if full:
        for page, i, row in pages(
            devices(),
            "SPICE",
            "PCB 전체 경로 · 부품별 DC 등가 회로",
            "회로에 포함된 소자값입니다. 병렬 경로가 있어 단순 합산할 수 없습니다. 모델 오류는 대표 부품 3개까지 표시합니다.",
            [
                "입력 NET → 출력 NET",
                "RefDes",
                "Component",
                "실장층",
                "소자",
                "단자 1",
                "단자 2",
                f"저항 ({unit})",
                "참고 사항",
            ]
            + states,
            [48, 24, 36, 20, 22, 42, 42, 22, 48] + state_width,
            count=sum(path.device_rows for path in report.paths.values()),
        ):
            page.write_row(i, 0, row, warning if row[8] and row[8] != "동일 핀 연결" else cell)

    def switches():
        for path in report.paths.values():
            condition = path.condition
            for component, ref, state in path.states:
                device = report.board.assignments[component]
                model = next(s for s in device.states if s.label == state)
                source = "SPD 원본" if model.source == "spd" else model.name or "직접 입력"
                yield (
                    path.label,
                    condition,
                    ref,
                    component,
                    device.role,
                    state,
                    "전체 개방" if model.opened else source,
                    "고정" if ref in device.fixed else "조합",
                )

    if switching:
        for page, i, row in pages(
            switches(),
            "Switches",
            "릴레이·스위치 / 상태별 적용 모델",
            "출력 경로가 열려 있어도 해당 조건에 지정한 모든 스위치를 표시합니다.",
            [
                "입력 NET → 출력 NET",
                "릴레이·스위치 상태",
                "RefDes",
                "Component",
                "역할",
                "상태",
                "모델",
                "지정",
            ],
            [48, 50, 22, 36, 14, 24, 36, 12],
            count=sum(len(p.states) for p in report.paths.values()),
        ):
            page.write_row(i, 0, row, cell)
    layers = opts.trace_layers(report.board)
    angles = opts.angles
    if any(layer.trace_angle is not None for layer in layers.values()):
        for page, i, (name, layer) in pages(
            layers.items(),
            "Stackup",
            "04 / 배선 단면 각도   ·   Trace의 Width와 EndingWidth는 넓은 면 기준",
            "도체층 두께 기준의 폭 감소량입니다. 개별 Trace에 두께가 있으면 그 값으로 다시 계산합니다. 면과 비아는 제외합니다.",
            [
                "도체층",
                "두께 (µm)",
                "적용 각도 (°)" if angles else "단면 각도 (°)",
                "각도 출처",
                "평균 폭 감소 (µm)",
                "좁은 면 폭 감소 (µm)",
            ]
            + (["도면 각도 (°)"] if angles else []),
            [42, 16, 18, 18, 24, 26] + ([18] if angles else []),
        ):
            thickness = layer.thickness * 1e6
            reduction = thickness * layer.trace_slope
            source = "SPD" if layer.trace_angle is not None else "기본값"
            if name in angles:
                source = "사용자 지정"
            page.write_row(
                i, 0, [name, thickness, layer.trace_angle or 90, source, reduction, 2 * reduction], cell
            )
            if angles:
                page.write(i, 6, report.board.layers[name].trace_angle or 90, cell)
    if opts.finish:
        for page, i, pair in pages(
            opts.finish_um,
            "Finish",
            "정밀 해석   ·   Trace 선폭 보정",
            "전체 층 공통   ·   표에 없는 선폭은 도면값 사용   ·   넓은 면 기준",
            ["도면 선폭 (µm)", "Finish 선폭 (µm)"],
            [40, 40],
        ):
            page.write_row(i, 0, pair, cell)
    progress(99, "Excel 통합 문서 압축 중")
