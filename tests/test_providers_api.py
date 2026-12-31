"""Wave 1 DP-4 单元测试：供应商协议、账本、几何收口、Prompt 槽位编译与 480 套/1920 条离线探针。"""

from __future__ import annotations

import base64
from io import BytesIO
import json
from pathlib import Path
from typing import Any

import httpx
from PIL import Image
import pytest

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    CategorySpec,
    Copy906Spec,
    CreativeIntent,
    DiversitySignature,
    DualWorldSpec,
    PillarTrace,
    ProviderConfigSpec,
    ReferencePoolSnapshot,
    ValuePillarSpec,
)
from pushlab2.core.errors import UncertainDispatchError, ValidationBlockedError
from pushlab2.core.http_client import HttpClient
from pushlab2.core.vault import Vault
from pushlab2.providers.base import (
    TARGET_SIZES,
    ImageProviderPlugin,
    verify_upstream_binding,
)
from pushlab2.providers.geometry.exact_ratio import finalize_exact_ratio
from pushlab2.providers.geometry.safe_band import clamp_centering_y, extract_safe_band
from pushlab2.providers.ledger import DispatchLedger, LedgerStatus
from pushlab2.providers.plugins.gpt_image_26 import GptImage26Plugin
from pushlab2.providers.plugins.nano_banana_3 import NanoBanana3Plugin
from pushlab2.providers.plugins.seedream55 import Seedream55Plugin
from pushlab2.providers.prompt_slots import (
    PromptAutoRepair,
    _CompiledSlot,
    _SlotDraft,
    compile_prompt_set,
    render_prompt_set,
)
from pushlab2.providers.registry import ProviderRegistry
from pushlab2.storage.db import DatabaseManager
from pushlab2.storage.repos import CreativeBatchRepo, CreativeIntentRepo, DispatchLedgerRepo

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _make_png_bytes(width: int, height: int, color: tuple[int, int, int] = (40, 120, 210)) -> bytes:
    img = Image.new("RGB", (width, height), color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _b64_png(width: int, height: int, color: tuple[int, int, int] = (60, 140, 200)) -> str:
    return base64.b64encode(_make_png_bytes(width, height, color)).decode("ascii")


def _make_intent_and_snapshot(
    *,
    category_id: str = "wallpaper",
    language_code: str = "EN",
    region_code: str = "US",
    set_index: int = 1,
    style_id: str = "modern_flat",
    headline: str = "Fresh 4K Glow ✨",
    cta_label: str = "Apply",
    inspiration_run_id: str | None = "insp_run_001",
    snapshot_fingerprint: str | None = None,
    master_reference_paths: tuple[str, ...] = (),
    hero_subject: str = "sleek flagship smartphone glowing in twilight",
    setting_description: str = "clean soft studio desk",
    color_palette: tuple[str, ...] = ("#0F172A", "#38BDF8", "#F8FAFC"),
    secondary_filler: str = "",
) -> tuple[CreativeIntent, ReferencePoolSnapshot, CreativeIntent]:
    snapshot = ReferencePoolSnapshot(
        snapshot_id=f"snap_{category_id}_{language_code}_{set_index}",
        pool_id=f"pool_{category_id}",
        category_id=category_id,
        region_code=region_code,
        language_code=language_code,
        apps=(),
        master_reference_paths=master_reference_paths,
    ).with_hash()
    snap_fp = snapshot.fingerprint

    bound_fp = snap_fp if snapshot_fingerprint is None else snapshot_fingerprint
    props: tuple[str, ...] = (
        ("soft bokeh glow", "clean rounded bevels", secondary_filler)
        if secondary_filler
        else ("soft bokeh glow", "clean rounded bevels")
    )
    wallpaper_dw: dict[str, Any] | None = (
        {
            "mode": "high_contrast_screen_vs_ambient",
            "inside_screen_desc": "4K neon twilight skyline artwork inside the flagship smartphone screen",
            "outside_ambient_desc": "muted charcoal ambient desk backdrop outside the frame",
            "contrast_directive": "Keep crisp screen glow separated from the muted ambient backdrop.",
        }
        if category_id == "wallpaper"
        else None
    )

    intent = CreativeIntent(
        intent_id=f"intent_{category_id}_{language_code}_{set_index}",
        batch_id=f"batch_{category_id}_{language_code}",
        set_index=set_index,
        category_id=category_id,
        region_code=region_code,
        language_code=language_code,
        style_id=style_id,
        pillar_trace=PillarTrace(
            pillar_id="fresh_drop",
            label="Fresh Drop",
            angle="instant visual refresh",
        ),
        dual_world=DualWorldSpec(
            primary_world=hero_subject,
            contrast_world="muted ambient backdrop" if category_id == "wallpaper" else "",
            setting_description=setting_description,
            lighting_mood="crisp balanced studio rim light",
            color_palette=color_palette,
            hero_subject=hero_subject,
            supporting_props=props,
        ),
        diversity_signature=DiversitySignature(
            style_id=style_id,
            pillar_id="fresh_drop",
            scene_hash=f"scene_{set_index}",
            cta_shape_id="pill",
            cta_material_id="polished_resin",
            palette_key="cool_blue",
            pose_profile="object_hero_solo",
        ),
        copy_906=Copy906Spec(
            headline=headline,
            cta_label=cta_label,
            language_code=language_code,
        ),
        cta_shape_id="pill",
        cta_material_id="polished_resin",
        cta_bg_hex="#1D4ED8",
        cta_text_hex="#FFFFFF",
        inspiration_run_id=inspiration_run_id or "",
        snapshot_id=snapshot.snapshot_id,
        snapshot_fingerprint=bound_fp,
        visual_cue=hero_subject,
        color_cue=", ".join(color_palette),
        hook_cue="instant visual refresh",
        wallpaper_dual_world=wallpaper_dw,
    ).with_fingerprint()
    return intent, snapshot, intent


def _make_ledger_and_db(tmp_path: Path, core_intent: CreativeIntent) -> tuple[DatabaseManager, DispatchLedger]:
    from pushlab2.core.contracts import BatchPlan

    db = DatabaseManager(tmp_path / "test.sqlite3")
    db.initialize()
    batch_repo = CreativeBatchRepo(db)
    batch_repo.create(
        BatchPlan(
            batch_id=core_intent.batch_id,
            run_id="run_test_001",
            category_id=core_intent.category_id,
            region_code=core_intent.region_code,
            language_code=core_intent.language_code,
            provider_id="seedream55",
            set_count=1,
            max_calls_per_set=4,
            estimated_total_calls=4,
        )
    )
    CreativeIntentRepo(db).save(core_intent)
    ledger = DispatchLedger(DispatchLedgerRepo(db), max_calls_per_set=4)
    return db, ledger


def _make_vault(tmp_path: Path) -> Vault:
    vault = Vault(tmp_path / "vault.enc", master_key=b"\x11" * 32)
    vault.set("seedream55.base_url", "https://mock-ark.example.com/api/v3")
    vault.set("seedream55.api_key", "synthetic-mock-seedream-key")
    vault.set("gpt_image_26.base_url", "https://mock-gpt.example.com/v1")
    vault.set("gpt_image_26.api_key", "sk-mock-gpt-key")
    vault.set("nano_banana_3.base_url", "https://mock-nano.example.com/v1")
    vault.set("nano_banana_3.api_key", "sk-mock-nano-key")
    return vault


# ---------------------------------------------------------------------------
# 1. 上游血缘强校验
# ---------------------------------------------------------------------------


def test_upstream_binding_rejects_missing_and_mismatched() -> None:
    intent, snapshot, _ = _make_intent_and_snapshot()
    run_id, fp = verify_upstream_binding(intent, snapshot)
    assert run_id == "insp_run_001"
    assert fp == snapshot.fingerprint

    # 缺失 inspiration_run_id
    intent_no_run, _, _ = _make_intent_and_snapshot(inspiration_run_id="")
    with pytest.raises(ValidationBlockedError, match="inspiration_run_id"):
        verify_upstream_binding(intent_no_run, snapshot)

    # 快照指纹不匹配
    intent_bad_fp, _, _ = _make_intent_and_snapshot(snapshot_fingerprint="deadbeef" * 8)
    with pytest.raises(ValidationBlockedError, match="snapshot_fingerprint"):
        verify_upstream_binding(intent_bad_fp, snapshot)

    # 缺少上游血缘字段的原生 CreativeIntent 被硬阻断
    bare_intent, _, _ = _make_intent_and_snapshot(inspiration_run_id="", snapshot_fingerprint="")
    with pytest.raises(ValidationBlockedError):
        verify_upstream_binding(bare_intent, snapshot)


# ---------------------------------------------------------------------------
# 2. DispatchLedger 防重放与 <= 4 POST 上限
# ---------------------------------------------------------------------------


def test_dispatch_ledger_anti_replay_and_cap(tmp_path: Path) -> None:
    _, _, core_intent = _make_intent_and_snapshot()
    db, ledger = _make_ledger_and_db(tmp_path, core_intent)
    try:
        run_id = "run_test_001"
        assert ledger.get_status(run_id, core_intent.intent_id, "exact_625") == LedgerStatus.PLANNED

        lid1 = ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_625", provider_id="seedream55")
        ledger.mark_submitted(lid1)
        ledger.mark_succeeded(lid1, remote_request_id="req_1")
        assert ledger.get_status(run_id, core_intent.intent_id, "exact_625") == LedgerStatus.SUCCEEDED

        # 严禁重放已离开 PLANNED 的槽位
        with pytest.raises(ValidationBlockedError, match="防重放"):
            ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_625", provider_id="seedream55")

        # 槽位 2/3/4
        lid2 = ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_500", provider_id="seedream55")
        ledger.mark_failed(lid2, error_message="bad request", http_status=400)
        assert ledger.get_status(run_id, core_intent.intent_id, "exact_500") == LedgerStatus.FAILED
        with pytest.raises(ValidationBlockedError, match="防重放"):
            ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_500", provider_id="seedream55")

        lid3 = ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_265", provider_id="seedream55")
        ledger.mark_unknown(lid3, error_message="read timeout")
        assert ledger.get_status(run_id, core_intent.intent_id, "exact_265") == LedgerStatus.UNKNOWN
        with pytest.raises(ValidationBlockedError, match="防重放"):
            ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_265", provider_id="seedream55")

        ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="exact_160", provider_id="seedream55")

        # 第 5 次调用触发 <= 4 上限阻断
        with pytest.raises(ValidationBlockedError, match="限额"):
            ledger.reserve(run_id=run_id, intent_id=core_intent.intent_id, spec_key="extra_slot", provider_id="seedream55")
    finally:
        db.close_all()


