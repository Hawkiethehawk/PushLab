"""离线自包含 ``preview.html`` 渲染器（Layer 4）。

功能：
- 同套 4 规格按真实宽高比并排展示（``01=160, 02=265, 03=625, 04=500``）；
- 点击任意图片弹出 1:1 原始像素灯箱（支持 Fit / 1:1 切换与 ESC 关闭）；
- 交付图 / 原始图（raw）切换开关；
- 当多个 ``provider_id`` 共享同一 ``intent_id`` 时自动启用多引擎并排对比模式；
- 展示生图前 ``AutoRepairRecord`` 修复摘要、非阻塞 ``PixelObservation`` 徽章与批次相似簇警告；
- 全部动态文本经过安全 HTML 转义，防止 XSS，并对 Unicode Emoji 做单次幂等实体编码。
"""

from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
import html
import os
from pathlib import Path

from pushlab2.core.contracts import (
    AutoRepairRecord,
    CopyPushItem,
    CtaPresetsConfig,
    PixelObservation,
)
from pushlab2.core.emoji_utils import encode_emojis_to_html_entities_once
from pushlab2.delivery.pixel_qc import CANONICAL_SPEC_KEYS, SimilarityCluster, resolve_expected_sizes

_SPEC_LABELS: dict[str, str] = {
    "exact_160": "01 · 160 横条",
    "exact_265": "02 · 265 宽条",
    "exact_625": "03 · 625 主图",
    "exact_500": "04 · 500 横幅",
}


@dataclass(frozen=True)
class PreviewSetEntry:
    """预览页中单套（``intent_id × provider_id``）的渲染数据。"""

    intent_id: str
    batch_id: str
    set_index: int
    provider_id: str
    delivered_paths: Mapping[str, str | Path]
    category_id: str = ""
    language_code: str = ""
    style_id: str = ""
    pillar_label: str = ""
    headline: str = ""
    subheadline: str = ""
    cta_label: str = ""
    copy_pushes: Sequence[CopyPushItem] = ()
    raw_paths: Mapping[str, str | Path] = field(default_factory=dict)
    observations: Sequence[PixelObservation] = ()
    repairs: Sequence[AutoRepairRecord] = ()
    physical_ok: bool = True


def _esc(value: object) -> str:
    """安全 HTML 转义并对合法 Unicode Emoji 执行单次幂等实体编码。"""
    escaped = html.escape(str(value), quote=True)
    return encode_emojis_to_html_entities_once(escaped)


def _format_img_src(path_val: str | Path, *, base_dir: Path | None, embed_images: bool) -> str:
    path = Path(path_val)
    if embed_images and path.exists() and path.is_file():
        encoded = base64.b64encode(path.read_bytes()).decode("ascii")
        ext = path.suffix.lower().lstrip(".")
        mime = "image/jpeg" if ext in {"jpg", "jpeg"} else "image/png"
        return f"data:{mime};base64,{encoded}"
    if base_dir is not None:
        try:
            rel = os.path.relpath(path.resolve(), base_dir.resolve())
            return Path(rel).as_posix()
        except ValueError:
            pass
    return path.as_posix()


def _render_observation_badges(observations: Sequence[PixelObservation]) -> str:
    if not observations:
        return '<span class="badge badge-ok">无异常观察</span>'
    parts: list[str] = []
    for obs in observations:
        if obs.blocking and not obs.passed:
            cls = "badge-error"
            tag = "阻断"
        elif not obs.passed and obs.severity == "warn":
            cls = "badge-warn"
            tag = "非阻塞警告"
        elif not obs.passed:
            cls = "badge-info"
            tag = "非阻塞提示"
        else:
            cls = "badge-ok"
            tag = "通过"
        detail = f" ({obs.metric_value})" if obs.metric_value is not None else ""
        title_attr = _esc(f"{obs.spec_key} · {obs.check_id}: {obs.message} [{obs.threshold}]")
        parts.append(
            f'<span class="badge {cls}" title="{title_attr}">'
            f'{_esc(obs.spec_key)} · {_esc(obs.check_id)} · {tag}{_esc(detail)}'
            f"</span>"
        )
    return "".join(parts)


