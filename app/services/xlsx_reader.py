"""XLSX 读写（仅标准库；不引入 openpyxl/pandas）。

支持读取：sharedStrings / inlineStr / 数值 / 布尔；保留行号与列引用。
支持写入：最简 XLSX（inlineStr + 数值），用于构造合成演示文件。
"""

from __future__ import annotations

import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

NS_MAIN = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_PKGREL = "http://schemas.openxmlformats.org/package/2006/relationships"

_REF_RE = re.compile(r"^([A-Z]+)(\d+)$")


def col_to_idx(ref: str) -> int:
    m = re.match(r"^([A-Z]+)", ref or "")
    if not m:
        return 0
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def idx_to_col(idx: int) -> str:
    n = idx + 1
    out = ""
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


class Cell:
    __slots__ = ("value", "type", "style", "ref")

    def __init__(self, value: Any = None, type_: str = "n", style: Optional[str] = None, ref: str = ""):
        self.value = value
        self.type = type_
        self.style = style
        self.ref = ref

    def __repr__(self) -> str:  # pragma: no cover - debug only
        return f"Cell({self.value!r}, {self.type!r})"


class Sheet:
    def __init__(self, name: str):
        self.name = name
        self.rows: List[Dict[int, Cell]] = []
        self.merged: List[str] = []

    def row(self, idx: int) -> Dict[int, Cell]:
        while len(self.rows) <= idx:
            self.rows.append({})
        return self.rows[idx]

    def set(self, row_idx: int, col_idx: int, value: Any, type_: Optional[str] = None) -> None:
        cells = self.row(row_idx)
        if type_ is None:
            if isinstance(value, bool):
                type_ = "b"
            elif isinstance(value, (int, float)):
                type_ = "n"
            else:
                type_ = "inlineStr"
        cells[col_idx] = Cell(
            value=value, type_=type_, ref=f"{idx_to_col(col_idx)}{row_idx + 1}"
        )

    def values(self) -> List[List[Any]]:
        out = []
        for cells in self.rows:
            if not cells:
                out.append([])
                continue
            width = max(cells) + 1
            row = [None] * width
            for c, cell in cells.items():
                row[c] = cell.value
            out.append(row)
        return out

    def text_rows(self) -> List[List[str]]:
        return [
            ["" if v is None else str(v) for v in row]
            for row in self.values()
        ]


def _read_shared(zf: zipfile.ZipFile) -> List[str]:
    if "xl/sharedStrings.xml" not in zf.namelist():
        return []
    root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
    return [
        "".join(t.text or "" for t in si.iter(f"{{{NS_MAIN}}}t"))
        for si in root.findall(f"{{{NS_MAIN}}}si")
    ]


def _read_sheet(zf: zipfile.ZipFile, sheet_path: str, shared: List[str]) -> Sheet:
    root = ET.fromstring(zf.read(sheet_path))
    # 先拿名称：调用方负责命名，这里用临时名
    sheet = Sheet("")
    for c in root.iter(f"{{{NS_MAIN}}}mergeCell"):
        ref = c.get("ref")
        if ref:
            sheet.merged.append(ref)
    for row in root.iter(f"{{{NS_MAIN}}}row"):
        cells: Dict[int, Cell] = {}
        for c in row.findall(f"{{{NS_MAIN}}}c"):
            ref = c.get("r") or ""
            t = c.get("t") or "n"
            v_el = c.find(f"{{{NS_MAIN}}}v")
            is_el = c.find(f"{{{NS_MAIN}}}is")
            value: Any = None
            if is_el is not None:
                value = "".join(
                    tn.text or "" for tn in is_el.iter(f"{{{NS_MAIN}}}t")
                )
            elif v_el is not None:
                raw = v_el.text
                if t == "s":
                    try:
                        value = shared[int(raw)]
                    except (ValueError, IndexError):
                        value = raw
                elif t == "b":
                    value = raw == "1"
                else:
                    try:
                        value = float(raw) if raw is not None and "." in raw else int(raw)
                    except (TypeError, ValueError):
                        value = raw
            cells[col_to_idx(ref)] = Cell(
                value=value, type_=t, style=c.get("s"), ref=ref
            )
        sheet.rows.append(cells)
    return sheet