# ---------------------------------------------------------------------------
# 3. 几何收口像素级测试
# ---------------------------------------------------------------------------


def test_exact_ratio_geometry_zero_crop_and_padding(tmp_path: Path) -> None:
    cases = [
        ("exact_625", (1940, 1250), (970, 625)),
        ("exact_500", (1950, 1000), (975, 500)),
        ("exact_265", (1940, 530), (970, 265)),
        ("exact_160", (2910, 480), (970, 160)),
    ]
    for spec_key, raw_size, target_size in cases:
        raw_bytes = _make_png_bytes(*raw_size)
        out_path = tmp_path / f"{spec_key}.png"
        result = finalize_exact_ratio(raw_bytes, target_size, spec_key=spec_key, output_path=out_path)
        assert result.padding is False
        assert result.crop_applied is False
        assert result.aspect_drift_pct <= 2.5
        assert out_path.exists()
        with Image.open(out_path) as img:
            assert img.size == target_size

    # 比例偏差超过 2.5% 默认给出非阻塞 warn 观察
    bad_bytes = _make_png_bytes(1024, 1024)
    drifted = finalize_exact_ratio(bad_bytes, (970, 160), spec_key="exact_160")
    drift_obs = next(o for o in drifted.observations if o.check_id == "aspect_drift")
    assert drift_obs.passed is False
    assert drift_obs.blocking is False