def _render_repairs_section(repairs: Sequence[AutoRepairRecord]) -> str:
    if not repairs:
        return ""
    rows = []
    for rep in repairs:
        rows.append(
            "<tr>"
            f"<td>R{int(rep.round_index)}</td>"
            f"<td>{_esc(rep.spec_key)}</td>"
            f"<td><code>{_esc(rep.rule_id)}</code></td>"
            f"<td>{_esc(rep.reason)}</td>"
            f"<td class=\"diff-cell\"><del>{_esc(rep.before_excerpt)}</del> → <ins>{_esc(rep.after_excerpt)}</ins></td>"
            "</tr>"
        )
    return (
        f'<details class="repairs-box"><summary>生图前 L1 自动修复记录（{len(repairs)} 条）</summary>'
        '<table class="mini-table"><thead><tr>'
        "<th>轮次</th><th>规格</th><th>规则</th><th>原因</th><th>前后摘要</th>"
        "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table></details>"
    )


def _render_copy_pushes(copy_pushes: Sequence[CopyPushItem]) -> str:
    if not copy_pushes:
        return ""
    items_html = []
    for item in copy_pushes:
        items_html.append(
            '<div class="push-row">'
            f'<span class="chan-pill">{_esc(item.channel)}</span>'
            f'<strong>{_esc(item.title)}</strong>'
            f'<span class="push-body">{_esc(item.body)}</span>'
            "</div>"
        )
    return f'<div class="push-list">{"".join(items_html)}</div>'


def _render_slot_figure(
    entry: PreviewSetEntry,
    spec_key: str,
    target_size: tuple[int, int],
    *,
    base_dir: Path | None,
    embed_images: bool,
) -> str:
    w, h = target_size
    label = _SPEC_LABELS.get(spec_key, spec_key)
    deliv_path = entry.delivered_paths.get(spec_key)
    raw_path = entry.raw_paths.get(spec_key)
    has_raw = raw_path is not None
    raw_attr = ""
    if raw_path is not None:
        raw_attr = f' data-raw-src="{_esc(_format_img_src(raw_path, base_dir=base_dir, embed_images=embed_images))}"'

    if deliv_path is None:
        return (
            f'<figure class="slot-card slot-missing" data-spec="{_esc(spec_key)}">'
            f'<figcaption>{_esc(label)} · {w}×{h}</figcaption>'
            f'<div class="slot-frame" style="aspect-ratio: {w} / {h};">'
            '<div class="missing-placeholder">缺失图像</div>'
            "</div></figure>"
        )

    deliv_src = _format_img_src(deliv_path, base_dir=base_dir, embed_images=embed_images)
    cap_tag = f'{label} · {w}×{h}' + (" · 含原始图" if has_raw else "")
    alt_text = f"{entry.intent_id} {entry.provider_id} {spec_key}"
    return (
        f'<figure class="slot-card" data-spec="{_esc(spec_key)}">'
        f'<figcaption>{_esc(cap_tag)}</figcaption>'
        f'<div class="slot-frame" style="aspect-ratio: {w} / {h};">'
        f'<img class="preview-img" loading="lazy" src="{_esc(deliv_src)}"'
        f' data-delivered-src="{_esc(deliv_src)}"{raw_attr}'
        f' data-label="{_esc(alt_text)} ({w}×{h})" data-target-w="{w}" data-target-h="{h}"'
        f' alt="{_esc(alt_text)}">'
        "</div></figure>"
    )


