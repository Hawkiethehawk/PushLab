"""Stage 1–3 综合测试：动态品类、参考池隔离、四支柱灵感、6 层多样性、文案池与 D8/D9 规则。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil

import httpx
import pytest
import yaml

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    CategorySpec,
    Copy906Spec,
    FourElementEvidence,
    ReferenceAppEvidence,
)
from pushlab2.core.emoji_utils import contains_emoji, extract_emojis
from pushlab2.core.errors import ValidationBlockedError
from pushlab2.core.http_client import HttpClient
from pushlab2.stages import (
    CategoryRegistry,
    CopyPoolLoader,
    InspirationSignal,
    auto_repair_batch_diversity,
    build_creative_intents,
    build_reference_pool_snapshot,
    detect_dual_world_mode,
    extract_master_reference_paths,
    fetch_google_play_metadata,
    fetch_screenshot_bytes,
    generate_set_copy,
    lint_batch_diversity,
    parse_google_play_html,
    plan_batch_diversity,
    run_inspiration_engine,
    verify_snapshot_integrity,
)
from pushlab2.stages.diversity_planner import hamming_distance_6
from pushlab2.storage.db import DatabaseManager
from pushlab2.storage.repos import (
    CreativeBatchRepo,
    CreativeIntentRepo,
    InspirationSignalRepo,
    ReferenceAppRepo,
    ReferencePoolRepo,
    ReferenceSnapshotRepo,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_ROOT = REPO_ROOT / "config"


def _copy_base_config(dst: Path) -> Path:
    shutil.copytree(CONFIG_ROOT / "copy_pools", dst / "copy_pools")
    for fname in ("regions.yaml", "styles.yaml", "cta_presets.yaml", "providers.yaml"):
        shutil.copy2(CONFIG_ROOT / fname, dst / fname)
    (dst / "categories").mkdir(parents=True, exist_ok=True)
    return dst


def _write_category_yaml(cfg_dir: Path, payload: dict[str, object]) -> None:
    target = cfg_dir / "categories" / f"{payload['category_id']}.yaml"
    target.write_text(yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")


def _make_sample_app(
    app_id: str,
    *,
    category_id: str,
    monetization_mode: str = "regular",
    shots: list[str] | None = None,
    masters: list[str] | None = None,
    include_all_elements: bool = True,
) -> ReferenceAppEvidence:
    evidence = (
        FourElementEvidence(
            hook=f"{app_id} crisp value hook",
            visual_motif=f"{app_id} clean sunlit backdrop",
            proof_point=f"{app_id} bold focal hero prop",
            action_cue=f"{app_id} high-contrast pill button",
        )
        if include_all_elements
        else FourElementEvidence(hook="", visual_motif="", proof_point="", action_cue="")
    )
    meta: dict[str, object] = {
        "category_id": category_id,
        "monetization_mode": monetization_mode,
        "screenshot_paths": shots if shots is not None else [f"/ref/{app_id}_1.png", f"/ref/{app_id}_2.png"],
    }
    if masters is not None:
        meta["master_reference_paths"] = masters
    return ReferenceAppEvidence(
        app_id=app_id,
        package_name=f"com.example.{app_id}",
        title=f"App {app_id}",
        region_code="US",
        rating=4.6,
        installs_label="10M+",
        summary=f"Reference app {app_id}",
        evidence=evidence,
        metadata=meta,
    )


def _regular_category_payload(cat_id: str = "synth_cleaner") -> dict[str, object]:
    return {
        "category_id": cat_id,
        "display_name": "Smart Cleaner",
        "family": "utility",
        "monetization_mode": "regular",
        "description": "Fast everyday phone care utility",
        "allow_reward_copy": False,
        "allow_cash_emoji": False,
        "brand_cta_hex": "#0F5FA8",
        "cta_palette": ["#0F5FA8", "#1E40AF", "#0F766E"],
        "scenes": [
            {"scene_id": f"sc_{i:02d}", "label": f"Clean desk setting {i}", "prompt_hint": "crisp daylight"}
            for i in range(1, 11)
        ],
        "cooldown_batches": 3,
        "enabled": True,
    }


def _reward_category_payload(cat_id: str = "synth_puzzle_reward") -> dict[str, object]:
    return {
        "category_id": cat_id,
        "display_name": "Sunny Match Reward",
        "family": "finance_reward",
        "monetization_mode": "reward",
        "description": "Cheerful match puzzle with coin bonus props",
        "is_game": True,
        "allow_reward_copy": True,
        "allow_cash_emoji": True,
        "excluded_styles": ["natural_lifestyle_photo"],
        "brand_cta_hex": "#B45309",
        "cta_palette": ["#B45309", "#0F5FA8", "#7C2D12"],
        "scenes": [
            {"scene_id": f"rw_sc_{i:02d}", "label": f"Playful reward plaza {i}", "prompt_hint": "vibrant glow"}
            for i in range(1, 11)
        ],
        "cooldown_batches": 3,
        "enabled": True,
    }


def _wallpaper_category_payload(cat_id: str = "synth_wallpaper") -> dict[str, object]:
    return {
        "category_id": cat_id,
        "display_name": "Vivid Wallpaper",
        "family": "content",
        "monetization_mode": "regular",
        "dual_world_mode": "high_contrast_screen_vs_ambient",
        "description": "Curated 4K wallpapers for crisp lock screens",
        "brand_cta_hex": "#4338CA",
        "cta_palette": ["#4338CA", "#0F5FA8", "#0F766E"],
        "scenes": [
            {"scene_id": f"wp_sc_{i:02d}", "label": f"Glowing lockscreen vista {i}", "prompt_hint": "4K glow"}
            for i in range(1, 11)
        ],
        "cooldown_batches": 3,
        "enabled": True,
    }


def test_dynamic_temp_category_hot_reload_zero_code_edit(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    loader = ConfigLoader(cfg_dir)
    registry = CategoryRegistry(loader)
    assert registry.list() == []

    # 运行时写入全新临时品类 YAML（零代码改动）
    _write_category_yaml(cfg_dir, _regular_category_payload("brand_new_widget"))
    cat = registry.get("brand_new_widget", reload=True)
    assert cat.category_id == "brand_new_widget"
    assert registry.monetization_mode("brand_new_widget") == "regular"
    scenes = registry.scenes("brand_new_widget")
    assert 8 <= len(scenes) <= 12


def test_reference_pool_isolation_and_frozen_master_paths(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    _write_category_yaml(cfg_dir, _regular_category_payload())
    loader = ConfigLoader(cfg_dir)
    cat = loader.get_category("synth_cleaner")
    region = loader.get_region("US")

    primary = _make_sample_app(
        "primary",
        category_id="synth_cleaner",
        monetization_mode="regular",
        masters=["/ref/master_a.png", "/ref/master_b.png"],
    )
    aux_ok = _make_sample_app("aux1", category_id="synth_cleaner", monetization_mode="regular")

    # 1. 跨变现模式（regular vs reward）必须立即阻断
    aux_reward = _make_sample_app("aux_bad_mode", category_id="synth_cleaner", monetization_mode="reward")
    with pytest.raises(ValidationBlockedError, match="变现模式隔离拦截"):
        build_reference_pool_snapshot(
            "pool_iso",
            cat,
            region,
            primary_app=primary,
            auxiliary_apps=[aux_reward],
        )

    # 2. 跨品类必须立即阻断
    aux_other_cat = _make_sample_app("aux_bad_cat", category_id="other_cat", monetization_mode="regular")
    with pytest.raises(ValidationBlockedError, match="品类隔离拦截"):
        build_reference_pool_snapshot(
            "pool_cat",
            cat,
            region,
            primary_app=primary,
            auxiliary_apps=[aux_other_cat],
        )

    # 3. 超过 5 个辅助应用必须阻断
    too_many = [_make_sample_app(f"a{i}", category_id="synth_cleaner") for i in range(6)]
    with pytest.raises(ValidationBlockedError, match="最多 5 个"):
        build_reference_pool_snapshot("pool_6", cat, region, primary_app=primary, auxiliary_apps=too_many)

    # 4. 缺失有效截图必须阻断
    no_shot = _make_sample_app("noshot", category_id="synth_cleaner", shots=[], masters=[])
    with pytest.raises(ValidationBlockedError, match="缺少有效截图"):
        build_reference_pool_snapshot("pool_noshot", cat, region, primary_app=no_shot)

    # 5. 缺失任意四要素必须阻断
    no_elem = _make_sample_app("noelem", category_id="synth_cleaner", include_all_elements=False)
    with pytest.raises(ValidationBlockedError, match="四要素绑定不完整"):
        build_reference_pool_snapshot("pool_noelem", cat, region, primary_app=no_elem)

    # 6. 合法快照冻结 master_reference_paths 且写入 SQLite 后可无损验签
    db = DatabaseManager(tmp_path / "test.sqlite3")
    db.initialize()
    try:
        frozen = build_reference_pool_snapshot(
            "pool_good",
            cat,
            region,
            primary_app=primary,
            auxiliary_apps=[aux_ok],
            pool_repo=ReferencePoolRepo(db),
            app_repo=ReferenceAppRepo(db),
            snapshot_repo=ReferenceSnapshotRepo(db),
        )
        assert frozen.master_reference_paths == ("/ref/master_a.png", "/ref/master_b.png")
        assert frozen.snapshot.master_reference_paths == ("/ref/master_a.png", "/ref/master_b.png")
        assert frozen.snapshot.monetization_mode == "regular"
        assert frozen.snapshot.fingerprint == frozen.snapshot.snapshot_hash
        assert extract_master_reference_paths(frozen.snapshot) == ("/ref/master_a.png", "/ref/master_b.png")
        assert set(frozen.element_bindings.keys()) == {"background", "hero", "cta", "copy"}
        assert verify_snapshot_integrity(frozen.snapshot)

        loaded = ReferenceSnapshotRepo(db).get(frozen.snapshot_id)
        assert loaded is not None
        assert loaded.master_reference_paths == ("/ref/master_a.png", "/ref/master_b.png")
        assert extract_master_reference_paths(loaded) == ("/ref/master_a.png", "/ref/master_b.png")
    finally:
        db.close_all()


def test_google_play_404_delisted_and_single_image_failure_isolated() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if "missing.app" in str(request.url):
            return httpx.Response(404, text="Not Found")
        if "broken.png" in str(request.url):
            return httpx.Response(503, text="Service Unavailable")
        return httpx.Response(
            200,
            text=(
                '<html><head><meta property="og:title" content="Cool Puzzle - Apps on Google Play"/>'
                '<meta property="og:description" content="Relax and match bright blocks."/>'
                '<meta itemprop="ratingValue" content="4.7"/></head>'
                '<body>10M+ downloads '
                '<img src="https://play-lh.googleusercontent.com/shot1"/>'
                '<img src="https://play-lh.googleusercontent.com/shot2"/></body></html>'
            ),
        )

    client = HttpClient(transport=httpx.MockTransport(_handler))
    try:
        delisted = fetch_google_play_metadata(
            "com.example.missing.app",
            http_client=client,
            alternative_app_mapping="com.example.alt.app",
        )
        assert delisted.status == "delisted"
        assert delisted.http_status == 404
        assert delisted.alternative_app_mapping == "com.example.alt.app"

        active = fetch_google_play_metadata("com.example.live.app", http_client=client)
        assert active.status == "active"
        assert active.title == "Cool Puzzle"
        assert active.rating == 4.7
        assert len(active.screenshot_urls) == 2

        img_fail = fetch_screenshot_bytes("https://example.com/broken.png", http_client=client)
        assert not img_fail.ok
        # 单图失败绝不会把 active 应用标记为 delisted
        assert active.status == "active"

        parsed = parse_google_play_html(
            '<title>Widget Pro - Apps on Google Play</title>',
            package_name="com.example.widget",
        )
        assert parsed.status == "active"
        assert parsed.title == "Widget Pro"
    finally:
        client.close()


def test_four_pillar_inspiration_mix_ttl_and_screenshot_slicing(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    _write_category_yaml(cfg_dir, _regular_category_payload())
    loader = ConfigLoader(cfg_dir)
    cat = loader.get_category("synth_cleaner")
    region = loader.get_region("JP")

    apps = [
        _make_sample_app(f"app{i}", category_id="synth_cleaner", shots=[f"/r/a{i}_1.png", f"/r/a{i}_2.png"])
        for i in range(4)
    ]
    frozen = build_reference_pool_snapshot(
        "pool_insp",
        cat,
        region,
        primary_app=apps[0],
        auxiliary_apps=apps[1:],
    )

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    stale_trope = InspirationSignal(
        signal_id="old_trope",
        pillar="pop_trope",
        label="Stale Trope",
        summary="Expired 7-day trend",
        angle="old",
        ttl_days=7,
        created_at=(now - timedelta(days=10)).isoformat(),
    )
    fresh_comp = InspirationSignal(
        signal_id="fresh_comp",
        pillar="competitor_dna",
        label="Fresh Competitor",
        summary="Valid within 21 days",
        angle="fresh_drop",
        ttl_days=21,
        created_at=(now - timedelta(days=5)).isoformat(),
    )

    run = run_inspiration_engine(
        cat,
        region,
        frozen.snapshot,
        set_count=20,
        live_ratio=0.65,
        external_signals=[stale_trope, fresh_comp],
        now=now,
    )
    assert run.live_count == 13
    assert run.evergreen_count == 7
    assert "old_trope" in run.expired_signal_ids
    assert any(s.signal_id == "fresh_comp" for s in run.active_signals)
    distinct_shots = {item.evidence_focus.screenshot_path for item in run.items}
    distinct_apps = {item.evidence_focus.app_id for item in run.items}
    assert len(distinct_apps) == 4
    assert len(distinct_shots) == 8


def test_d9_emoji_allowance_and_d8_copy_auto_repair(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    _write_category_yaml(cfg_dir, _reward_category_payload())
    _write_category_yaml(cfg_dir, _regular_category_payload())
    loader = ConfigLoader(cfg_dir)
    cp_loader = CopyPoolLoader(cfg_dir)

    reward_cat = loader.get_category("synth_puzzle_reward")
    regular_cat = loader.get_category("synth_cleaner")

    # D9: 奖励品类 901–903 允许现金/金币 Emoji（💰💵🪙），906 允许合法 Unicode Emoji
    rw_res = generate_set_copy(
        reward_cat,
        "EN",
        copy_angle="reward_hook",
        set_index=1,
        pool_loader=cp_loader,
        seed_overrides={
            "headline": "Bonus coins waiting 💰✨",
            "901": {"title": "Cash drop ready! 💵", "body": "Collect shiny coins 🪙 today!"},
        },
    )
    assert "💰" in extract_emojis(rw_res.copy_906.headline)
    assert "✨" in extract_emojis(rw_res.copy_906.headline)
    assert "💵" in rw_res.copy_pushes[0].title
    assert "🪙" in rw_res.copy_pushes[0].body
    assert contains_emoji(rw_res.copy_906.headline)

    # D8: JA 机翻黑名单词 `消去キャッシュ` / `がるろーえ` / `snag` + 英文泄露 + 非法符号 `□` 自动修复
    ja_dirty = generate_set_copy(
        regular_cat,
        "JA",
        copy_angle="curiosity",
        set_index=2,
        pool_loader=cp_loader,
        seed_overrides={
            "headline": "消去キャッシュで speed がるろーえ □ ✨",
            "cta": "とてもとても長すぎるボタンテキストです",
            "901": {"title": "snag して bonus 🎁", "body": "今すぐ □ 確認しよう"},
        },
    )
    assert "消去キャッシュ" not in ja_dirty.copy_906.headline
    assert "がるろーえ" not in ja_dirty.copy_906.headline
    assert "speed" not in ja_dirty.copy_906.headline
    assert "□" not in ja_dirty.copy_906.headline
    assert "✨" in ja_dirty.copy_906.headline  # 合法 Emoji 被保留
    assert "snag" not in ja_dirty.copy_pushes[0].title.lower()
    assert "□" not in ja_dirty.copy_pushes[0].body
    assert len(ja_dirty.copy_906.cta_label) <= 10
    assert ja_dirty.rounds_used <= 3
    rule_ids = {r.rule_id for r in ja_dirty.repairs}
    assert "banned_mt_term" in rule_ids
    assert "english_leak_non_latin" in rule_ids
    assert "invalid_non_emoji_symbol" in rule_ids
    assert "overlong_cta" in rule_ids

    # 普通品类若混入奖励现金词/符号会自动隔离替换
    reg_leak = generate_set_copy(
        regular_cat,
        "EN",
        copy_angle="fresh_drop",
        set_index=3,
        pool_loader=cp_loader,
        seed_overrides={"headline": "Win cash out jackpot 💰"},
    )
    assert "cash out" not in reg_leak.copy_906.headline.lower()
    assert "💰" not in reg_leak.copy_906.headline


def test_six_languages_copy_pools_loaded(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    cp_loader = CopyPoolLoader(cfg_dir)
    for lang in ("EN", "PT", "JA", "KO", "ES", "ID"):
        pool = cp_loader.load(lang)
        assert pool.language_code == lang
        assert set(pool.copy_angles.keys()) == {
            "curiosity",
            "instant_thrill",
            "fresh_drop",
            "light_challenge",
            "calm_ritual",
            "reward_hook",
        }
        assert set(pool.reward_prop_hooks.keys()) == {
            "lucky_wheel",
            "reward_reels",
            "treasure_chest",
            "mystery_gifts",
            "scratch_card",
            "golden_piggy",
        }


def test_20_set_orthogonal_diversity_cooldown_and_auto_repair(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    _write_category_yaml(cfg_dir, _reward_category_payload())
    loader = ConfigLoader(cfg_dir)
    cat = loader.get_category("synth_puzzle_reward")
    region = loader.get_region("US")

    db = DatabaseManager(tmp_path / "div.sqlite3")
    db.initialize()
    try:
        pool_repo = ReferencePoolRepo(db)
        app_repo = ReferenceAppRepo(db)
        snap_repo = ReferenceSnapshotRepo(db)
        batch_repo = CreativeBatchRepo(db)
        intent_repo = CreativeIntentRepo(db)
        sig_repo = InspirationSignalRepo(db)

        frozen = build_reference_pool_snapshot(
            "pool_rw",
            cat,
            region,
            primary_app=_make_sample_app("rw1", category_id=cat.category_id, monetization_mode="reward"),
            auxiliary_apps=[_make_sample_app("rw2", category_id=cat.category_id, monetization_mode="reward")],
            pool_repo=pool_repo,
            app_repo=app_repo,
            snapshot_repo=snap_repo,
        )

        # 批次 1（20 套）写入 DB 供冷却账本查询
        from pushlab2.core.contracts import BatchPlan

        batch_repo.create(
            BatchPlan(
                batch_id="batch_1",
                run_id="run_1",
                category_id=cat.category_id,
                region_code="US",
                language_code="EN",
                provider_id="seedream55",
                set_count=20,
                estimated_total_calls=80,
            )
        )
        built1 = build_creative_intents(
            batch_id="batch_1",
            category=cat,
            region=region,
            snapshot=frozen.snapshot,
            config_loader=loader,
            set_count=20,
            intent_repo=intent_repo,
            signal_repo=sig_repo,
            persist=True,
        )
        assert len(built1.intents) == 20
        assert 0.35 <= built1.diversity_plan.pure_object_hero_ratio <= 0.45
        # 游戏类 reward 品类排除 natural_lifestyle_photo
        assert all(i.style_id != "natural_lifestyle_photo" for i in built1.intents)
        # 相邻风格绝不重复
        for idx in range(1, 20):
            assert built1.intents[idx].style_id != built1.intents[idx - 1].style_id
        # (art_style_id, scene_id) 和 (art_style_id, cta_shape_material) 100% 唯一
        slots = built1.diversity_plan.slots
        assert len({(s.art_style_id, s.scene_id) for s in slots}) == 20
        assert len({(s.art_style_id, s.cta_shape_material) for s in slots}) == 20
        # 全批次 6 维汉明距离 >= 4、CTA 零重复、标题 Jaccard <= 0.35
        assert built1.diversity_report.passed, built1.diversity_report.issues
        assert built1.diversity_report.min_pairwise_hamming >= 4
        assert built1.diversity_report.duplicate_cta_count == 0
        assert built1.diversity_report.max_headline_jaccard <= 0.35
        # 不可变 fingerprint 验证
        assert all(i.verify_fingerprint() for i in built1.intents)

        # 批次 2 查询到近 3 批冷却历史（共 20 条）
        plan2 = plan_batch_diversity(
            cat,
            "EN",
            loader,
            set_count=12,
            intent_repo=intent_repo,
            exclude_batch_id="batch_2",
        )
        assert plan2.cooldown_history_count == 20
        assert plan2.cooldown_batches_checked == 3

        # 人工注入碰撞槽位与重复 CTA，验证 AutoDiversityRepair <= 3 轮确定性自愈
        s0, s1 = slots[0], slots[1]
        collided_s1 = s1.model_copy(
            update={
                "art_style_id": s0.art_style_id,
                "scene_id": s0.scene_id,
                "cta_shape_id": s0.cta_shape_id,
                "cta_material_id": s0.cta_material_id,
                "camera_framing": s0.camera_framing,
                "copy_angle": s0.copy_angle,
                "subject_mode": s0.subject_mode,
            }
        )
        assert hamming_distance_6(s0, collided_s1) == 0
        c0 = Copy906Spec(headline="Fresh sunny drop", cta_label="Play Now", language_code="EN")
        c1 = Copy906Spec(headline="Fresh sunny drop", cta_label="Play Now", language_code="EN")
        pre_report = lint_batch_diversity([s0, collided_s1], [c0, c1])
        assert not pre_report.passed

        fixed_slots, fixed_copies, post_report = auto_repair_batch_diversity(
            [s0, collided_s1],
            [c0, c1],
            style_pool=built1.diversity_plan.style_pool,
            scene_pool=built1.diversity_plan.scene_pool,
            cta_pair_pool=built1.diversity_plan.cta_pair_pool,
            scene_labels={s.scene_id: s.scene_label for s in slots},
            fallback_ctas=("Open Now", "Claim Now", "Explore"),
            fallback_openers=("Lucky", "Bright"),
        )
        assert post_report.passed, post_report.issues
        assert post_report.rounds_used <= 3
        assert len(post_report.repairs) >= 1
        assert fixed_slots[0].art_style_id != fixed_slots[1].art_style_id
        assert fixed_copies[0].cta_label != fixed_copies[1].cta_label
    finally:
        db.close_all()


def test_wallpaper_dual_world_non_null_and_traceability(tmp_path: Path) -> None:
    cfg_dir = _copy_base_config(tmp_path / "cfg")
    _write_category_yaml(cfg_dir, _wallpaper_category_payload())
    loader = ConfigLoader(cfg_dir)
    cat = loader.get_category("synth_wallpaper")
    region = loader.get_region("US")
    assert detect_dual_world_mode(cat) == "high_contrast_screen_vs_ambient"

    frozen = build_reference_pool_snapshot(
        "pool_wp",
        cat,
        region,
        primary_app=_make_sample_app(
            "wp1",
            category_id=cat.category_id,
            masters=["/ref/wp_master.png"],
        ),
    )
    built = build_creative_intents(
        batch_id="batch_wp",
        category=cat,
        region=region,
        snapshot=frozen.snapshot,
        config_loader=loader,
        set_count=10,
    )
    assert len(built.envelopes) == 10
    import re as _re
    seen_ctas: set[str] = set()
    for env in built.envelopes:
        assert not _re.search(r"\bv\d{2}\b", env.intent.copy_906.headline), f"debug suffix in {env.intent.copy_906.headline}"
        cta_key = env.intent.copy_906.cta_label.strip().lower()
        assert cta_key not in seen_ctas, f"duplicate CTA {env.intent.copy_906.cta_label}"
        seen_ctas.add(cta_key)
        assert env.wallpaper_dual_world is not None
        assert env.wallpaper_dual_world.mode == "high_contrast_screen_vs_ambient"
        assert "match inside" not in env.wallpaper_dual_world.contrast_directive.lower()
        assert env.intent.dual_world.contrast_world != ""
        assert env.inspiration_run_id.startswith("insp_")
        assert env.snapshot_id == frozen.snapshot_id
        assert env.snapshot_fingerprint == frozen.snapshot_fingerprint
        assert len(env.copies_901_903) == 3
        assert {c.channel for c in env.copies_901_903} == {"901", "902", "903"}
        assert env.intent.inspiration_run_id == env.inspiration_run_id
        assert env.intent.snapshot_id == frozen.snapshot_id
        assert env.intent.snapshot_fingerprint == frozen.snapshot.fingerprint
        assert env.intent.visual_cue == env.visual_cue
        assert env.intent.color_cue == env.color_cue
        assert env.intent.hook_cue == env.hook_cue
        assert env.intent.wallpaper_dual_world is not None
        assert env.intent.wallpaper_dual_world["mode"] == "high_contrast_screen_vs_ambient"
        assert env.intent.wallpaper_dual_world["wide_device_orientation"] == "portrait"
        assert env.intent.wallpaper_dual_world["narrow_device_orientation"] == "landscape"
        assert env.intent.copy_906.subheadline == ""
        assert "desk holding phone" not in env.intent.wallpaper_dual_world["inside_screen_desc"].lower()
        assert "(live_4pillar)" not in env.hook_cue.lower()
        assert "(evergreen_baseline)" not in env.hook_cue.lower()
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in env.visual_cue)
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in env.intent.copy_906.headline)
        assert not any("\u4e00" <= ch <= "\u9fff" for ch in env.intent.copy_906.cta_label)
        assert "open  for" not in " ".join(c.body.lower() for c in env.copies_901_903)
        assert "a fresh  moment" not in " ".join(c.body.lower() for c in env.copies_901_903)
        for push in env.copies_901_903:
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in push.title)
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in push.body)
        assert env.intent.verify_fingerprint()
        assert f"snapshot_fingerprint:{frozen.snapshot_fingerprint}" in env.intent.safety_tags
        assert f"inspiration_run_id:{env.inspiration_run_id}" in env.intent.safety_tags


def test_category_copy_packs_and_grammar_headline_repair() -> None:
    """验证品类文案包生效、多语言零 CJK 残缺与 D8 语法/超长主标题自动修复。"""
    cfg_dir = CONFIG_ROOT
    loader = ConfigLoader(cfg_dir)
    cp_loader = CopyPoolLoader(cfg_dir)
    wp = loader.get_category("wallpaper")

    for lang in ("EN", "JA", "KO", "PT", "ES", "ID"):
        res = generate_set_copy(
            wp,
            lang,
            copy_angle="curiosity",
            set_index=1,
            scene_hint="拉丝金属霓虹屏",
            pool_loader=cp_loader,
        )
        assert res.copy_906.subheadline == ""
        assert res.copy_906.headline.strip()
        assert res.copy_906.cta_label.strip()
        if lang not in {"JA", "ZH"}:
            for txt in (res.copy_906.headline, res.copy_906.cta_label, *(p.title for p in res.copy_pushes), *(p.body for p in res.copy_pushes)):
                assert not any("\u4e00" <= ch <= "\u9fff" for ch in txt), f"{lang}: CJK leak in {txt}"
                assert "  " not in txt, f"{lang}: double space hole in {txt}"

    # 人工注入残缺语法与超长 906 主标题，验证 D8 自动修复且保留合法 Emoji
    dirty = generate_set_copy(
        wp,
        "EN",
        copy_angle="curiosity",
        set_index=2,
        pool_loader=cp_loader,
        seed_overrides={
            "headline": "Discover ultra sharp futuristic neon city wallpaper art for your lock screen ✨",
            "push_901": {"title": "Check this out", "body": "Open  for a quick surprise in ."},
        },
    )
    assert len(dirty.copy_906.headline) <= 42
    assert "✨" in dirty.copy_906.headline
    assert "4K Wallpapers" in dirty.copy_pushes[0].body
    assert "open  for" not in dirty.copy_pushes[0].body.lower()
    rule_ids = {r.rule_id for r in dirty.repairs}
    assert "broken_template_grammar" in rule_ids
    assert "headline_too_long_for_906" in rule_ids