def test_safe_band_geometry_zero_distortion_and_clamped_centering(tmp_path: Path) -> None:
    assert clamp_centering_y(0.10) == 0.45
    assert clamp_centering_y(0.95) == 0.50
    assert clamp_centering_y(0.47) == 0.47

    cases = [
        ("exact_625", (1536, 1024), (970, 625), 0.12),
        ("exact_500", (1536, 1024), (975, 500), 0.90),
        ("exact_265", (1920, 832), (970, 265), 0.47),
        ("exact_160", (1920, 832), (970, 160), 0.88),
        ("exact_160", (2172, 724), (970, 160), 0.20),
    ]
    for idx, (spec_key, raw_size, target_size, requested_cy) in enumerate(cases):
        raw_bytes = _make_png_bytes(*raw_size, color=(20, 90, 160))
        out_path = tmp_path / f"sb_{idx}_{spec_key}.png"
        extracted = extract_safe_band(
            raw_bytes,
            target_size,
            spec_key=spec_key,
            centering_y=requested_cy,
            protect_top_y_ratio=0.30 if spec_key == "exact_160" else None,
            output_path=out_path,
        )
        assert extracted.distortion_pct == 0.0
        assert extracted.padding is False
        assert 0.45 <= extracted.centering_y <= 0.50
        assert 0.0 <= extracted.crop_fraction < 1.0
        assert extracted.raw_aspect_ratio == pytest.approx(raw_size[0] / raw_size[1], rel=1e-3)
        with Image.open(out_path) as img:
            assert img.size == target_size


# ---------------------------------------------------------------------------
# 4. 三大 API 插件 Mock HTTP 与 Registry 测试
# ---------------------------------------------------------------------------


def test_seedream55_two_hop_parallel_and_timeout_no_retry(tmp_path: Path) -> None:
    loader = ConfigLoader(CONFIG_DIR)
    cfg = loader.get_provider("seedream55")
    vault = _make_vault(tmp_path)
    cta = loader.load_cta_presets()
    style = loader.load_styles().styles[0]

    ref_file = tmp_path / "ref_master.png"
    ref_file.write_bytes(_make_png_bytes(512, 512))
    intent, snapshot, core_intent = _make_intent_and_snapshot(master_reference_paths=(str(ref_file),))
    db, ledger = _make_ledger_and_db(tmp_path, core_intent)

    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "body": body})
        w, h = (int(x) for x in body["size"].split("x"))
        return httpx.Response(200, json={"id": f"sr_{w}x{h}", "data": [{"b64_json": _b64_png(w, h)}]})

    http_client = HttpClient(transport=httpx.MockTransport(handler))
    plugin = Seedream55Plugin(cfg, http_client=http_client, vault=vault)
    assert isinstance(plugin, ImageProviderPlugin)
    assert plugin.health_check().healthy is True

    try:
        prompt_set = plugin.render_prompts(intent, snapshot, style_spec=style, cta_presets=cta)
        raw_results = plugin.execute_set(
            prompt_set,
            run_id="run_test_001",
            output_dir=tmp_path / "out",
            ledger=ledger,
            snapshot=snapshot,
        )
        assert len(raw_results) == 4
        assert len(captured) == 4
        # 默认不向 Hop 1 传入 snapshot 中的原始商店图（防止 Seedream 复制商店宣传字），Hop 2 仅挂 625 母图
        assert captured[0]["body"]["size"] == "1940x1250"
        assert "image" not in captured[0]["body"]
        for req in captured[1:]:
            assert len(req["body"]["image"]) == 1

        # 显式传入 master_reference_paths 时 Hop 1 仍然生效
        _, _, core_intent_ref = _make_intent_and_snapshot(set_index=3)
        intent_ref, snapshot_ref, core_intent_ref = _make_intent_and_snapshot(set_index=3, master_reference_paths=(str(ref_file),))
        db_ref, ledger_ref = _make_ledger_and_db(tmp_path / "explicit_ref", core_intent_ref)
        captured.clear()
        try:
            ps_ref = plugin.render_prompts(intent_ref, snapshot_ref, style_spec=style, cta_presets=cta)
            plugin.execute_set(
                ps_ref,
                run_id="run_test_002",
                output_dir=tmp_path / "out_ref",
                ledger=ledger_ref,
                snapshot=snapshot_ref,
                master_reference_paths=(str(ref_file),),
            )
            assert len(captured[0]["body"].get("image", [])) == 1
        finally:
            db_ref.close_all()

        finalized = plugin.finalize_set(raw_results, intent=intent, output_dir=tmp_path / "out")
        assert finalized.all_blocking_ok is True
        assert len(finalized.assets) == 4
        for asset in finalized.assets:
            assert (asset.width, asset.height) == TARGET_SIZES[asset.spec_key]
    finally:
        http_client.close()
        db.close_all()

    # 超时绝不重试，账本记为 UNKNOWN
    _, _, core_intent2 = _make_intent_and_snapshot(set_index=2)
    intent2, snapshot2, core_intent2 = _make_intent_and_snapshot(set_index=2)
    db2, ledger2 = _make_ledger_and_db(tmp_path / "timeout", core_intent2)
    call_count = 0

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        raise httpx.ReadTimeout("simulated timeout", request=request)

    timeout_client = HttpClient(transport=httpx.MockTransport(timeout_handler))
    plugin2 = Seedream55Plugin(cfg, http_client=timeout_client, vault=vault)
    try:
        ps2 = plugin2.render_prompts(intent2, snapshot2, style_spec=style, cta_presets=cta)
        with pytest.raises(UncertainDispatchError):
            plugin2.execute_set(ps2, run_id="run_test_001", output_dir=tmp_path / "out2", ledger=ledger2)
        assert call_count == 1
        assert ledger2.get_status("run_test_001", intent2.intent_id, "exact_625") == LedgerStatus.UNKNOWN
    finally:
        timeout_client.close()
        db2.close_all()