def _render_set_card(
    entry: PreviewSetEntry,
    targets: Mapping[str, tuple[int, int]],
    *,
    clustered_ids: set[str],
    base_dir: Path | None,
    embed_images: bool,
) -> str:
    is_clustered = (
        entry.intent_id in clustered_ids
        or f"{entry.intent_id}@{entry.provider_id}" in clustered_ids
    )
    card_classes = ["set-card"]
    if not entry.physical_ok:
        card_classes.append("set-blocked")
    if is_clustered:
        card_classes.append("set-clustered")

    slots_html = "".join(
        _render_slot_figure(entry, spec_key, targets[spec_key], base_dir=base_dir, embed_images=embed_images)
        for spec_key in CANONICAL_SPEC_KEYS
        if spec_key in targets
    )
    status_badge = (
        '<span class="badge badge-ok">物理校验通过</span>'
        if entry.physical_ok
        else '<span class="badge badge-error">物理校验阻断</span>'
    )
    cluster_badge = (
        '<span class="badge badge-warn">相似簇成员（非阻塞）</span>' if is_clustered else ""
    )

    meta_bits = [
        f"引擎: {entry.provider_id}",
        f"套号: #{entry.set_index:02d}",
    ]
    if entry.style_id:
        meta_bits.append(f"风格: {entry.style_id}")
    if entry.pillar_label:
        meta_bits.append(f"支柱: {entry.pillar_label}")
    if entry.language_code:
        meta_bits.append(f"语言: {entry.language_code}")

    return (
        f'<article class="{" ".join(card_classes)}" data-intent-id="{_esc(entry.intent_id)}"'
        f' data-provider-id="{_esc(entry.provider_id)}">'
        '<header class="card-head">'
        '<div class="card-title-row">'
        f'<h3>{_esc(entry.intent_id)} <span class="provider-chip">{_esc(entry.provider_id)}</span></h3>'
        f'<div class="status-group">{status_badge}{cluster_badge}</div>'
        "</div>"
        f'<div class="meta-line">{_esc(" · ".join(meta_bits))}</div>'
        f'<div class="copy-906">'
        f'<strong>{_esc(entry.headline)}</strong>'
        + (f' <span class="subhead">{_esc(entry.subheadline)}</span>' if entry.subheadline else "")
        + (f' <span class="cta-chip">{_esc(entry.cta_label)}</span>' if entry.cta_label else "")
        + "</div>"
        "</header>"
        f'<div class="slots-grid">{slots_html}</div>'
        f'<div class="obs-row">{_render_observation_badges(entry.observations)}</div>'
        f"{_render_copy_pushes(entry.copy_pushes)}"
        f"{_render_repairs_section(entry.repairs)}"
        "</article>"
    )


def _render_cluster_banner(clusters: Sequence[SimilarityCluster]) -> str:
    if not clusters:
        return ""
    items = []
    for cl in clusters:
        members = ", ".join(cl.member_ids)
        items.append(
            f'<li><strong>{_esc(cl.cluster_id)}</strong> [{_esc(cl.spec_key)} · {_esc(cl.reason)}] '
            f'成员: <code>{_esc(members)}</code> '
            f'(最小 pHash 距离={cl.min_phash_distance}, 最大直方图相似度={cl.max_hist_similarity:.3f})</li>'
        )
    return (
        '<section class="cluster-banner" role="alert">'
        f'<h2>批次主图相似簇告警（共 {len(clusters)} 簇 · 非阻塞）</h2>'
        f'<ul>{"".join(items)}</ul>'
        "</section>"
    )