def read_workbook(path: str | Path) -> List[Sheet]:
    """返回工作表列表（按工作簿顺序）。只读，不修改原文件。"""
    p = Path(path)
    with zipfile.ZipFile(p) as zf:
        names = zf.namelist()
        shared = _read_shared(zf)
        wb = ET.fromstring(zf.read("xl/workbook.xml"))
        rels: Dict[str, str] = {}
        rroot = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
        for rel in rroot.findall(f"{{{NS_PKGREL}}}Relationship"):
            rid, target = rel.get("Id"), rel.get("Target")
            if rid and target:
                rels[rid] = target

        out: List[Sheet] = []
        for sh in wb.iter(f"{{{NS_MAIN}}}sheet"):
            name = sh.get("name") or f"Sheet{len(out) + 1}"
            target = rels.get(sh.get(f"{{{NS_REL}}}id") or "", "")
            sheet_path = ""
            if target:
                cand = target if target.startswith("xl/") else "xl/" + target.lstrip("/")
                if cand in names:
                    sheet_path = cand
                else:
                    alt = [n for n in names if n.endswith(target.split("/")[-1])]
                    if alt:
                        sheet_path = alt[0]
            if not sheet_path:
                continue
            sheet = _read_sheet(zf, sheet_path, shared)
            sheet.name = name
            out.append(sheet)
        return out


def write_workbook(path: str | Path, sheets: List[Sheet]) -> Path:
    """写最简 XLSX（inlineStr + 数值），供构造合成演示文件。"""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    ns_decl = (
        'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    )
    sheet_xmls: List[str] = []
    for idx, sheet in enumerate(sheets, start=1):
        parts = [
            f'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>',
            f'<worksheet {ns_decl}>',
        ]
        for r_idx, cells in enumerate(sheet.rows, start=1):
            if not cells:
                continue
            parts.append(f'<row r="{r_idx}">')
            for c_idx in sorted(cells):
                cell = cells[c_idx]
                ref = cell.ref or f"{idx_to_col(c_idx)}{r_idx}"
                if cell.type == "inlineStr":
                    val = (
                        str(cell.value)
                        .replace("&", "&amp;")
                        .replace("<", "&lt;")
                        .replace(">", "&gt;")
                    )
                    parts.append(
                        f'<c r="{ref}" t="inlineStr"><is><t xml:space="preserve">{val}</t></is></c>'
                    )
                elif cell.type == "b":
                    parts.append(f'<c r="{ref}" t="b"><v>{1 if cell.value else 0}</v></c>')
                elif cell.value is None:
                    continue
                else:
                    parts.append(f'<c r="{ref}"><v>{cell.value}</v></c>')
            parts.append("</row>")
        parts.append("</worksheet>")
        sheet_xmls.append("".join(parts))

    wb_sheets = "".join(
        f'<sheet name="{s.name}" sheetId="{i}" r:id="rId{i}"/>'
        for i, s in enumerate(sheets, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"<workbook {ns_decl}>"
        f"<sheets>{wb_sheets}</sheets></workbook>"
    )
    rels = "".join(
        f'<Relationship Id="rId{i}" '
        f'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        f'Target="worksheets/sheet{i}.xml"/>'
        for i in range(1, len(sheets) + 1)
    )
    rels += (
        f'<Relationship Id="rId{len(sheets) + 1}" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" '
        'Target="styles.xml"/>'
    )
    wb_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f"{rels}</Relationships>"
    )
    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f"<styleSheet {ns_decl}></styleSheet>"
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>'
        + "".join(
            f'<Override PartName="/xl/worksheets/sheet{i}.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for i in range(1, len(sheets) + 1)
        )
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        f'<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/></Relationships>'
    )

    with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", root_rels)
        zf.writestr("xl/workbook.xml", workbook_xml)
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels)
        zf.writestr("xl/styles.xml", styles_xml)
        for i, xml in enumerate(sheet_xmls, start=1):
            zf.writestr(f"xl/worksheets/sheet{i}.xml", xml)
    return p


def sheet_from_rows(name: str, rows: List[List[Any]]) -> Sheet:
    s = Sheet(name)
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            if value is None or value == "":
                continue
            s.set(r, c, value)
    return s


__all__ = [
    "Cell",
    "Sheet",
    "col_to_idx",
    "idx_to_col",
    "read_workbook",
    "sheet_from_rows",
    "write_workbook",
]