def test_gpt_image_26_sequential_anchored_safe_band(tmp_path: Path) -> None:
    loader = ConfigLoader(CONFIG_DIR)
    cfg = loader.get_provider("gpt_image_26")
    vault = _make_vault(tmp_path)
    cta = loader.load_cta_presets()
    style = loader.load_styles().styles[1]

    intent, snapshot, core_intent = _make_intent_and_snapshot(category_id="flight_landing")
    db, ledger = _make_ledger_and_db(tmp_path, core_intent)

    order: list[str] = []
    ref_counts: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        size = body["size"]
        order.append(size)
        ref_counts.append(len(body.get("reference_images", [])))
        w, h = (int(x) for x in size.split("x"))
        return httpx.Response(200, json={"id": f"gpt_{size}", "data": [{"b64_json": _b64_png(w, h)}]})

    http_client = HttpClient(transport=httpx.MockTransport(handler))
    plugin = GptImage26Plugin(cfg, http_client=http_client, vault=vault)
    try:
        prompt_set = plugin.render_prompts(intent, snapshot, style_spec=style, cta_presets=cta)
        raw_results = plugin.execute_set(
            prompt_set,
            run_id="run_test_001",
            output_dir=tmp_path / "out",
            ledger=ledger,
        )
        assert order == ["1536x1024", "1536x1024", "1920x832", "1920x832"]
        # 首图无外部参考，其余 3 张唯一锚定 625 母图
        assert ref_counts == [0, 1, 1, 1]
        finalized = plugin.finalize_set(raw_results, intent=intent, output_dir=tmp_path / "out")
        assert finalized.all_blocking_ok is True
        for asset in finalized.assets:
            assert (asset.width, asset.height) == TARGET_SIZES[asset.spec_key]
    finally:
        http_client.close()
        db.close_all()