def _render_comparison_view(
    grouped: Mapping[str, list[PreviewSetEntry]],
    targets: Mapping[str, tuple[int, int]],
    *,
    base_dir: Path | None,
    embed_images: bool,
) -> str:
    sections: list[str] = []
    for intent_id, entries in grouped.items():
        if len(entries) < 2:
            continue
        col_headers = "".join(
            f'<th>{_esc(e.provider_id)}</th>' for e in entries
        )
        rows = []
        for spec_key in CANONICAL_SPEC_KEYS:
            if spec_key not in targets:
                continue
            cells = "".join(
                f'<td>{_render_slot_figure(e, spec_key, targets[spec_key], base_dir=base_dir, embed_images=embed_images)}</td>'
                for e in entries
            )
            rows.append(f'<tr><th class="spec-row-label">{_esc(_SPEC_LABELS.get(spec_key, spec_key))}</th>{cells}</tr>')
        sections.append(
            f'<div class="compare-group" data-compare-intent="{_esc(intent_id)}">'
            f'<h3>{_esc(intent_id)} · 多引擎并排对比（{len(entries)} 个引擎）</h3>'
            '<div class="compare-scroll"><table class="compare-table">'
            f'<thead><tr><th>规格</th>{col_headers}</tr></thead>'
            f'<tbody>{"".join(rows)}</tbody>'
            "</table></div></div>"
        )
    return "".join(sections)


