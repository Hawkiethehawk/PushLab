"""Stage 5 交付模块（DP-6）单元测试：物理校验/D8、pHash 聚类、CTA 叠层、预览页、D9 Excel 与交付包。"""

from __future__ import annotations

import html
import json
from pathlib import Path
import re

import numpy as np
from openpyxl import load_workbook
from PIL import Image, ImageDraw

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    AutoRepairRecord,
    Copy906Spec,
    CopyPushItem,
    CreativeIntent,
    DeliveryBundle,
    DiversitySignature,
    DualWorldSpec,
    ExportManifest,
    PillarTrace,
    PixelObservation,
)
from pushlab2.delivery import (
    BundleItemInput,
    ButtonOverlayPostProcessor,
    OverlayConfig,
    PreviewSetEntry,
    compute_color_histogram,
    compute_phash,
    detect_batch_similarity_clusters,
    export_copy_excel,
    histogram_similarity,
    inspect_delivered_set,
    phash_distance,
    render_preview_html,
    verify_physical_integrity,
    wcag_contrast_ratio,
    write_delivery_bundle,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _make_textured_image(
    size: tuple[int, int],
    *,
    variant: int = 0,
    vertical_seam: bool = False,
    noisy_border: bool = False,
) -> Image.Image:
    w, h = size
    rng = np.random.default_rng(100 + variant)
    base = np.zeros((h, w, 3), dtype=np.uint8)
    y_grad = np.linspace(0, 1, h, dtype=np.float32)[:, None]
    x_grad = np.linspace(0, 1, w, dtype=np.float32)[None, :]

    if variant % 3 == 0:
        base[:, :, 0] = np.clip(40 + 180 * x_grad, 0, 255).astype(np.uint8)
        base[:, :, 1] = np.clip(80 + 120 * y_grad, 0, 255).astype(np.uint8)
        base[:, :, 2] = np.clip(180 - 90 * x_grad, 0, 255).astype(np.uint8)
    elif variant % 3 == 1:
        base[:, :, 0] = np.clip(220 - 150 * y_grad, 0, 255).astype(np.uint8)
        base[:, :, 1] = np.clip(50 + 180 * np.sin(x_grad * np.pi), 0, 255).astype(np.uint8)
        base[:, :, 2] = np.clip(30 + 190 * y_grad, 0, 255).astype(np.uint8)
    else:
        base[:, :, 0] = np.clip(30 + 200 * (x_grad * y_grad), 0, 255).astype(np.uint8)
        base[:, :, 1] = np.clip(200 - 160 * x_grad, 0, 255).astype(np.uint8)
        base[:, :, 2] = np.clip(120 + 110 * np.cos(y_grad * np.pi), 0, 255).astype(np.uint8)

    # 添加非重复几何结构使不同 variant 的 pHash 明显区分
    img = Image.fromarray(base, mode="RGB")
    draw = ImageDraw.Draw(img)
    if variant == 0:
        draw.rectangle((w // 10, h // 6, w // 2, h * 5 // 6), fill=(255, 215, 0))
        draw.ellipse((w * 3 // 5, h // 5, w * 9 // 10, h * 4 // 5), fill=(20, 40, 120))
    elif variant == 1:
        draw.polygon([(w // 2, h // 10), (w * 9 // 10, h * 9 // 10), (w // 10, h * 9 // 10)], fill=(10, 180, 90))
        draw.rectangle((w // 4, h // 4, w * 3 // 4, h // 2), fill=(255, 255, 255))
    elif variant == 2:
        for k in range(6):
            x0 = int(w * k / 6)
            color = (240, 40, 40) if k % 2 == 0 else (15, 15, 30)
            draw.rectangle((x0, 0, x0 + w // 12, h), fill=color)
    else:
        cx = int(rng.integers(w // 4, max(w // 4 + 1, w * 3 // 4)))
        draw.ellipse((cx - h // 3, h // 6, cx + h // 3, h * 5 // 6), fill=(255, 90, 200))
        draw.line((0, h, w, 0), fill=(255, 255, 255), width=max(3, h // 20))

    arr = np.asarray(img, dtype=np.uint8).copy()
    if vertical_seam:
        mid = w // 2
        arr[:, :mid, :] = np.array([10, 20, 30], dtype=np.uint8)
        arr[:, mid:, :] = np.array([245, 235, 210], dtype=np.uint8)
    if noisy_border:
        strip = max(4, int(round(h * 0.03)))
        checker = ((np.arange(w)[None, :] // 2 + np.arange(strip)[:, None] // 2) % 2) * 255
        arr[:strip, :, :] = checker[:, :, None].astype(np.uint8)

    return Image.fromarray(arr, mode="RGB")


def _write_canonical_set(
    folder: Path,
    *,
    tag: str,
    variant: int = 0,
) -> dict[str, Path]:
    folder.mkdir(parents=True, exist_ok=True)
    sizes = {
        "exact_160": (970, 160),
        "exact_265": (970, 265),
        "exact_625": (970, 625),
        "exact_500": (975, 500),
    }
    paths: dict[str, Path] = {}
    for spec_key, size in sizes.items():
        p = folder / f"{tag}_{spec_key}.png"
        _make_textured_image(size, variant=variant).save(p, format="PNG")
        paths[spec_key] = p
    return paths


def _make_intent(
    *,
    intent_id: str = "intent-01",
    batch_id: str = "batch-test-01",
    set_index: int = 1,
    category_id: str = "reward_demo",
    region_code: str = "US",
    language_code: str = "EN",
    headline: str = "Earn Coins Fast 💰",
    subheadline: str = "Daily bonus waiting 💵",
    cta_label: str = "CLAIM 🪙",
    notes: str = "",
    push_title: str = "Bonus Ready 💰",
    push_body: str = "Open now for cash rewards 💵 and lucky spins 🪙🎉!",
) -> CreativeIntent:
    return CreativeIntent(
        intent_id=intent_id,
        batch_id=batch_id,
        set_index=set_index,
        category_id=category_id,
        region_code=region_code,
        language_code=language_code,
        style_id="cel_anime",
        pillar_trace=PillarTrace(pillar_id="rewards", label="奖励激励", angle="日常签到领奖"),
        dual_world=DualWorldSpec(
            primary_world="bright cozy desk",
            setting_description="sunlit room",
            lighting_mood="warm morning",
            hero_subject="smartphone displaying reward chest",
        ),
        diversity_signature=DiversitySignature(
            style_id="cel_anime",
            pillar_id="rewards",
            scene_hash=f"scene-{set_index:02d}",
            cta_shape_id="pill",
            cta_material_id="polished_resin",
            palette_key="blue_gold",
            pose_profile="object_hero_solo",
        ),
        copy_906=Copy906Spec(
            headline=headline,
            subheadline=subheadline,
            cta_label=cta_label,
            language_code=language_code,
            notes=notes,
        ),
        copy_pushes=(
            CopyPushItem(
                channel="901",
                title=push_title,
                body=push_body,
                language_code=language_code,
                cta_hint="Claim 🪙",
            ),
            CopyPushItem(
                channel="902",
                title="Evening Drop ✨",
                body="Extra coins unlocked 💵",
                language_code=language_code,
            ),
            CopyPushItem(
                channel="903",
                title="Final Call 🔥",
                body="Collect your reward 💰",
                language_code=language_code,
            ),
        ),
        cta_shape_id="pill",
        cta_material_id="polished_resin",
        cta_bg_hex="#1E40AF",
        cta_text_hex="#FFFFFF",
    ).with_fingerprint()


def test_physical_integrity_hard_blocks_and_d8_non_blocking_observations(tmp_path: Path) -> None:
    # 1. 文件缺失 -> 硬阻断
    missing_res = verify_physical_integrity(tmp_path / "nope.png", (970, 160), spec_key="exact_160")
    assert missing_res.ok is False
    assert any(o.blocking and not o.passed and o.check_id == "file_exists" for o in missing_res.observations)

    # 2. 损坏/空文件 -> 硬阻断
    corrupt = tmp_path / "corrupt.png"
    corrupt.write_bytes(b"not-a-valid-png-stream")
    corrupt_res = verify_physical_integrity(corrupt, (970, 160), spec_key="exact_160")
    assert corrupt_res.ok is False
    assert any(o.blocking and not o.passed and o.check_id == "image_decodable" for o in corrupt_res.observations)

    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    empty_res = verify_physical_integrity(empty, (970, 160), spec_key="exact_160")
    assert empty_res.ok is False
    assert any(o.blocking and not o.passed and o.check_id == "image_decodable" for o in empty_res.observations)

    # 3. 尺寸不匹配 -> 硬阻断
    wrong_size = tmp_path / "wrong.png"
    _make_textured_image((960, 160), variant=0).save(wrong_size, format="PNG")
    wrong_res = verify_physical_integrity(wrong_size, (970, 160), spec_key="exact_160")
    assert wrong_res.ok is False
    assert any(o.blocking and not o.passed and o.check_id == "exact_dimensions" for o in wrong_res.observations)

    # 4. 正确尺寸但触发软预算、接缝、贴边告警 -> 必须全部 blocking=False 且 ok=True (D8)
    warn_img = tmp_path / "warn_160.png"
    _make_textured_image((970, 160), vertical_seam=True, noisy_border=True).save(warn_img, format="PNG")
    warn_res = verify_physical_integrity(
        warn_img,
        (970, 160),
        spec_key="exact_160",
        soft_max_bytes=16,  # 强制触发体积软预算超标
    )
    assert warn_res.ok is True
    assert not any(o.blocking for o in warn_res.observations)
    obs_by_id = {o.check_id: o for o in warn_res.observations}
    assert obs_by_id["file_size_soft_budget"].passed is False
    assert obs_by_id["file_size_soft_budget"].blocking is False
    assert obs_by_id["vertical_seam_hint"].passed is False
    assert obs_by_id["vertical_seam_hint"].blocking is False
    assert obs_by_id["edge_proximity"].passed is False
    assert obs_by_id["edge_proximity"].blocking is False

    # 5. inspect_delivered_set: 4 规格齐全通过，缺 1 规格硬阻断
    spec_paths = _write_canonical_set(tmp_path / "full_set", tag="ok", variant=1)
    insp_ok = inspect_delivered_set(spec_paths, soft_max_bytes=16)
    assert insp_ok.physical_ok is True
    assert not any(o.blocking and not o.passed for o in insp_ok.observations)

    incomplete = dict(spec_paths)
    del incomplete["exact_500"]
    insp_miss = inspect_delivered_set(incomplete)
    assert insp_miss.physical_ok is False
    assert any(o.blocking and not o.passed and o.spec_key == "exact_500" for o in insp_miss.observations)


def test_phash_and_batch_similarity_clusters_detect_clones_only(tmp_path: Path) -> None:
    master_a = tmp_path / "a.png"
    master_a_clone = tmp_path / "a_clone.png"
    master_b = tmp_path / "b.png"

    img_a = _make_textured_image((970, 625), variant=0)
    img_a.save(master_a, format="PNG")
    # 轻微亮度/像素扰动的克隆图
    arr_clone = np.clip(np.asarray(img_a, dtype=np.int16) + 3, 0, 255).astype(np.uint8)
    Image.fromarray(arr_clone, mode="RGB").save(master_a_clone, format="PNG")
    _make_textured_image((970, 625), variant=2).save(master_b, format="PNG")

    ha = compute_phash(master_a)
    hc = compute_phash(master_a_clone)
    hb = compute_phash(master_b)
    assert phash_distance(ha, hc) <= 4
    assert phash_distance(ha, hb) > 10

    sim_same = histogram_similarity(compute_color_histogram(master_a), compute_color_histogram(master_a))
    assert 0.999 <= sim_same <= 1.001

    clusters, obs = detect_batch_similarity_clusters(
        {"intent-a": master_a, "intent-a-clone": master_a_clone, "intent-b": master_b},
        max_phash_distance=6,
        min_hist_similarity=0.95,
    )
    assert len(clusters) == 1
    assert set(clusters[0].member_ids) == {"intent-a", "intent-a-clone"}
    assert len(obs) == 1
    assert obs[0].blocking is False
    assert obs[0].check_id == "batch_similarity_cluster"


def test_overlay_cta_default_off_and_renders_exact_size_when_enabled(tmp_path: Path) -> None:
    presets = ConfigLoader(CONFIG_DIR).load_cta_presets()
    src = tmp_path / "narrow_160.png"
    out_off = tmp_path / "out_off.png"
    _make_textured_image((970, 160), variant=1).save(src, format="PNG")

    # 默认关闭：像素完全不变
    proc_default = ButtonOverlayPostProcessor(cta_presets=presets)
    assert proc_default.config.enabled is False
    assert proc_default.should_apply("seedream55", "exact_160") is False
    res_off = proc_default.process_file(
        src, out_off, provider_id="seedream55", spec_key="exact_160", cta_label="OPEN"
    )
    assert res_off.applied is False
    assert out_off.read_bytes() == src.read_bytes()

    # 显式按引擎启用：仅对目标引擎与 narrow 规格生效，严格保持尺寸且确实改动右侧按钮区
    proc_on = ButtonOverlayPostProcessor(
        OverlayConfig(
            enabled=False,
            provider_overrides={"codex_native": True},
            enabled_specs=("exact_160", "exact_265"),
            shape_id="angled_badge",
            material_id="polished_resin",
        ),
        cta_presets=presets,
    )
    assert proc_on.should_apply("seedream55", "exact_160") is False
    assert proc_on.should_apply("codex_native", "exact_625") is False
    assert proc_on.should_apply("codex_native", "exact_160") is True

    out_on = tmp_path / "out_on.png"
    res_on = proc_on.process_file(
        src,
        out_on,
        provider_id="codex_native",
        spec_key="exact_160",
        cta_label="PLAY NOW",
        bg_hex="#1E40AF",
        text_hex="#1E40AF",  # 故意传入低对比度文字色，验证自动回退高对比度色
    )
    assert res_on.applied is True
    assert res_on.button_box is not None
    x0, y0, x1, y1 = res_on.button_box
    assert 0 <= x0 < x1 <= 970
    assert 0 <= y0 < y1 <= 160
    assert wcag_contrast_ratio((30, 64, 175), (255, 255, 255)) >= presets.min_white_text_contrast

    with Image.open(src) as a, Image.open(out_on) as b:
        assert b.size == (970, 160)
        diff = np.abs(np.asarray(a, dtype=np.int16) - np.asarray(b, dtype=np.int16))
        assert diff[:, x0:x1, :].mean() > 5.0

    # 覆盖全部 CTA 形状与材质均能稳定渲染精确尺寸
    with Image.open(src) as base_img:
        for shape in ("pill", "jelly_block", "beveled_3d_key", "neon_outline_tag"):
            for mat in ("matte_lacquer", "brushed_metal", "neon_glass", "warm_glaze"):
                rendered, _ = proc_on.render_on_image(
                    base_img,
                    cta_label="GO!",
                    spec_key="exact_160",
                    shape_id=shape,
                    material_id=mat,
                )
                assert rendered.size == (970, 160)


def test_preview_html_multi_provider_lightbox_and_xss_safety(tmp_path: Path) -> None:
    set_a = _write_canonical_set(tmp_path / "p1", tag="p1", variant=0)
    raw_a = _write_canonical_set(tmp_path / "raw1", tag="r1", variant=1)
    set_b = _write_canonical_set(tmp_path / "p2", tag="p2", variant=2)

    xss_payload = '<script>alert("xss")</script>'
    entries = [
        PreviewSetEntry(
            intent_id="intent-01",
            batch_id="batch-cmp",
            set_index=1,
            provider_id="seedream55",
            category_id="reward_demo",
            language_code="EN",
            headline=f"Safe? {xss_payload} 💰",
            cta_label="CLAIM 🪙",
            delivered_paths=set_a,
            raw_paths=raw_a,
            observations=(
                PixelObservation(
                    spec_key="exact_625",
                    check_id="edge_proximity",
                    passed=False,
                    severity="warn",
                    blocking=False,
                    metric_value=3.1,
                    threshold="<=2.6",
                    message=f"edge check {xss_payload}",
                ),
            ),
            repairs=(
                AutoRepairRecord(
                    round_index=1,
                    spec_key="exact_160",
                    rule_id="len_trim",
                    before_excerpt=xss_payload,
                    after_excerpt="trimmed ok",
                    reason="test repair",
                ),
            ),
        ),
        PreviewSetEntry(
            intent_id="intent-01",
            batch_id="batch-cmp",
            set_index=1,
            provider_id="codex_native",
            category_id="reward_demo",
            language_code="EN",
            headline="Compare Engine B ✨",
            cta_label="OPEN",
            delivered_paths=set_b,
        ),
    ]

    clusters, _ = detect_batch_similarity_clusters({"intent-01@seedream55": set_a["exact_625"], "intent-01@codex_native": set_a["exact_625"]})
    html_out = render_preview_html(
        entries,
        title=f"Preview {xss_payload}",
        batch_id="batch-cmp",
        clusters=clusters,
        base_dir=tmp_path,
    )
    # 真实宽高比、灯箱、raw 切换、多引擎并排对比
    assert "aspect-ratio: 970 / 160;" in html_out
    assert "aspect-ratio: 970 / 265;" in html_out
    assert "aspect-ratio: 970 / 625;" in html_out
    assert "aspect-ratio: 975 / 500;" in html_out
    assert 'id="lightbox"' in html_out
    assert 'id="btn-toggle-raw"' in html_out
    assert 'data-raw-src=' in html_out
    assert 'data-multi-provider="true"' in html_out
    assert 'id="btn-view-compare"' in html_out
    assert "codex_native" in html_out and "seedream55" in html_out
    assert "len_trim" in html_out
    assert "相似簇告警" in html_out
    # XSS 防护与 D9 单次 Emoji 编码
    assert '<script>alert("xss")</script>' not in html_out
    assert "&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;" in html_out
    assert "&#128176;" in html_out
    assert "&amp;#" not in html_out


def test_excel_exporter_d9_single_pass_emojis_and_no_legacy_channels(tmp_path: Path) -> None:
    intent = _make_intent(
        headline="Jackpot 💰 Already &#128176;",
        subheadline="Cash Drop 💵",
        cta_label="WIN 🪙",
        push_title="Reward 💰",
        push_body="Grab 💵 and &#129689; today 🎉",
    )
    out_xlsx = tmp_path / "文案库.xlsx"
    export_copy_excel([intent], out_xlsx, batch_id="batch-d9")
    assert out_xlsx.exists()

    wb = load_workbook(out_xlsx, data_only=True)
    assert set(wb.sheetnames) == {"901-903_推送文案", "906_创意素材", "汇总"}

    all_values: list[str] = []
    for name in wb.sheetnames:
        ws = wb[name]
        for row in ws.iter_rows(values_only=True):
            for val in row:
                if val is not None:
                    text = str(val)
                    all_values.append(text)
                    assert "&amp;#" not in text, f"检测到双重转义: {text}"
                    assert not re.search(r"(?<!\d)9(20|50)(?!\d)", text), f"检测到禁用历史频道: {text}"

    joined = "\n".join(all_values)
    # 全部现金/金币 Emoji 单次编码且可无损还原
    assert "&#128176;" in joined  # 💰
    assert "&#128181;" in joined  # 💵
    assert "&#129689;" in joined  # 🪙
    assert "&#127881;" in joined  # 🎉
    assert "💰" in html.unescape(joined)
    assert "💵" in html.unescape(joined)
    assert "🪙" in html.unescape(joined)


def test_write_delivery_bundle_non_overwriting_and_contract_valid(tmp_path: Path) -> None:
    output_root = tmp_path / "bundles"
    src_1 = _write_canonical_set(tmp_path / "src1", tag="s1", variant=0)
    src_2 = _write_canonical_set(tmp_path / "src2", tag="s2", variant=2)

    items = [
        BundleItemInput(intent=_make_intent(intent_id="i-01", set_index=1), provider_id="seedream55", spec_paths=src_1),
        BundleItemInput(intent=_make_intent(intent_id="i-02", set_index=2), provider_id="seedream55", spec_paths=src_2),
    ]

    bundle1 = write_delivery_bundle(
        items,
        output_root=output_root,
        batch_id="batch-b1",
        prefix="MyApp",
        folder_name="MyApp_EN_b1",
    )
    dir1 = Path(bundle1.manifest.export_dir)
    assert dir1.name == "MyApp_EN_b1"
    assert len(bundle1.sets) == 2
    assert all(s.all_blocking_ok for s in bundle1.sets)

    # 验证精确扁平命名与 01..04 顺序（01=160, 02=265, 03=625, 04=500）
    expected_specs = [
        ("01", (970, 160)),
        ("02", (970, 265)),
        ("03", (970, 625)),
        ("04", (975, 500)),
    ]
    for idx in (1, 2):
        for code, size in expected_specs:
            p = dir1 / f"MyApp-EN-{idx:02d}-{code}.png"
            assert p.exists(), f"缺少扁平文件: {p.name}"
            with Image.open(p) as im:
                assert im.size == size

    # 验证核心交付件与严格契约反序列化
    assert (dir1 / "preview.html").exists()
    assert (dir1 / "文案库.xlsx").exists()
    manifest_text = (dir1 / "export_manifest.json").read_text(encoding="utf-8")
    bundle_text = (dir1 / "delivery_bundle.json").read_text(encoding="utf-8")
    parsed_manifest = ExportManifest.model_validate_json(manifest_text)
    parsed_bundle = DeliveryBundle.model_validate_json(bundle_text)
    assert parsed_manifest.manifest_hash
    assert parsed_bundle.batch_id == "batch-b1"
    assert json.loads(manifest_text)["format_list"][:4] == [
        "exact_160",
        "exact_265",
        "exact_625",
        "exact_500",
    ]

    # 第二次写入同名文件夹 -> 必须自动版本化，绝不覆盖首次交付
    bundle2 = write_delivery_bundle(
        items,
        output_root=output_root,
        batch_id="batch-b1",
        prefix="MyApp",
        folder_name="MyApp_EN_b1",
        overlay_processor=ButtonOverlayPostProcessor(OverlayConfig(enabled=True)),
    )
    dir2 = Path(bundle2.manifest.export_dir)
    assert dir2 != dir1
    assert dir2.name == "MyApp_EN_b1_v2"
    assert (dir1 / "export_manifest.json").exists()
    assert (dir2 / "raw" / "MyApp-EN-01-01.png").exists()
    assert "data-raw-src=" in (dir2 / "preview.html").read_text(encoding="utf-8")

    # 多引擎共享同 (language_code, set_index) 时不相互覆盖，并自动生成多引擎对比页
    multi_items = [
        BundleItemInput(intent=_make_intent(intent_id="i-cmp", set_index=1), provider_id="seedream55", spec_paths=src_1),
        BundleItemInput(intent=_make_intent(intent_id="i-cmp", set_index=1), provider_id="codex_native", spec_paths=src_2),
    ]
    multi_bundle = write_delivery_bundle(
        multi_items,
        output_root=output_root,
        batch_id="batch-multi",
        prefix="MyApp",
        folder_name="MyApp_MULTI",
    )
    dir_m = Path(multi_bundle.manifest.export_dir)
    assert multi_bundle.provider_id == "multi"
    assert (dir_m / "MyApp_seedream55-EN-01-01.png").exists()
    assert (dir_m / "MyApp_codex_native-EN-01-01.png").exists()
    assert 'data-multi-provider="true"' in (dir_m / "preview.html").read_text(encoding="utf-8")