def test_nano_banana_3_probe_and_dynamic_mode_routing(tmp_path: Path) -> None:
    loader = ConfigLoader(CONFIG_DIR)
    live_cfg = loader.get_provider("nano_banana_3")
    assert live_cfg.geometry_mode in {"exact_ratio", "safe_band_extract", "probe_pending"}
    pending_cfg = live_cfg.model_copy(update={"geometry_mode": "probe_pending"})
    vault = _make_vault(tmp_path)
    cta = loader.load_cta_presets()
    style = loader.load_styles().styles[2]
    intent, snapshot, core_intent = _make_intent_and_snapshot(category_id="match3_reward")
    db, ledger = _make_ledger_and_db(tmp_path, core_intent)

    # 1) probe_pending 状态拦截 execute_set
    pending_plugin = NanoBanana3Plugin(pending_cfg, vault=vault)
    assert pending_plugin.health_check().status == "probe_pending"
    assert pending_plugin.health_check().healthy is False
    ps_pending = pending_plugin.render_prompts(intent, snapshot, style_spec=style, cta_presets=cta)
    with pytest.raises(ValidationBlockedError, match="probe_pending"):
        pending_plugin.execute_set(ps_pending, run_id="run_test_001", output_dir=tmp_path / "out", ledger=ledger)

    # 2) probe_custom_dimensions: 精确比例 -> exact_ratio
    def exact_probe_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        w, h = (int(x) for x in body["size"].split("x"))
        return httpx.Response(200, json={"id": "probe_ok", "data": [{"b64_json": _b64_png(w, h)}]})

    exact_client = HttpClient(transport=httpx.MockTransport(exact_probe_handler))
    probe_res = NanoBanana3Plugin(pending_cfg, http_client=exact_client, vault=vault).probe_custom_dimensions()
    exact_client.close()
    assert probe_res["recommended_geometry_mode"] == "exact_ratio"
    assert all(item["within_exact_limit"] for item in probe_res["results"])

    # 3) probe_custom_dimensions: 返回方形图 -> safe_band_extract
    def drift_probe_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"id": "probe_drift", "data": [{"b64_json": _b64_png(1024, 1024)}]})

    drift_client = HttpClient(transport=httpx.MockTransport(drift_probe_handler))
    probe_drift = NanoBanana3Plugin(pending_cfg, http_client=drift_client, vault=vault).probe_custom_dimensions()
    drift_client.close()
    assert probe_drift["recommended_geometry_mode"] == "safe_band_extract"

    # 4) 配置切换为 safe_band_extract 后正常执行并收口
    sb_cfg: ProviderConfigSpec = pending_cfg.model_copy(update={"geometry_mode": "safe_band_extract"})
    def gen_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        w, h = (int(x) for x in body["size"].split("x"))
        return httpx.Response(200, json={"id": "nb_gen", "data": [{"b64_json": _b64_png(w, h)}]})

    gen_client = HttpClient(transport=httpx.MockTransport(gen_handler))
    sb_plugin = NanoBanana3Plugin(sb_cfg, http_client=gen_client, vault=vault)
    try:
        ps = sb_plugin.render_prompts(intent, snapshot, style_spec=style, cta_presets=cta)
        raw = sb_plugin.execute_set(ps, run_id="run_test_001", output_dir=tmp_path / "nb_out", ledger=ledger)
        fin = sb_plugin.finalize_set(raw, intent=intent, output_dir=tmp_path / "nb_out")
        assert fin.all_blocking_ok is True
        assert all((a.width, a.height) == TARGET_SIZES[a.spec_key] for a in fin.assets)
    finally:
        gen_client.close()
        db.close_all()


def test_registry_loads_all_three_api_plugins() -> None:
    registry = ProviderRegistry(ConfigLoader(CONFIG_DIR))
    ids = registry.list_plugin_ids()
    assert {"seedream55", "gpt_image_26", "nano_banana_3"}.issubset(ids)
    for pid in ("seedream55", "gpt_image_26", "nano_banana_3"):
        plugin = registry.get_plugin(pid)
        assert plugin.provider_id == pid
        assert plugin.capabilities().max_calls_per_set == 4


# ---------------------------------------------------------------------------
# 5. PromptAutoRepair 定向修复 & 480 套 / 1920 条离线探针
# ---------------------------------------------------------------------------


def test_prompt_auto_repair_preserves_locked_and_fixes_leaks() -> None:
    repairer = PromptAutoRepair()
    draft = _SlotDraft(
        spec_key="exact_160",
        role="derived_narrow",
        target_size=(970, 160),
        render_size=(2910, 480),
        geometry_mode="exact_ratio",
        locked_slots={
            "style_media": "Style: refined polished resin miniature render",
            "visual_cue": "",  # 故意缺失
            "wallpaper_dual_world": "Wallpaper: match world inside and outside evenly",
            "narrow_cta_placement": "cta_placement: foreground_ui_pill_overlay over bakery shelves (34%–38%W × 61%–64%H)",
        },
        trim_slots=[
            _CompiledSlot("secondary_atmosphere", "extra atmospheric shimmer " * 40, locked=False, removable_order=3),
            _CompiledSlot("secondary_polish", "extra glossy micro reflection " * 40, locked=False, removable_order=5),
        ],
        required_locked_keys=("style_media", "visual_cue", "wallpaper_dual_world", "narrow_cta_placement"),
        is_wallpaper=True,
        is_retail_or_bakery=False,
        canonical_locked_defaults={
            "style_media": "Style: refined polished resin miniature render",
            "visual_cue": "visual_cue: sleek smartphone hero",
            "wallpaper_dual_world": "high-contrast 4K glowing artwork inside phone vs muted ambient backdrop outside",
            "narrow_cta_placement": "cta_placement: foreground_ui_pill_overlay (34%–38%W × 61%–64%H)",
        },
    )

    text, records, rounds_used, blocking = repairer.repair_draft(draft, hard_max_chars=1425)
    assert not blocking
    assert rounds_used >= 1
    assert len(text) <= 1425
    assert "polished resin" in text
    assert "visual_cue: sleek smartphone hero" in text
    assert "shelves" not in text.lower()
    assert "match world" not in text.lower()
    rule_ids = {r.rule_id for r in records}
    assert {"missing_locked_slot", "cross_category_leak", "wallpaper_match_phrase", "length_over_hard_max"}.issubset(
        rule_ids
    )


