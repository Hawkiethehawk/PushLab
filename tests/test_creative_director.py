"""混合双轨创意总监（gpt-6.2-sol-dn 1 次批量 JSON + 单套/整批无痛回退）与风格舞台测试。"""

from __future__ import annotations

import json
from pathlib import Path
import re

import httpx

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import FourElementEvidence, ReferenceAppEvidence
from pushlab2.core.http_client import HttpClient
from pushlab2.core.vault import Vault
from pushlab2.stages.intent_builder import build_creative_intents
from pushlab2.stages.reference_pool import build_reference_pool_snapshot

CONFIG_ROOT = Path(__file__).resolve().parents[1] / "config"


def _make_snapshot(loader: ConfigLoader):
    cat = loader.get_category("wallpaper")
    reg = loader.get_region("US")
    app = ReferenceAppEvidence(
        app_id="wp_dir_1",
        title="Dir Wallpapers",
        summary="4K neon art",
        evidence=FourElementEvidence(
            hook="Crisp 4K styles",
            visual_motif="neon city glass reflections",
            proof_point="daily curated drops",
            action_cue="Get 4K",
        ),
        metadata={"category_id": "wallpaper", "monetization_mode": "regular", "screenshot_paths": ["/ref/wp1.png"]},
    )
    return cat, reg, build_reference_pool_snapshot("pool_dir", cat, reg, primary_app=app).snapshot


def test_hybrid_director_single_batched_llm_call_and_partial_fallback(tmp_path: Path) -> None:
    loader = ConfigLoader(CONFIG_ROOT)
    cat, reg, snap = _make_snapshot(loader)
    vault = Vault(tmp_path / "v.enc", master_key_file=tmp_path / "v.key")
    vault.set("grsai_default.base_url", "https://mock-gw.local/v1")
    vault.set("grsai_default.api_key", "sk-mock")

    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        body = json.loads(req.content.decode("utf-8"))
        assert body["model"] == "gpt-6.2-sol-dn"
        # 故意只返回前 2 套，验证第 3–10 套自动无痛回退本地风格舞台确定性引擎
        sets = [
            {
                "set_index": 1,
                "background_stage": "dynamic coral-gold pop-art stage with radial halftone rays and bold diagonal ribbons",
                "hero_scene_detail": "electric 4K sapphire skyline bridge reflecting amber neon lights",
                "lighting_palette_note": "crisp comic-poster spotlighting with warm coral vs electric blue contrast",
                "headline_906": "Bold 4K Pop Energy ⚡",
                "cta_label": "Get 4K",
                "push_901": {"title": "Fresh pop drop ⚡", "body": "Upgrade your screen with bold 4K city reflections today."},
                "push_902": {"title": "Vibrant new lock screen", "body": "Explore radial neon artwork crafted for crisp clarity."},
                "push_903": {"title": "One tap to bright style", "body": "Preview today's standout 4K wallpaper picks."},
            },
            {
                "set_index": 2,
                "background_stage": "iridescent frosted-glass 3D arches with turquoise prism caustics and floating ribbons",
                "hero_scene_detail": "vivid 4K molten amber sunset clouds over a mirror lake",
                "lighting_palette_note": "studio global illumination with teal caustic sheen against molten gold screen",
                "headline_906": "Prism Glow Unlocked ✨",
                "cta_label": "See Walls",
                "push_901": {"title": "Sunset prism drop ✨", "body": "Try a glowing 4K cloud horizon on your display."},
                "push_902": {"title": "Refined 3D glass look", "body": "Crisp color depth makes every unlock stand out."},
                "push_903": {"title": "Fresh daily style", "body": "Open now for curated 4K visual themes."},
            },
        ]
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps({"sets": sets})}}]})

    client = HttpClient(transport=httpx.MockTransport(handler))
    try:
        built = build_creative_intents(
            batch_id="batch_dir_test",
            category=cat,
            region=reg,
            snapshot=snap,
            config_loader=loader,
            set_count=10,
            use_llm_director=True,
            auto_refresh_signals=False,
            http_client=client,
            vault=vault,
        )
        # 10 套仅触发 1 次 LLM 批量调用！
        assert calls == 1
        assert len(built.intents) == 10
        assert built.intents[0].dual_world.creative_source == "llm_director"
        assert built.intents[1].dual_world.creative_source == "llm_director"
        assert built.intents[2].dual_world.creative_source == "deterministic"
        assert "radial halftone rays" in built.intents[0].dual_world.background_stage
        assert "muted" not in built.intents[0].dual_world.background_stage.lower()
        assert "drab" not in built.intents[0].dual_world.background_stage.lower()
        for it in built.intents:
            assert it.dual_world.camera_framing != ""
            assert it.dual_world.subject_mode != ""
            assert it.dual_world.background_stage != ""
            assert not re.search(r"\bv\d{2}\b", it.copy_906.headline)
    finally:
        client.close()


def test_director_timeout_falls_back_cleanly_to_style_stage(tmp_path: Path) -> None:
    loader = ConfigLoader(CONFIG_ROOT)
    cat, reg, snap = _make_snapshot(loader)
    vault = Vault(tmp_path / "v2.enc", master_key_file=tmp_path / "v2.key")
    vault.set("grsai_default.base_url", "https://mock-gw.local/v1")
    vault.set("grsai_default.api_key", "sk-mock")

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated timeout", request=req)

    client = HttpClient(transport=httpx.MockTransport(boom))
    try:
        built = build_creative_intents(
            batch_id="batch_fb_test",
            category=cat,
            region=reg,
            snapshot=snap,
            config_loader=loader,
            set_count=4,
            use_llm_director=True,
            auto_refresh_signals=False,
            http_client=client,
            vault=vault,
        )
        assert len(built.intents) == 4
        assert all(it.dual_world.creative_source == "deterministic" for it in built.intents)
        # 确定性回退也必须携带 styles.yaml 风格舞台语言（不再是灰桌面）
        assert any("halftone" in it.dual_world.background_stage.lower() or "arches" in it.dual_world.background_stage.lower() or "wash" in it.dual_world.background_stage.lower() for it in built.intents)
    finally:
        client.close()