def render_preview_html(
    sets: Sequence[PreviewSetEntry],
    *,
    title: str = "PushLab v2 交付预览",
    batch_id: str = "",
    clusters: Sequence[SimilarityCluster] = (),
    cta_presets: CtaPresetsConfig | None = None,
    expected_sizes: Mapping[str, tuple[int, int]] | None = None,
    base_dir: Path | None = None,
    embed_images: bool = False,
) -> str:
    """渲染离线自包含的 1:1 真实宽高比预览 HTML 字符串。"""
    targets = resolve_expected_sizes(expected_sizes=expected_sizes, cta_presets=cta_presets)
    clustered_ids: set[str] = set()
    for cl in clusters:
        clustered_ids.update(cl.member_ids)

    grouped: OrderedDict[str, list[PreviewSetEntry]] = OrderedDict()
    providers: list[str] = []
    has_any_raw = False
    for entry in sets:
        grouped.setdefault(entry.intent_id, []).append(entry)
        if entry.provider_id not in providers:
            providers.append(entry.provider_id)
        if entry.raw_paths:
            has_any_raw = True

    has_multi_provider = any(len(entries) > 1 for entries in grouped.values())
    total_repairs = sum(len(entry.repairs) for entry in sets)
    blocked_count = sum(1 for entry in sets if not entry.physical_ok)

    cards_html = "".join(
        _render_set_card(
            entry,
            targets,
            clustered_ids=clustered_ids,
            base_dir=base_dir,
            embed_images=embed_images,
        )
        for entry in sets
    )
    compare_html = (
        _render_comparison_view(grouped, targets, base_dir=base_dir, embed_images=embed_images)
        if has_multi_provider
        else ""
    )

    compare_btn_html = (
        '<button type="button" class="tool-btn" id="btn-view-compare" aria-pressed="false">'
        "多引擎并排对比"
        "</button>"
        if has_multi_provider
        else ""
    )
    raw_btn_html = (
        '<button type="button" class="tool-btn" id="btn-toggle-raw" data-mode="delivered" aria-pressed="false">'
        "切换原始图（当前：交付图）"
        "</button>"
        if has_any_raw
        else '<button type="button" class="tool-btn" id="btn-toggle-raw" disabled>无原始图对照</button>'
    )

    summary_line = (
        f"批次: {batch_id or '-'} · 共 {len(sets)} 项 · 引擎: {', '.join(providers) or '-'} · "
        f"物理阻断: {blocked_count} · 相似簇: {len(clusters)} · L1 修复: {total_repairs}"
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{_esc(title)}</title>
<style>
  :root {{
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-alt: #0b1220;
    --border: #334155;
    --text: #f1f5f9;
    --muted: #94a3b8;
    --ok: #16a34a;
    --warn: #d97706;
    --err: #dc2626;
    --info: #2563eb;
    --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "Microsoft YaHei", sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.5;
  }}
  .topbar {{
    position: sticky;
    top: 0;
    z-index: 20;
    background: rgba(15, 23, 42, 0.94);
    border-bottom: 1px solid var(--border);
    padding: 14px 20px;
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
  }}
  .topbar h1 {{ margin: 0; font-size: 18px; }}
  .summary {{ font-size: 12px; color: var(--muted); }}
  .toolbar {{ display: flex; flex-wrap: wrap; gap: 8px; }}
  .tool-btn {{
    background: var(--panel);
    color: var(--text);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 12px;
    font-size: 13px;
    cursor: pointer;
  }}
  .tool-btn[aria-pressed="true"] {{
    background: var(--info);
    border-color: var(--accent);
  }}
  .tool-btn:disabled {{ opacity: 0.45; cursor: not-allowed; }}
  main {{ max-width: 1480px; margin: 0 auto; padding: 20px; }}
  .cluster-banner {{
    background: rgba(217, 119, 6, 0.14);
    border: 1px solid var(--warn);
    border-radius: 10px;
    padding: 12px 16px;
    margin-bottom: 18px;
  }}
  .cluster-banner h2 {{ margin: 0 0 8px 0; font-size: 15px; color: #fcd34d; }}
  .cluster-banner ul {{ margin: 0; padding-left: 18px; font-size: 13px; }}
  .set-card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 12px;
    padding: 16px;
    margin-bottom: 18px;
  }}
  .set-card.set-blocked {{ border-color: var(--err); }}
  .set-card.set-clustered {{ box-shadow: inset 0 0 0 1px rgba(245, 158, 11, 0.55); }}
  .card-title-row {{
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
  }}
  .card-title-row h3 {{ margin: 0; font-size: 16px; }}
  .provider-chip {{
    display: inline-block;
    font-size: 11px;
    background: #0ea5e9;
    color: #082f49;
    padding: 2px 8px;
    border-radius: 999px;
    vertical-align: middle;
    margin-left: 6px;
  }}
  .meta-line {{ font-size: 12px; color: var(--muted); margin-top: 4px; }}
  .copy-906 {{ margin-top: 8px; font-size: 14px; display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
  .subhead {{ color: #cbd5e1; font-size: 13px; }}
  .cta-chip {{
    background: #1d4ed8;
    color: #fff;
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 12px;
    font-weight: 600;
  }}
  .slots-grid {{
    display: grid;
    grid-template-columns: repeat(4, minmax(0, 1fr));
    gap: 12px;
    margin-top: 14px;
    align-items: start;
  }}
  @media (max-width: 1100px) {{
    .slots-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
  }}
  .slot-card {{ margin: 0; background: var(--panel-alt); border: 1px solid var(--border); border-radius: 8px; padding: 8px; }}
  .slot-card figcaption {{ font-size: 11px; color: var(--muted); margin-bottom: 6px; }}
  .slot-frame {{
    width: 100%;
    background: repeating-conic-gradient(#1f2937 0% 25%, #111827 0% 50%) 50% / 14px 14px;
    border-radius: 4px;
    overflow: hidden;
    display: flex;
    align-items: center;
    justify-content: center;
  }}
  .preview-img {{
    width: 100%;
    height: 100%;
    object-fit: contain;
    display: block;
    cursor: zoom-in;
  }}
  .missing-placeholder {{ font-size: 12px; color: #fca5a5; }}
  .obs-row {{ display: flex; flex-wrap: wrap; gap: 6px; margin-top: 12px; }}
  .badge {{
    display: inline-block;
    font-size: 11px;
    padding: 2px 8px;
    border-radius: 999px;
    border: 1px solid transparent;
  }}
  .badge-ok {{ background: rgba(22, 163, 74, 0.18); border-color: rgba(22, 163, 74, 0.45); color: #86efac; }}
  .badge-warn {{ background: rgba(217, 119, 6, 0.18); border-color: rgba(217, 119, 6, 0.55); color: #fcd34d; }}
  .badge-info {{ background: rgba(37, 99, 235, 0.18); border-color: rgba(37, 99, 235, 0.55); color: #93c5fd; }}
  .badge-error {{ background: rgba(220, 38, 38, 0.22); border-color: rgba(220, 38, 38, 0.65); color: #fca5a5; }}
  .push-list {{ margin-top: 10px; display: flex; flex-direction: column; gap: 4px; font-size: 12px; }}
  .push-row {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; background: rgba(15, 23, 42, 0.5); padding: 4px 8px; border-radius: 6px; }}
  .chan-pill {{ font-weight: 700; color: var(--accent); }}
  .push-body {{ color: #cbd5e1; }}
  .repairs-box {{ margin-top: 10px; font-size: 12px; }}
  .repairs-box summary {{ cursor: pointer; color: #cbd5e1; }}
  .mini-table, .compare-table {{ width: 100%; border-collapse: collapse; margin-top: 8px; }}
  .mini-table th, .mini-table td, .compare-table th, .compare-table td {{
    border: 1px solid var(--border);
    padding: 6px 8px;
    text-align: left;
    vertical-align: top;
  }}
  .diff-cell del {{ color: #fca5a5; }}
  .diff-cell ins {{ color: #86efac; text-decoration: none; }}
  .compare-group {{ background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 16px; margin-bottom: 18px; }}
  .compare-scroll {{ overflow-x: auto; }}
  .spec-row-label {{ width: 120px; font-size: 12px; color: var(--muted); }}
  .hidden {{ display: none !important; }}
  .lightbox {{
    position: fixed;
    inset: 0;
    z-index: 100;
    background: rgba(2, 6, 23, 0.92);
    display: flex;
    flex-direction: column;
    padding: 16px;
  }}
  .lightbox-bar {{ display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 10px; }}
  .lightbox-stage {{
    flex: 1;
    overflow: auto;
    display: flex;
    align-items: center;
    justify-content: center;
  }}
  .lightbox-stage img.fit-mode {{ max-width: 100%; max-height: 100%; width: auto; height: auto; }}
  .lightbox-stage img.actual-mode {{ max-width: none; max-height: none; width: auto; height: auto; }}
</style>
</head>
<body>
<header class="topbar">
  <div>
    <h1>{_esc(title)}</h1>
    <div class="summary">{_esc(summary_line)}</div>
  </div>
  <nav class="toolbar" aria-label="预览控制栏">
    <button type="button" class="tool-btn" id="btn-view-list" aria-pressed="true">按套浏览</button>
    {compare_btn_html}
    {raw_btn_html}
  </nav>
</header>
<main>
  {_render_cluster_banner(clusters)}
  <section id="view-list">{cards_html}</section>
  <section id="view-compare" class="hidden" data-multi-provider="{str(has_multi_provider).lower()}">{compare_html}</section>
</main>
<div id="lightbox" class="lightbox hidden" role="dialog" aria-modal="true" aria-label="1:1 图像放大预览">
  <div class="lightbox-bar">
    <div id="lightbox-caption"></div>
    <div class="toolbar">
      <button type="button" class="tool-btn" id="btn-lb-mode" data-mode="actual">切换适应窗口（当前 1:1）</button>
      <button type="button" class="tool-btn" id="btn-lb-close">关闭 (ESC)</button>
    </div>
  </div>
  <div class="lightbox-stage">
    <img id="lightbox-img" class="actual-mode" alt="">
  </div>
</div>
<script>
(() => {{
  const listView = document.getElementById("view-list");
  const compareView = document.getElementById("view-compare");
  const btnList = document.getElementById("btn-view-list");
  const btnCompare = document.getElementById("btn-view-compare");
  const btnRaw = document.getElementById("btn-toggle-raw");
  const lb = document.getElementById("lightbox");
  const lbImg = document.getElementById("lightbox-img");
  const lbCap = document.getElementById("lightbox-caption");
  const lbMode = document.getElementById("btn-lb-mode");
  const lbClose = document.getElementById("btn-lb-close");

  if (btnList && btnCompare && compareView) {{
    btnList.addEventListener("click", () => {{
      listView.classList.remove("hidden");
      compareView.classList.add("hidden");
      btnList.setAttribute("aria-pressed", "true");
      btnCompare.setAttribute("aria-pressed", "false");
    }});
    btnCompare.addEventListener("click", () => {{
      listView.classList.add("hidden");
      compareView.classList.remove("hidden");
      btnList.setAttribute("aria-pressed", "false");
      btnCompare.setAttribute("aria-pressed", "true");
    }});
  }}

  if (btnRaw && !btnRaw.disabled) {{
    btnRaw.addEventListener("click", () => {{
      const next = btnRaw.dataset.mode === "delivered" ? "raw" : "delivered";
      btnRaw.dataset.mode = next;
      btnRaw.setAttribute("aria-pressed", next === "raw" ? "true" : "false");
      btnRaw.textContent = next === "raw" ? "切换交付图（当前：原始图）" : "切换原始图（当前：交付图）";
      document.querySelectorAll("img.preview-img").forEach((img) => {{
        const target = next === "raw" ? img.dataset.rawSrc : img.dataset.deliveredSrc;
        if (target) img.src = target;
      }});
    }});
  }}

  const openLightbox = (img) => {{
    lbImg.src = img.src;
    lbImg.alt = img.alt || "";
    const tw = img.dataset.targetW || "";
    const th = img.dataset.targetH || "";
    lbCap.textContent = `${{img.dataset.label || ""}} · 1:1 (${{tw}}x${{th}})`;
    lbImg.className = "actual-mode";
    lbMode.dataset.mode = "actual";
    lbMode.textContent = "切换适应窗口（当前 1:1）";
    lb.classList.remove("hidden");
  }};

  const closeLightbox = () => lb.classList.add("hidden");

  document.addEventListener("click", (evt) => {{
    const img = evt.target.closest("img.preview-img");
    if (img) openLightbox(img);
  }});

  if (lbMode) {{
    lbMode.addEventListener("click", () => {{
      const isActual = lbMode.dataset.mode === "actual";
      lbMode.dataset.mode = isActual ? "fit" : "actual";
      lbImg.className = isActual ? "fit-mode" : "actual-mode";
      lbMode.textContent = isActual ? "切换 1:1 原始像素（当前适应）" : "切换适应窗口（当前 1:1）";
    }});
  }}
  if (lbClose) lbClose.addEventListener("click", closeLightbox);
  if (lb) lb.addEventListener("click", (e) => {{ if (e.target === lb) closeLightbox(); }});
  document.addEventListener("keydown", (e) => {{ if (e.key === "Escape") closeLightbox(); }});
}})();
</script>
</body>
</html>
"""


def write_preview_html(
    output_path: str | Path,
    sets: Sequence[PreviewSetEntry],
    *,
    title: str = "PushLab v2 交付预览",
    batch_id: str = "",
    clusters: Sequence[SimilarityCluster] = (),
    cta_presets: CtaPresetsConfig | None = None,
    expected_sizes: Mapping[str, tuple[int, int]] | None = None,
    base_dir: Path | None = None,
    embed_images: bool = False,
) -> Path:
    """生成并写入离线自包含的 ``preview.html`` 文件。"""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    resolved_base = base_dir if base_dir is not None else target.parent
    html_text = render_preview_html(
        sets,
        title=title,
        batch_id=batch_id,
        clusters=clusters,
        cta_presets=cta_presets,
        expected_sizes=expected_sizes,
        base_dir=resolved_base,
        embed_images=embed_images,
    )
    target.write_text(html_text, encoding="utf-8")
    return target