def test_offline_probe_480_sets_1920_prompts() -> None:
    loader = ConfigLoader(CONFIG_DIR)
    cta = loader.load_cta_presets()
    styles = loader.load_styles().styles

    categories = [
        CategorySpec(
            category_id="wallpaper",
            display_name="Wallpaper",
            family="content",
            description="HD wallpaper showcase",
            value_pillars=(ValuePillarSpec(pillar_id="fresh_drop", label="Fresh Drop", summary="Daily 4K glow"),),
        ),
        CategorySpec(
            category_id="match3_reward",
            display_name="Match-3 Reward",
            family="finance_reward",
            description="Reward match puzzle",
            is_game=True,
            allow_reward_copy=True,
            allow_cash_emoji=True,
            value_pillars=(ValuePillarSpec(pillar_id="reward_hook", label="Reward", summary="Earn coins"),),
        ),
        CategorySpec(
            category_id="flight_landing",
            display_name="Flight Landing",
            family="game",
            description="Runway landing simulator",
            is_game=True,
            value_pillars=(ValuePillarSpec(pillar_id="skill", label="Precision", summary="Smooth touchdown"),),
        ),
        CategorySpec(
            category_id="cake_merge",
            display_name="Cake Merge",
            family="game",
            description="Bakery dessert merge puzzle",
            is_game=True,
            value_pillars=(ValuePillarSpec(pillar_id="merge", label="Merge", summary="Tier up desserts"),),
        ),
    ]
    languages = [
        ("EN", "US", "New Drop ✨", "Play"),
        ("PT", "BR", "Novo Brilho ✨", "Jogar"),
        ("JA", "JP", "新作登場 ✨", "開く"),
        ("KO", "KR", "신규 오픈 ✨", "열기"),
        ("ES", "MX", "Nuevo Estilo ✨", "Abrir"),
        ("ID", "ID", "Baru Hari Ini ✨", "Buka"),
    ]

    total_sets = 0
    total_prompts = 0

    for cat in categories:
        for lang_code, region_code, headline, cta_label in languages:
            for set_idx in range(1, 21):
                style = styles[(set_idx - 1) % len(styles)]
                geometry_mode = "exact_ratio" if set_idx % 2 == 0 else "safe_band_extract"
                render_sizes = (
                    {
                        "exact_625": (1940, 1250),
                        "exact_500": (1950, 1000),
                        "exact_265": (1940, 530),
                        "exact_160": (2910, 480),
                    }
                    if geometry_mode == "exact_ratio"
                    else {
                        "exact_625": (1536, 1024),
                        "exact_500": (1536, 1024),
                        "exact_265": (1920, 832),
                        "exact_160": (1920, 832),
                    }
                )
                extra_copy = " 💰" if cat.allow_cash_emoji else ""
                intent, snapshot, _ = _make_intent_and_snapshot(
                    category_id=cat.category_id,
                    language_code=lang_code,
                    region_code=region_code,
                    set_index=set_idx,
                    style_id=style.style_id,
                    headline=f"{headline}{extra_copy}",
                    cta_label=cta_label,
                    hero_subject=f"{cat.category_id} hero subject set {set_idx}",
                    secondary_filler="Subtle studio ambience and soft depth falloff." * (1 + (set_idx % 3)),
                )
                prompt_set, report = compile_prompt_set(
                    intent,
                    snapshot,
                    category=cat,
                    target_sizes=TARGET_SIZES,
                    render_sizes=render_sizes,
                    geometry_mode=geometry_mode,
                    style_spec=style,
                    cta_presets=cta,
                    provider_id="offline_probe",
                )
                assert report.passed is True, report.blocking_issues
                total_sets += 1
                assert len(prompt_set.specs) == 4

                for spec in prompt_set.specs:
                    total_prompts += 1
                    txt = spec.prompt_text
                    assert spec.char_count == len(txt)
                    assert len(txt) <= 1425, f"{cat.category_id}/{lang_code}/{set_idx}/{spec.spec_key}: len={len(txt)}"
                    # 无内部机器标签泄露
                    for banned in ("visual_cue:", "color_cue:", "hook_cue:", "wide_continuous_guard:", "cta_placement:", "foreground_ui_pill_overlay", "single_cta_inside_button_only", "top_edge_clear"):
                        assert banned not in txt, f"machine tag leak {banned} in {txt}"
                    # D9：合法 Unicode Emoji 必须完整保留
                    assert "✨" in txt or spec.spec_key in {"exact_265", "exact_160"}
                    if cat.category_id != "cake_merge":
                        assert "shelves" not in txt.lower()
                    if cat.category_id == "wallpaper":
                        assert "match inside" not in txt.lower()
                        assert "match outside" not in txt.lower()
                        assert "high-contrast" in txt.lower()
                        assert "muted" in txt.lower()
                        assert "ambient" in txt.lower()
                        assert "neon twilight skyline artwork" in txt.lower()

                    if spec.spec_key in {"exact_625", "exact_500"}:
                        assert "single continuous seamless scene" in txt.lower()
                    else:
                        assert "right-side floating ui button" in txt.lower()
                        assert "zero cropped letters" in txt.lower()
                        if spec.spec_key == "exact_160":
                            assert "34%–38%W" in txt
                            assert "61%–64%H" in txt

    assert total_sets == 480
    assert total_prompts == 1920

    # 额外确认 render_prompt_set 便捷入口同时支持 21:9 safe_band
    sample_intent, sample_snap, _ = _make_intent_and_snapshot(category_id="wallpaper")
    quick = render_prompt_set(
        sample_intent,
        sample_snap,
        categories[0],
        TARGET_SIZES,
        geometry_mode="safe_band_extract",
        render_sizes={"exact_625": (1536, 1024), "exact_500": (1536, 1024), "exact_265": (1920, 832), "exact_160": (1920, 832)},
        style_spec=styles[0],
        cta_presets=cta,
    )
    assert len(quick.specs) == 4


