"""``文案库.xlsx`` 导出器（Layer 4 / D9）。

红线约束（D9）：
- 仅包含 ``901–903`` 推送文案与 ``906`` 创意素材摘要工作表，绝不包含任何历史扩展频道列；
- 保留所有合法 Unicode Emoji（含奖励品类的 💰 / 💵 / 🪙 等）；
- 所有文案单元格均经 ``encode_emojis_to_html_entities_once`` 执行单次幂等 HTML 数字实体编码，
  严禁出现 ``&amp;#...`` 双重转义。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import html
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from pushlab2.core.contracts import CreativeIntent, utc_now_iso
from pushlab2.core.emoji_utils import encode_emojis_to_html_entities_once, extract_emojis

_HEADER_FILL = PatternFill(start_color="1E293B", end_color="1E293B", fill_type="solid")
_ALT_ROW_FILL = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
_HEADER_FONT = Font(color="FFFFFF", bold=True, size=11)
_BODY_FONT = Font(color="0F172A", size=10)
_THIN_SIDE = Side(style="thin", color="CBD5E1")
_CELL_BORDER = Border(left=_THIN_SIDE, right=_THIN_SIDE, top=_THIN_SIDE, bottom=_THIN_SIDE)
_HEADER_ALIGN = Alignment(horizontal="center", vertical="center", wrap_text=True)
_BODY_ALIGN = Alignment(horizontal="left", vertical="top", wrap_text=True)


@dataclass(frozen=True)
class CopyExcelEntry:
    """导出 Excel 所需的单条物料上下文。"""

    intent: CreativeIntent
    provider_id: str = ""
    spec_files: Mapping[str, str] = field(default_factory=dict)
    physical_ok: bool = True
    observation_summary: str = ""


def _normalize_entry(item: CreativeIntent | CopyExcelEntry) -> CopyExcelEntry:
    if isinstance(item, CopyExcelEntry):
        return item
    return CopyExcelEntry(intent=item)


def _encode_once(text: str) -> str:
    return encode_emojis_to_html_entities_once(text or "")


def _count_emojis_idempotent(*texts: str) -> int:
    total = 0
    for raw in texts:
        if not raw:
            continue
        total += len(extract_emojis(html.unescape(raw)))
    return total


def _style_sheet(
    ws: object,
    headers: Sequence[str],
    rows: Sequence[Sequence[object]],
    col_widths: Sequence[int],
) -> None:
    ws.append(list(headers))
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.border = _CELL_BORDER
        cell.alignment = _HEADER_ALIGN
        width = col_widths[col_idx - 1] if col_idx - 1 < len(col_widths) else 18
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.row_dimensions[1].height = 24

    for row_offset, row_values in enumerate(rows, start=2):
        ws.append(list(row_values))
        use_alt = row_offset % 2 == 1
        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=row_offset, column=col_idx)
            cell.font = _BODY_FONT
            cell.border = _CELL_BORDER
            cell.alignment = _BODY_ALIGN
            if use_alt:
                cell.fill = _ALT_ROW_FILL

    ws.freeze_panes = "A2"
    last_col = get_column_letter(len(headers))
    last_row = max(1, len(rows) + 1)
    ws.auto_filter.ref = f"A1:{last_col}{last_row}"


def export_copy_excel(
    entries: Sequence[CreativeIntent | CopyExcelEntry],
    output_path: str | Path,
    *,
    batch_id: str = "",
) -> Path:
    """导出 ``文案库.xlsx``（仅覆盖 901–903 与 906，严格执行 D9 单次 Emoji 编码）。"""
    normalized = [_normalize_entry(item) for item in entries]
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()

    # Sheet 1: 901-903 推送文案
    ws_push = wb.active
    ws_push.title = "901-903_推送文案"
    push_headers = (
        "批次ID",
        "套序号",
        "IntentID",
        "品类",
        "地区",
        "语言",
        "频道",
        "风格",
        "价值支柱",
        "标题",
        "正文",
        "CTA提示",
        "Emoji数",
        "引擎",
    )
    push_rows: list[tuple[object, ...]] = []
    channel_counts: Counter[str] = Counter()

    for entry in normalized:
        intent = entry.intent
        for push in intent.copy_pushes:
            channel_counts[push.channel] += 1
            enc_title = _encode_once(push.title)
            enc_body = _encode_once(push.body)
            enc_cta = _encode_once(push.cta_hint)
            emoji_count = _count_emojis_idempotent(push.title, push.body, push.cta_hint)
            push_rows.append(
                (
                    intent.batch_id,
                    intent.set_index,
                    intent.intent_id,
                    intent.category_id,
                    intent.region_code,
                    push.language_code,
                    push.channel,
                    intent.style_id,
                    push.pillar_id or intent.pillar_trace.pillar_id,
                    enc_title,
                    enc_body,
                    enc_cta,
                    emoji_count,
                    entry.provider_id,
                )
            )
    _style_sheet(
        ws_push,
        push_headers,
        push_rows,
        (18, 8, 22, 16, 8, 8, 8, 18, 18, 28, 44, 18, 10, 16),
    )

    # Sheet 2: 906 创意素材
    ws_906 = wb.create_sheet(title="906_创意素材")
    headers_906 = (
        "批次ID",
        "套序号",
        "IntentID",
        "品类",
        "地区",
        "语言",
        "风格",
        "价值支柱",
        "切入角度",
        "主标题",
        "副标题",
        "CTA文案",
        "CTA形状",
        "CTA材质",
        "CTA底色",
        "Emoji数",
        "物理校验",
        "01_160文件",
        "02_265文件",
        "03_625文件",
        "04_500文件",
        "非阻塞观察摘要",
        "备注",
        "引擎",
    )
    rows_906: list[tuple[object, ...]] = []
    for entry in normalized:
        intent = entry.intent
        c906 = intent.copy_906
        enc_headline = _encode_once(c906.headline)
        enc_sub = _encode_once(c906.subheadline)
        enc_cta = _encode_once(c906.cta_label)
        enc_notes = _encode_once(c906.notes)
        emoji_count = _count_emojis_idempotent(c906.headline, c906.subheadline, c906.cta_label)
        rows_906.append(
            (
                intent.batch_id,
                intent.set_index,
                intent.intent_id,
                intent.category_id,
                intent.region_code,
                c906.language_code,
                intent.style_id,
                intent.pillar_trace.label,
                intent.pillar_trace.angle,
                enc_headline,
                enc_sub,
                enc_cta,
                intent.cta_shape_id,
                intent.cta_material_id,
                intent.cta_bg_hex,
                emoji_count,
                "通过" if entry.physical_ok else "阻断",
                entry.spec_files.get("exact_160", ""),
                entry.spec_files.get("exact_265", ""),
                entry.spec_files.get("exact_625", ""),
                entry.spec_files.get("exact_500", ""),
                entry.observation_summary,
                enc_notes,
                entry.provider_id,
            )
        )
    _style_sheet(
        ws_906,
        headers_906,
        rows_906,
        (18, 8, 22, 16, 8, 8, 18, 18, 24, 28, 30, 16, 16, 16, 12, 10, 10, 26, 26, 26, 26, 36, 24, 16),
    )

    # Sheet 3: 汇总
    ws_sum = wb.create_sheet(title="汇总")
    effective_batch = batch_id or (normalized[0].intent.batch_id if normalized else "")
    sum_rows = [
        ("批次ID", effective_batch),
        ("生成时间 (UTC)", utc_now_iso()),
        ("906 创意条目数", len(normalized)),
        ("901 推送文案数", channel_counts.get("901", 0)),
        ("902 推送文案数", channel_counts.get("902", 0)),
        ("903 推送文案数", channel_counts.get("903", 0)),
        ("901-903 文案总数", len(push_rows)),
        ("Emoji 编码策略", "D9 单次幂等 HTML 数字实体编码"),
    ]
    _style_sheet(ws_sum, ("统计项", "数值"), sum_rows, (24, 42))

    wb.save(target)
    return target
