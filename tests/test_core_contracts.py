"""Layer 0（core）与 Layer 1（storage）契约与集成测试。"""

from __future__ import annotations

import html
import json
from pathlib import Path
import shutil
import sqlite3
import threading

import httpx
from pydantic import ValidationError
import pytest

from pushlab2 import __version__
from pushlab2.core import (
    EXIT_OK,
    EXIT_SYSTEM_ERROR,
    EXIT_UNCERTAIN,
    EXIT_VALIDATION_BLOCKED,
    EXIT_WAITING_HUMAN,
    LEGACY_PUSHLAB_DPAPI_ENTROPY,
    LEGACY_PUSHLAB_DPAPI_MAGIC,
    REDACTED_PLACEHOLDER,
    SAFE_POSE_PROFILES,
    AutoRepairRecord,
    BatchPlan,
    ConfigError,
    ConfigLoader,
    Copy906Spec,
    CopyPushItem,
    CreativeIntent,
    DiversitySignature,
    DualWorldSpec,
    FinalizedAsset,
    FourElementEvidence,
    Gate0Summary,
    HttpClient,
    PillarTrace,
    PixelObservation,
    RedactedSecret,
    ReferenceAppEvidence,
    ReferencePoolSnapshot,
    UncertainDispatchError,
    ValidationBlockedError,
    Vault,
    VaultError,
    contains_emoji,
    count_graphemes,
    encode_emojis_to_html_entities_once,
    extract_emojis,
    is_valid_emoji_sequence,
    redact_text,
    unprotect_pushlab_dpapi_file,
)
from pushlab2.storage import (
    EXPECTED_TABLES,
    AuditLogRepo,
    CreativeBatchRepo,
    CreativeIntentRepo,
    DatabaseManager,
    DeliveryAssetRepo,
    DispatchLedgerRepo,
    InspirationSignalRepo,
    ReferenceAppRepo,
    ReferencePoolRepo,
    ReferenceSnapshotRepo,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


def _make_intent(
    *,
    intent_id: str = "intent-001",
    batch_id: str = "batch-001",
    set_index: int = 1,
    category_id: str = "demo_utility",
    language_code: str = "EN",
    style_id: str = "modern_flat",
    pillar_id: str = "speed",
    scene_hash: str = "scene-aaa",
    created_at: str = "2026-12-31T01:00:00+00:00",
    headline: str = "Scan faster today ✨",
) -> CreativeIntent:
    return CreativeIntent(
        intent_id=intent_id,
        batch_id=batch_id,
        set_index=set_index,
        category_id=category_id,
        region_code="US",
        language_code=language_code,
        style_id=style_id,
        pillar_trace=PillarTrace(pillar_id=pillar_id, label="Speed", angle="One-tap flow"),
        dual_world=DualWorldSpec(
            primary_world="bright tidy desk",
            setting_description="daylight workspace",
            lighting_mood="soft warm daylight",
            color_palette=("#1E40AF", "#FFFFFF"),
            hero_subject="hand holding phone over neat sheet",
            pose_profile="top_down_hands",
        ),
        diversity_signature=DiversitySignature(
            style_id=style_id,
            pillar_id=pillar_id,
            scene_hash=scene_hash,
            cta_shape_id="pill",
            cta_material_id="matte_lacquer",
            palette_key="cobalt_white",
            pose_profile="top_down_hands",
        ),
        copy_906=Copy906Spec(headline=headline, cta_label="Open Now", language_code=language_code),
        copy_pushes=(
            CopyPushItem(
                channel="901",
                title="Bonus coins waiting 💰",
                body="Claim your daily cash bonus 💵🪙 right now!",
                language_code=language_code,
                pillar_id=pillar_id,
            ),
            CopyPushItem(
                channel="902",
                title="Fresh update ready 🎉",
                body="Tap to review your latest summary.",
                language_code=language_code,
                pillar_id=pillar_id,
            ),
        ),
        cta_shape_id="pill",
        cta_material_id="matte_lacquer",
        created_at=created_at,
    ).with_fingerprint()


def test_version_and_exit_codes() -> None:
    assert __version__ == "2.0.0a1"
    assert EXIT_OK == 0
    assert EXIT_SYSTEM_ERROR == 1
    assert EXIT_WAITING_HUMAN == 10
    assert EXIT_VALIDATION_BLOCKED == 20
    assert EXIT_UNCERTAIN == 30
    assert "top_down_hands" in SAFE_POSE_PROFILES


def test_creative_intent_is_frozen_and_fingerprinted() -> None:
    snap = ReferencePoolSnapshot(
        snapshot_id="snap-lineage",
        pool_id="pool-lineage",
        category_id="demo_utility",
        region_code="US",
        language_code="EN",
        monetization_mode="reward",
        master_reference_paths=("data/reference_media/hero.png",),
    ).with_hash()
    assert snap.fingerprint == snap.snapshot_hash
    assert snap.monetization_mode == "reward"
    assert snap.master_reference_paths == ("data/reference_media/hero.png",)

    intent = _make_intent().model_copy(
        update={
            "inspiration_run_id": "insp-001",
            "snapshot_id": snap.snapshot_id,
            "snapshot_fingerprint": snap.fingerprint,
            "visual_cue": "glowing hero phone",
            "color_cue": "cobalt contrast",
            "hook_cue": "instant scan",
            "wallpaper_dual_world": {"screen": "4k glow", "ambient": "muted desk"},
        }
    ).with_fingerprint()
    assert intent.verify_fingerprint() is True
    assert intent.snapshot_fingerprint == snap.fingerprint
    assert intent.wallpaper_dual_world == {"screen": "4k glow", "ambient": "muted desk"}
    with pytest.raises(ValidationError):
        intent.style_id = "other"  # type: ignore[misc]
    tampered = intent.model_copy(update={"style_id": "american_pop"})
    assert tampered.verify_fingerprint() is False


def test_pixel_observation_non_blocking_default_and_auto_repair_bounds() -> None:
    obs = PixelObservation(spec_key="exact_160", check_id="cta_width_ratio", passed=False, severity="warn")
    assert obs.blocking is False
    rec = AutoRepairRecord(
        round_index=1,
        spec_key="exact_160",
        rule_id="trim_prompt",
        before_excerpt="old",
        after_excerpt="new",
        reason="length budget",
    )
    assert rec.round_index == 1
    with pytest.raises(ValidationError):
        AutoRepairRecord(
            round_index=4,
            spec_key="exact_160",
            rule_id="trim_prompt",
            before_excerpt="old",
            after_excerpt="new",
            reason="exceeds 3 rounds",
        )


def test_load_base_yaml_configs() -> None:
    loader = ConfigLoader(CONFIG_DIR)

    regions = loader.load_regions()
    region_codes = {r.region_code for r in regions.regions}
    assert {"US", "BR", "JP", "KR", "MX", "ID", "GLOBAL"} == region_codes
    assert loader.get_region("ZZ").region_code == "GLOBAL"

    styles = loader.load_styles()
    assert len(styles.styles) == 10
    by_id = {s.style_id: s for s in styles.styles}
    assert by_id["natural_lifestyle_photo"].photorealistic is True
    assert by_id["neon_arcade"].game_only is True
    assert by_id["retro_pixel"].game_only is True
    assert sum(1 for s in styles.styles if not s.game_only) == 8

    cta = loader.load_cta_presets()
    assert cta.min_white_text_contrast == 4.5
    assert {s.shape_id for s in cta.shapes} == {
        "pill",
        "angled_badge",
        "jelly_block",
        "beveled_3d_key",
        "neon_outline_tag",
    }
    assert {m.material_id for m in cta.materials} == {
        "matte_lacquer",
        "polished_resin",
        "brushed_metal",
        "neon_glass",
        "warm_glaze",
    }
    assert cta.geometry_slots["exact_160"].target_size == (970, 160)
    assert cta.geometry_slots["exact_160"].width_pct_range == (34.0, 38.0)
    assert cta.geometry_slots["exact_160"].height_pct_range == (61.0, 64.0)
    assert cta.geometry_slots["exact_160"].overlay_style == "foreground_ui_pill_overlay"
    assert "shelves" not in cta.geometry_slots["exact_160"].prompt_descriptor.lower()
    assert cta.geometry_slots["exact_265"].target_size == (970, 265)
    assert cta.geometry_slots["exact_625"].target_size == (970, 625)
    assert cta.geometry_slots["exact_500"].target_size == (975, 500)
    assert cta.prompt_budget.recommended_max_chars < cta.prompt_budget.hard_max_chars

    providers = loader.load_providers()
    prov_map = {p.provider_id: p for p in providers.providers}
    assert set(prov_map) == {"seedream55", "codex_native", "gpt_image_26", "nano_banana_3"}
    assert prov_map["seedream55"].supported_sizes["exact_160"] == (2910, 480)
    assert prov_map["gpt_image_26"].supported_sizes["exact_265"] == (1920, 832)
    assert prov_map["codex_native"].supported_sizes["exact_625"] == (970, 625)
    assert prov_map["nano_banana_3"].model_name == "nano-banana-3-grsai"
    assert prov_map["nano_banana_3"].geometry_mode == "exact_ratio"
    assert prov_map["nano_banana_3"].supported_sizes["exact_160"] == (2910, 480)
    assert prov_map["nano_banana_3"].fallback_safe_band_sizes["exact_160"] == (1920, 832)
    # 确认 providers.yaml 不含任何明文 API 密钥字段
    raw_providers_yaml = (CONFIG_DIR / "providers.yaml").read_text(encoding="utf-8")
    assert "sk-" not in raw_providers_yaml


def test_dynamic_category_hot_reload(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "config"
    shutil.copytree(CONFIG_DIR, cfg_dir, ignore=shutil.ignore_patterns("categories"))
    (cfg_dir / "categories").mkdir(parents=True, exist_ok=True)
    loader = ConfigLoader(cfg_dir)
    assert loader.load_categories() == {}

    cat_file = cfg_dir / "categories" / "sample_game.yaml"
    cat_file.write_text(
        """
category_id: sample_game
display_name: 示例游戏
family: game
description: 临时动态品类测试
is_game: true
allow_reward_copy: true
allow_cash_emoji: true
enabled: true
""",
        encoding="utf-8",
    )
    game_cat = loader.get_category("sample_game")
    assert game_cat.is_game is True
    assert len(loader.list_styles_for_category(game_cat)) == 10

    utility_file = cfg_dir / "categories" / "sample_util.yaml"
    utility_file.write_text(
        """
category_id: sample_util
display_name: 示例工具
family: utility
description: 非游戏品类过滤测试
is_game: false
enabled: true
""",
        encoding="utf-8",
    )
    util_cat = loader.get_category("sample_util")
    assert len(loader.list_styles_for_category(util_cat)) == 8
    assert util_cat.monetization_mode == "regular"
    assert util_cat.dual_world_mode == "unified"

    rich_file = cfg_dir / "categories" / "sample_rich.yaml"
    rich_file.write_text(
        """
category_id: sample_rich
display_name: 示例富字段品类
family: content
description: Option A 扩展字段校验
monetization_mode: reward
is_game: false
allow_reward_copy: true
allow_cash_emoji: true
allowed_styles: [modern_flat, miniature_3d]
brand_cta_hex: "#0F5FA8"
cta_palette: ["#0F5FA8", "#1E40AF", "#B45309"]
dual_world_mode: high_contrast_screen_vs_ambient
scenes:
  - scene_id: desk_daylight
    label: 日间桌面
    prompt_hint: bright tidy desk
    lighting: soft morning light
gameplay_contract:
  core_loop: preview_and_apply
forbidden_terms: ["guaranteed_cash"]
enabled: true
""",
        encoding="utf-8",
    )
    rich_cat = loader.get_category("sample_rich")
    assert rich_cat.monetization_mode == "reward"
    assert rich_cat.dual_world_mode == "high_contrast_screen_vs_ambient"
    assert rich_cat.brand_cta_hex == "#0F5FA8"
    assert len(rich_cat.scenes) == 1
    assert rich_cat.scenes[0].scene_id == "desk_daylight"
    assert [s.style_id for s in loader.list_styles_for_category(rich_cat)] == [
        "modern_flat",
        "miniature_3d",
    ]

    with pytest.raises(ConfigError):
        loader.get_category("nonexistent_category")


def test_vault_roundtrip_redaction_and_legacy_dpapi(tmp_path: Path) -> None:
    secret_str = "super-secret-token-value-123456"
    secret = RedactedSecret(secret_str)
    assert str(secret) == REDACTED_PLACEHOLDER
    assert repr(secret) == f"RedactedSecret({REDACTED_PLACEHOLDER})"
    assert f"{secret}" == REDACTED_PLACEHOLDER
    assert secret.reveal() == secret_str
    assert redact_text(f"err auth={secret_str}", [secret]) == f"err auth={REDACTED_PLACEHOLDER}"

    key = bytes(range(32))
    vault = Vault(tmp_path / "vault.enc", master_key=key)
    vault.set("seedream55.api_key", secret)
    assert vault.list_keys() == ["seedream55.api_key"]
    loaded = vault.get("seedream55.api_key")
    assert loaded is not None
    assert loaded == secret
    assert str(loaded) == REDACTED_PLACEHOLDER
    # 密文文件中不应出现明文
    assert secret_str.encode("utf-8") not in (tmp_path / "vault.enc").read_bytes()

    wrong_vault = Vault(tmp_path / "vault.enc", master_key=bytes(reversed(range(32))))
    with pytest.raises(VaultError):
        wrong_vault.get("seedream55.api_key")

    assert vault.delete("seedream55.api_key") is True
    assert vault.get("seedream55.api_key") is None

    # 验证旧版 PushLab DPAPI 信封兼容格式（通过 mock 解密函数离线校验）
    legacy_file = tmp_path / "legacy.dpapi"
    legacy_payload = json.dumps({"version": 1, "keys": {"text": " txt-key ", "image": "img-key"}}).encode(
        "utf-8"
    )
    fake_cipher = legacy_payload[::-1]
    legacy_file.write_bytes(LEGACY_PUSHLAB_DPAPI_MAGIC + fake_cipher)

    def _mock_unprotect(data: bytes, entropy: bytes | None) -> bytes:
        assert entropy == LEGACY_PUSHLAB_DPAPI_ENTROPY
        return data[::-1]

    unpacked = unprotect_pushlab_dpapi_file(legacy_file, unprotector=_mock_unprotect)
    assert str(unpacked["text"]) == REDACTED_PLACEHOLDER
    assert unpacked["text"].reveal() == "txt-key"
    assert unpacked["image"].reveal() == "img-key"


def test_http_client_post_no_replay_and_redaction() -> None:
    calls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.method)
        if request.method == "POST":
            raise httpx.ReadTimeout("timeout with bearer secret-tok-99999")
        if len(calls) == 1:
            raise httpx.ConnectError("transient failure")
        return httpx.Response(200, json={"ok": True})

    client = HttpClient(transport=httpx.MockTransport(_handler))
    try:
        resp = client.get("https://example.test/health", max_retries=1)
        assert resp.status_code == 200
        assert calls == ["GET", "GET"]

        with pytest.raises(ValidationBlockedError):
            client.request("POST", "https://example.test/gen", allow_retry=True)

        calls.clear()
        with pytest.raises(UncertainDispatchError) as exc_info:
            client.post_once(
                "https://example.test/gen",
                headers={"Authorization": RedactedSecret("Bearer secret-tok-99999")},
                json_body={"slot": "exact_625"},
            )
        assert calls == ["POST"]  # 严禁重放
        assert "secret-tok-99999" not in str(exc_info.value)
        assert REDACTED_PLACEHOLDER in str(exc_info.value)
    finally:
        client.close()


def test_d9_emoji_detection_and_idempotent_html_encoding() -> None:
    samples = [
        "Bonus 💰💵🪙",
        "Sparkle ✨ Party 🎉 Fire 🔥",
        "Family 👨‍👩‍👧‍👦 Hand 👍🏽 Flag 🇺🇸",
        "Heart ❤️ Keycap 1️⃣ Game 🎮 Doc 📄",
    ]
    for text in samples:
        assert contains_emoji(text) is True
        encoded_once = encode_emojis_to_html_entities_once(text)
        encoded_twice = encode_emojis_to_html_entities_once(encoded_once)
        assert encoded_once == encoded_twice
        assert "&amp;#" not in encoded_once
        assert html.unescape(encoded_once) == text

    assert contains_emoji("Plain ASCII 123 $100 ¥500 中文") is False
    assert extract_emojis("💰+$100=🪙") == ["💰", "🪙"]
    assert is_valid_emoji_sequence("🪙") is True
    assert is_valid_emoji_sequence("👨‍👩‍👧‍👦") is True
    assert is_valid_emoji_sequence("A") is False
    assert count_graphemes("A👨‍👩‍👧‍👦B🇺🇸") == 4


def test_sqlite_wal_9_tables_repos_ledger_and_cooldown(tmp_path: Path) -> None:
    db = DatabaseManager(tmp_path / "test.sqlite3")
    db.initialize()
    try:
        with db.read_conn() as ro_conn:
            tables = {
                row["name"]
                for row in ro_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            assert set(EXPECTED_TABLES) == tables
            # 只读连接应拒绝写入
            with pytest.raises(sqlite3.OperationalError):
                ro_conn.execute("DELETE FROM audit_logs")

        with db.write_tx() as w_conn:
            mode = w_conn.execute("PRAGMA journal_mode;").fetchone()[0]
            fk = w_conn.execute("PRAGMA foreign_keys;").fetchone()[0]
            assert str(mode).lower() == "wal"
            assert fk == 1

        # 1-4: 参考池 / 应用 / 快照 / 灵感信号
        pool_repo = ReferencePoolRepo(db)
        pool_repo.upsert(
            pool_id="pool-1",
            category_id="demo_utility",
            region_code="US",
            language_code="EN",
            display_name="US Utility Pool",
        )
        app_repo = ReferenceAppRepo(db)
        app_ev = ReferenceAppEvidence(
            app_id="app-1",
            title="Demo App",
            evidence=FourElementEvidence(hook="fast", visual_motif="clean desk"),
        )
        app_repo.upsert("pool-1", app_ev)
        assert len(app_repo.list_by_pool("pool-1")) == 1

        snap_repo = ReferenceSnapshotRepo(db)
        snap = snap_repo.save(
            ReferencePoolSnapshot(
                snapshot_id="snap-1",
                pool_id="pool-1",
                category_id="demo_utility",
                region_code="US",
                language_code="EN",
                apps=(app_ev,),
            )
        )
        assert snap_repo.get("snap-1").snapshot_hash == snap.snapshot_hash  # type: ignore[union-attr]

        sig_repo = InspirationSignalRepo(db)
        sig_repo.save(
            signal_id="sig-1",
            snapshot_id="snap-1",
            category_id="demo_utility",
            region_code="US",
            language_code="EN",
            pillar_id="speed",
            angle="one-tap scan",
        )
        assert len(sig_repo.list_by_snapshot("snap-1")) == 1

        # 5-6: 批次、意图与冷却账本查询
        batch_repo = CreativeBatchRepo(db)
        intent_repo = CreativeIntentRepo(db)
        for idx in range(1, 5):
            bid = f"batch-00{idx}"
            batch_repo.create(
                BatchPlan(
                    batch_id=bid,
                    run_id=f"run-00{idx}",
                    category_id="demo_utility",
                    region_code="US",
                    language_code="EN",
                    provider_id="seedream55",
                    set_count=1,
                    estimated_total_calls=4,
                ),
                gate=Gate0Summary(
                    batch_id=bid,
                    risk_tier="low",
                    status="approved",
                    provider_id="seedream55",
                    estimated_calls=4,
                    category_id="demo_utility",
                    language_code="EN",
                    set_count=1,
                ),
            )
            intent_repo.save(
                _make_intent(
                    intent_id=f"intent-00{idx}",
                    batch_id=bid,
                    scene_hash=f"scene-{idx}",
                    created_at=f"2026-12-31T0{idx}:00:00+00:00",
                )
            )
        recent = intent_repo.recent_for_cooldown("demo_utility", "EN", recent_batches=2)
        assert [i.batch_id for i in recent] == ["batch-004", "batch-003"]
        excluded = intent_repo.recent_for_cooldown(
            "demo_utility", "EN", recent_batches=2, exclude_batch_id="batch-004"
        )
        assert [i.batch_id for i in excluded] == ["batch-003", "batch-002"]

        # 7: DispatchLedger 原子占位与防重放
        ledger_repo = DispatchLedgerRepo(db)
        lid = ledger_repo.reserve(
            run_id="run-004",
            intent_id="intent-004",
            spec_key="exact_625",
            provider_id="seedream55",
            request_fingerprint="fp-1",
        )
        assert lid > 0
        with pytest.raises(ValidationBlockedError):
            ledger_repo.reserve(
                run_id="run-004",
                intent_id="intent-004",
                spec_key="exact_625",
                provider_id="seedream55",
            )
        ledger_repo.mark_submitted(lid, remote_request_id="req-abc")
        ledger_repo.mark_succeeded(lid, http_status=200)
        assert ledger_repo.count_for_intent("run-004", "intent-004") == 1
        assert ledger_repo.get_entry("run-004", "intent-004", "exact_625")["status"] == "succeeded"  # type: ignore[index]

        # 8: DeliveryAsset
        asset_repo = DeliveryAssetRepo(db)
        asset_repo.save(
            FinalizedAsset(
                asset_id="asset-1",
                intent_id="intent-004",
                batch_id="batch-004",
                spec_key="exact_625",
                provider_id="seedream55",
                file_path="output/demo/625.png",
                width=970,
                height=625,
                file_size_bytes=12345,
                sha256="a" * 64,
                observations=(
                    PixelObservation(spec_key="exact_625", check_id="size_ok", passed=True),
                ),
            )
        )
        assert len(asset_repo.list_by_batch("batch-004")) == 1

        # 9: AuditLog 自动脱敏
        audit_repo = AuditLogRepo(db)
        audit_repo.write(
            batch_id="batch-004",
            event_type="dispatch_check",
            payload={
                "provider": "seedream55",
                "api_key": "raw-should-hide",
                "nested": {"authorization": "Bearer xyz"},
                "wrapped": RedactedSecret("hidden-val"),
            },
        )
        logs = audit_repo.list_by_batch("batch-004")
        assert len(logs) == 1
        logged_payload = json.loads(logs[0]["payload_json"])
        assert logged_payload["api_key"] == REDACTED_PLACEHOLDER
        assert logged_payload["nested"]["authorization"] == REDACTED_PLACEHOLDER
        assert logged_payload["wrapped"] == REDACTED_PLACEHOLDER

        # 验证跨线程只读连接池正常工作
        results: list[int] = []

        def _worker() -> None:
            with db.read_conn() as conn:
                results.append(conn.execute("SELECT COUNT(*) FROM creative_intents").fetchone()[0])

        t = threading.Thread(target=_worker)
        t.start()
        t.join(timeout=5.0)
        assert results == [4]
    finally:
        db.close_all()