def test_long_stage3_wallpaper_dual_world_fits_budget_all_sizes() -> None:
    """回归：真实 Stage 3 长 wallpaper_dual_world 字典在 4 尺寸均不超 1425 字符。"""
    loader = ConfigLoader(CONFIG_DIR)
    cat = loader.get_category("wallpaper")
    cta = loader.load_cta_presets()
    style = loader.load_styles().styles[0]

    base_intent, snapshot, _ = _make_intent_and_snapshot(
        category_id="wallpaper",
        hero_subject=(
            "vivid glowing twilight skyline wallpaper framed cleanly on a sleek portrait smartphone "
            "resting over a minimalist soft-lit wooden studio surface"
        ),
        setting_description="calm softly muted neutral ambient room backdrop with gentle bokeh",
    )
    long_dw = {
        "mode": "high_contrast_screen_vs_ambient",
        "inside_screen_desc": (
            "vivid 4K ultra-sharp luminous artwork displayed inside a sleek flagship portrait smartphone screen, "
            "featuring neon rain-swept Tokyo crossing reflections with electric cyan towers and amber lanterns"
        ),
        "outside_ambient_desc": (
            "calm softly muted neutral ambient room backdrop with gentle low-saturation bokeh depth "
            "keeping the glowing screen unmistakably separated"
        ),
        "contrast_directive": (
            "stark luminance and saturation contrast between the vibrant glowing display and the quiet muted surroundings; "
            "#0F172A, #38BDF8, #F8FAFC"
        ),
    }
    intent = base_intent.model_copy(update={"wallpaper_dual_world": long_dw}).with_fingerprint()

    prompt_set, report = compile_prompt_set(
        intent,
        snapshot,
        category=cat,
        target_sizes=TARGET_SIZES,
        render_sizes={
            "exact_625": (1536, 1024),
            "exact_500": (1536, 1024),
            "exact_265": (1920, 832),
            "exact_160": (1920, 832),
        },
        geometry_mode="safe_band_extract",
        style_spec=style,
        cta_presets=cta,
        provider_id="gpt_image_26",
    )
    assert report.passed is True, report.blocking_issues
    assert len(prompt_set.specs) == 4
    by_key = {s.spec_key: s for s in prompt_set.specs}
    for wk in ("exact_625", "exact_500"):
        assert "portrait slim-bezel punch-hole smartphone" in by_key[wk].prompt_text
        assert "zero wide notch" in by_key[wk].prompt_text
        assert by_key[wk].char_count <= cta.prompt_budget.hard_max_chars
    for nk in ("exact_265", "exact_160"):
        assert "horizontal landscape-oriented" in by_key[nk].prompt_text
        assert "punch-hole smartphone" in by_key[nk].prompt_text
        assert "never an upright tall portrait phone" in by_key[nk].prompt_text
        assert by_key[nk].char_count <= cta.prompt_budget.hard_max_chars
    for spec in prompt_set.specs:
        assert spec.char_count <= cta.prompt_budget.hard_max_chars
        assert "high-contrast" in spec.prompt_text.lower()
        assert "smartphone" in spec.prompt_text.lower()


def test_nano_banana_3_ref_downscale_and_cap() -> None:
    """回归：参考图压缩到长边 <=1024px 且 exact_625 上限 <=2 张。"""
    import base64
    from io import BytesIO
    import tempfile
    from PIL import Image
    from pushlab2.providers.plugins.nano_banana_3 import MAX_MASTER_REFS, MAX_REF_LONG_EDGE, _encode_file_data_uri

    assert MAX_MASTER_REFS == 2
    with tempfile.TemporaryDirectory() as tmp:
        big = Path(tmp) / "big_ref.png"
        Image.new("RGB", (1080, 1920), (30, 80, 160)).save(big, format="PNG")
        uri = _encode_file_data_uri(big)
        assert uri.startswith("data:image/jpeg;base64,")
        raw = base64.b64decode(uri.split(",", 1)[1])
        with Image.open(BytesIO(raw)) as resized:
            assert max(resized.size) <= MAX_REF_LONG_EDGE


def test_per_model_prompt_specs_and_validator_all_four_providers() -> None:
    """端到端校验 4 个引擎专属提示词渲染器与 validate_prompt_set_for_model。"""
    from pushlab2.providers.prompt_specs import (
        render_gpt_image_prompt_set,
        render_nano_banana_prompt_set,
        render_seedream_prompt_set,
        validate_prompt_set_for_model,
    )

    loader = ConfigLoader(CONFIG_DIR)
    cat = loader.get_category("wallpaper")
    cta = loader.load_cta_presets()
    style = loader.load_styles().styles[7]  # miniature_3d

    base_intent, snapshot, _ = _make_intent_and_snapshot(
        category_id="wallpaper",
        headline="4K Glow for Your Screen ✨",
        cta_label="Get 4K",
        hero_subject="electric sapphire city reflections over muted brushed aluminum desk",
    )
    intent = base_intent.model_copy(
        update={
            "wallpaper_dual_world": {
                "mode": "high_contrast_screen_vs_ambient",
                "inside_screen_desc": "vivid 4K ultra-sharp electric sapphire city reflections",
                "outside_ambient_desc": "vibrant frosted-glass 3D arches with colorful prism caustics",
                "contrast_directive": "complementary teal prism caustics vs glowing electric sapphire display",
            }
        }
    ).with_fingerprint()

    nb_ps, nb_rep = render_nano_banana_prompt_set(
        intent,
        snapshot,
        category=cat,
        target_sizes=TARGET_SIZES,
        render_sizes={"exact_625": (1940, 1250), "exact_500": (1950, 1000), "exact_265": (1940, 530), "exact_160": (2910, 480)},
        geometry_mode="exact_ratio",
        style_spec=style,
        cta_presets=cta,
    )
    assert nb_rep.passed is True, nb_rep.blocking_issues
    for spec in nb_ps.specs:
        assert spec.metadata["model_norm_validated"] is True
        assert "visual_cue:" not in spec.prompt_text
        assert "Art direction:" in spec.prompt_text
        if spec.spec_key in {"exact_625", "exact_500"}:
            assert "strictly OUTSIDE the smartphone screen" in spec.prompt_text
        else:
            assert "horizontal landscape-oriented modern punch-hole smartphone" in spec.prompt_text
            assert '"4K Glow for Your Screen ✨"' not in spec.prompt_text
        assert "low-saturation" not in spec.prompt_text.lower()
        assert "subdued cool gray" not in spec.prompt_text.lower()

    sd_ps, sd_rep = render_seedream_prompt_set(
        intent,
        snapshot,
        category=cat,
        target_sizes=TARGET_SIZES,
        render_sizes={"exact_625": (1940, 1250), "exact_500": (1950, 1000), "exact_265": (1940, 530), "exact_160": (2910, 480)},
        style_spec=style,
        cta_presets=cta,
    )
    assert sd_rep.passed is True, sd_rep.blocking_issues
    assert all(s.char_count <= 1425 for s in sd_ps.specs)

    gpt_ps, gpt_rep = render_gpt_image_prompt_set(
        intent,
        snapshot,
        category=cat,
        target_sizes=TARGET_SIZES,
        render_sizes={"exact_625": (1536, 1024), "exact_500": (1536, 1024), "exact_265": (1920, 832), "exact_160": (1920, 832)},
        style_spec=style,
        cta_presets=cta,
    )
    assert gpt_rep.passed is True, gpt_rep.blocking_issues
    gpt_by_key = {s.spec_key: s for s in gpt_ps.specs}
    assert "y=6%–94%" in gpt_by_key["exact_625"].prompt_text
    assert "y=15%–85%" in gpt_by_key["exact_500"].prompt_text
    assert "y=22%–78%" in gpt_by_key["exact_265"].prompt_text
    assert "y=33%–67%" in gpt_by_key["exact_160"].prompt_text
    for dk in ("exact_500", "exact_265", "exact_160"):
        assert "Reference 1 master consistency" in gpt_by_key[dk].prompt_text

    # 反向校验：人为注入截断残句与机器标签泄露应被阻断
    broken_spec = sd_ps.specs[0].model_copy(
        update={
            "prompt_text": "visual_cue: broken prompt centered inside the.",
            "char_count": len("visual_cue: broken prompt centered inside the."),
        }
    )
    bad_ps = sd_ps.model_copy(update={"specs": (broken_spec,)})
    bad_rep = validate_prompt_set_for_model(bad_ps, intent, provider_id="seedream55", category=cat)
    assert bad_rep.passed is False
    joined = " | ".join(bad_rep.blocking_issues)
    assert "visual_cue:" in joined
    assert "截断残句" in joined

    # 回归：color_cue 已含于 contrast_directive 时不重复；竞争性 CTA hook_cue ("Open Now") 不写入 Prompt
    dedup_intent = intent.model_copy(
        update={
            "color_cue": "crisp warm-cool contrast with clean bright focal accent",
            "hook_cue": "Open Now",
            "wallpaper_dual_world": {
                "mode": "high_contrast_screen_vs_ambient",
                "inside_screen_desc": "vivid 4K ultra-sharp electric sapphire city reflections",
                "outside_ambient_desc": "calm softly muted brushed-aluminum desk with gentle bokeh",
                "contrast_directive": "subdued cool gray ambient vs crisp screen; crisp warm-cool contrast with clean bright focal accent",
            },
        }
    ).with_fingerprint()
    for renderer in (render_nano_banana_prompt_set, render_seedream_prompt_set, render_gpt_image_prompt_set):
        kwargs = {
            "category": cat,
            "target_sizes": TARGET_SIZES,
            "style_spec": style,
            "cta_presets": cta,
        }
        if renderer is render_nano_banana_prompt_set:
            kwargs["geometry_mode"] = "exact_ratio"
            kwargs["render_sizes"] = {"exact_625": (1940, 1250), "exact_500": (1950, 1000), "exact_265": (1940, 530), "exact_160": (2910, 480)}
        elif renderer is render_seedream_prompt_set:
            kwargs["render_sizes"] = {"exact_625": (1940, 1250), "exact_500": (1950, 1000), "exact_265": (1940, 530), "exact_160": (2910, 480)}
        else:
            kwargs["render_sizes"] = {"exact_625": (1536, 1024), "exact_500": (1536, 1024), "exact_265": (1920, 832), "exact_160": (1920, 832)}
        rps, rrep = renderer(dedup_intent, snapshot, **kwargs)
        assert rrep.passed is True, rrep.blocking_issues
        for sp in rps.specs:
            assert sp.prompt_text.lower().count("crisp warm-cool contrast with clean bright focal accent") <= 1
            assert "Open Now" not in sp.prompt_text


