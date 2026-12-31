"""PushLab v2 Wave 2 端到端集成测试（全 Mock，零真实付费 HTTP POST）。"""

from __future__ import annotations

from collections.abc import Sequence
import json
from pathlib import Path
import shutil
from typing import Any

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from pushlab2.api.app import create_app
from pushlab2.cli.main import main as cli_main
from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    CanvasCapabilities,
    CategorySpec,
    CreativeIntent,
    CtaPresetsConfig,
    FinalizedAsset,
    FinalizedSetResult,
    FourElementEvidence,
    ProviderConfigSpec,
    ProviderHealthReport,
    RawGenerationResult,
    ReferenceAppEvidence,
    ReferencePoolSnapshot,
    RenderedPromptSet,
    StyleSpec,
    sha256_hex,
)
from pushlab2.core.errors import EXIT_OK, EXIT_VALIDATION_BLOCKED, EXIT_WAITING_HUMAN, WaitingHumanError
from pushlab2.core.vault import Vault
from pushlab2.pipeline.orchestrator import PipelineOrchestrator
from pushlab2.providers.base import (
    TARGET_SIZES,
    compute_file_sha256,
    make_asset_id,
    verify_upstream_binding,
)
from pushlab2.providers.registry import ProviderRegistry
from pushlab2.storage.db import DatabaseManager

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_CONFIG_DIR = REPO_ROOT / "config"


def _make_png(path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=color)
    img.save(path, format="PNG")
    return path


class _MockImageProviderPlugin:
    """实现 ImageProviderPlugin 协议的零计费 Mock 插件（覆盖 seedream55 / codex_native）。"""

    def __init__(self, config: ProviderConfigSpec, *, color_seed: int = 0) -> None:
        self.provider_id = config.provider_id
        self.config = config
        self._color_seed = color_seed
        self.execute_calls: list[tuple[str, str]] = []

    def capabilities(self) -> CanvasCapabilities:
        return CanvasCapabilities(
            provider_id=self.provider_id,
            geometry_mode=self.config.geometry_mode,
            supported_sizes=dict(self.config.supported_sizes),
            supports_custom_dimensions=self.config.supports_custom_dimensions,
            supports_master_reference=self.config.supports_master_reference,
            max_calls_per_set=self.config.max_calls_per_set,
        )

    def health_check(self, *, vault: Any = None) -> ProviderHealthReport:
        del vault
        return ProviderHealthReport(
            provider_id=self.provider_id,
            healthy=True,
            configured=True,
            status="ok",
            message=f"Mock {self.provider_id} ready",
        )

    def render_prompts(
        self,
        intent: CreativeIntent,
        snapshot: ReferencePoolSnapshot,
        *,
        category: CategorySpec | Any = None,
        style_spec: StyleSpec | None = None,
        cta_presets: CtaPresetsConfig | None = None,
    ) -> RenderedPromptSet:
        from pushlab2.core.contracts import PromptSlot, RenderedPromptSpec

        del category, style_spec, cta_presets
        verify_upstream_binding(intent, snapshot)
        stub_specs = tuple(
            RenderedPromptSpec(
                spec_key=sk,
                slot=PromptSlot(
                    spec_key=sk,
                    role="master" if sk == "exact_625" else "derived_wide",
                    target_size=sz,
                    render_size=sz,
                    geometry_mode=self.config.geometry_mode,
                ),
                prompt_text=f"mock {sk}",
                char_count=len(f"mock {sk}"),
                references_master=sk != "exact_625",
            )
            for sk, sz in TARGET_SIZES.items()
        )
        return RenderedPromptSet(
            intent_id=intent.intent_id,
            provider_id=self.provider_id,
            specs=stub_specs,
            intent_fingerprint=intent.fingerprint,
        )

    def execute_set(
        self,
        prompt_set: RenderedPromptSet,
        *,
        run_id: str,
        output_dir: Path,
        ledger: Any,
        vault: Any = None,
        master_reference_paths: Sequence[str | Path] = (),
        intent: CreativeIntent | None = None,
        snapshot: ReferencePoolSnapshot | None = None,
    ) -> list[RawGenerationResult]:
        del vault, master_reference_paths, snapshot
        output_dir.mkdir(parents=True, exist_ok=True)
        set_idx = intent.set_index if intent is not None else 1
        results: list[RawGenerationResult] = []
        allowed_keys = [sp.spec_key for sp in prompt_set.specs] if prompt_set.specs else list(TARGET_SIZES.keys())
        for idx, spec_key in enumerate(allowed_keys):
            size = TARGET_SIZES[spec_key]
            ledger_id = ledger.reserve(
                run_id=run_id,
                intent_id=prompt_set.intent_id,
                spec_key=spec_key,
                provider_id=self.provider_id,
                request_fingerprint=sha256_hex(f"{run_id}:{prompt_set.intent_id}:{spec_key}"),
            )
            ledger.mark_submitted(ledger_id, remote_request_id=f"mock_{set_idx}_{idx}")
            color = (
                (40 + set_idx * 15 + self._color_seed * 20) % 250,
                (90 + idx * 35) % 250,
                (140 + set_idx * 10 + idx * 20) % 250,
            )
            raw_path = _make_png(output_dir / f"{spec_key}.png", size, color)
            ledger.mark_succeeded(ledger_id, remote_request_id=f"mock_{set_idx}_{idx}", http_status=200)
            self.execute_calls.append((prompt_set.intent_id, spec_key))
            results.append(
                RawGenerationResult(
                    run_id=run_id,
                    intent_id=prompt_set.intent_id,
                    provider_id=self.provider_id,
                    spec_key=spec_key,
                    local_path=str(raw_path),
                    width=size[0],
                    height=size[1],
                    sha256=compute_file_sha256(raw_path),
                    remote_request_id=f"mock_{set_idx}_{idx}",
                )
            )
        return results

    def finalize_set(
        self,
        raw_results: Sequence[RawGenerationResult],
        *,
        intent: CreativeIntent,
        output_dir: Path,
    ) -> FinalizedSetResult:
        output_dir.mkdir(parents=True, exist_ok=True)
        assets: list[FinalizedAsset] = []
        for raw in raw_results:
            target_size = TARGET_SIZES[raw.spec_key]
            dest = output_dir / f"{raw.spec_key}.png"
            shutil.copy2(raw.local_path, dest)
            assets.append(
                FinalizedAsset(
                    asset_id=make_asset_id(intent.batch_id, intent.intent_id, raw.spec_key),
                    intent_id=intent.intent_id,
                    batch_id=intent.batch_id,
                    spec_key=raw.spec_key,
                    provider_id=self.provider_id,
                    file_path=str(dest),
                    width=target_size[0],
                    height=target_size[1],
                    file_size_bytes=dest.stat().st_size,
                    sha256=compute_file_sha256(dest),
                    observations=(),
                )
            )
        return FinalizedSetResult(
            intent_id=intent.intent_id,
            batch_id=intent.batch_id,
            provider_id=self.provider_id,
            assets=tuple(assets),
            observations=(),
            all_blocking_ok=True,
        )


def _build_sandbox(
    tmp_path: Path,
    *,
    register_mocks: bool = True,
) -> tuple[PipelineOrchestrator, dict[str, _MockImageProviderPlugin]]:
    project_root = tmp_path / "proj"
    data_dir = project_root / "data"
    ref_dir = data_dir / "reference_media" / "flight_landing"
    output_dir = project_root / "output"
    data_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    ref_img_1 = _make_png(ref_dir / "shot_01.png", (640, 360), (20, 80, 160))
    ref_img_2 = _make_png(ref_dir / "shot_02.png", (640, 360), (60, 110, 190))

    config_loader = ConfigLoader(REAL_CONFIG_DIR)
    db = DatabaseManager(data_dir / "pushlab2.sqlite")
    db.initialize()
    vault = Vault(data_dir / "vault.enc", master_key=b"0123456789abcdef0123456789abcdef")
    # 写入 grsai_default 以验证 nano_banana_3 只读回退逻辑（使用合成假值，绝非真实密钥）
    vault.set("grsai_default.api_key", "synthetic-test-placeholder-value-not-real")
    vault.set("grsai_default.base_url", "https://example.invalid/v1")

    registry = ProviderRegistry(config_loader)
    mock_plugins: dict[str, _MockImageProviderPlugin] = {}
    if register_mocks:
        for idx, pid in enumerate(("seedream55", "codex_native", "gpt_image_26")):
            def _make_factory(seed: int) -> Any:
                def _factory(config: ProviderConfigSpec, **_kwargs: Any) -> _MockImageProviderPlugin:
                    plugin = mock_plugins.get(config.provider_id)
                    if plugin is None:
                        plugin = _MockImageProviderPlugin(config, color_seed=seed)
                        mock_plugins[config.provider_id] = plugin
                    return plugin

                return _factory

            registry.register_factory(pid, _make_factory(idx))

    orch = PipelineOrchestrator(
        project_root=project_root,
        config_dir=REAL_CONFIG_DIR,
        db_path=data_dir / "pushlab2.sqlite",
        vault_path=data_dir / "vault.enc",
        output_root=output_dir,
        reference_media_root=data_dir / "reference_media",
        config_loader=config_loader,
        db=db,
        vault=vault,
        registry=registry,
    )

    orch.pool_repo.upsert(
        pool_id="pool_flight_en",
        category_id="flight_landing",
        region_code="US",
        language_code="EN",
        display_name="Flight Landing Test Pool",
        source_kind="test",
        metadata={"monetization_mode": "regular"},
    )
    orch.app_repo.upsert(
        "pool_flight_en",
        ReferenceAppEvidence(
            app_id="app_flight_1",
            package_name="com.example.flight",
            title="Sky Runway Sim",
            region_code="US",
            evidence=FourElementEvidence(
                hook="Touch down smoothly on coastal runways",
                visual_motif="Golden hour cockpit approach over ocean runway",
                proof_point="Realistic landing flaps and glide slope",
                action_cue="Land Now",
            ),
            metadata={
                "category_id": "flight_landing",
                "monetization_mode": "regular",
                "legacy_status": "active",
                "local_media_paths": [str(ref_img_1), str(ref_img_2)],
            },
        ),
    )
    return orch, mock_plugins


def test_full_e2e_12_sets_seedream_and_codex_and_gates(tmp_path: Path) -> None:
    orch, mocks = _build_sandbox(tmp_path)
    events: list[tuple[str, dict[str, Any]]] = []
    orch.set_event_callback(lambda et, pl: events.append((et, pl)))

    # 1. 冻结 Stage 2 参考池快照
    frozen = orch.freeze_snapshot(
        pool_id="pool_flight_en",
        category_id="flight_landing",
        region_code="US",
        language_code="EN",
        validate_files_exist=True,
    )
    assert frozen.snapshot_fingerprint
    assert len(frozen.master_reference_paths) >= 1

    # 2. 规划 12 套 Stage 3 批次，并强制注入一处重复标题以验证 AutoRepairRecord 落库 audit_logs
    plan_res = orch.plan_batch(
        category_id="flight_landing",
        language_code="EN",
        set_count=12,
        provider_id="seedream55",
        snapshot_id=frozen.snapshot_id,
        use_llm_director=False,
        auto_refresh_signals=False,
        copy_seed_overrides={
            1: {"headline": "Duplicate Sky Title"},
            2: {"headline": "Duplicate Sky Title"},
        },
    )
    batch_id = plan_res["batch_id"]
    assert plan_res["set_count"] == 12
    assert len(plan_res["intents"]) == 12
    assert plan_res["diversity_report"]["set_count"] == 12
    assert plan_res["gate0"]["max_total_posts"] == 12 * 4
    assert len(plan_res["auto_repairs"]) >= 1

    audit_repairs = [
        e for e in orch.audit_repo.list_by_batch(batch_id) if e.get("event_type") == "auto_repair"
    ]
    assert len(audit_repairs) == len(plan_res["auto_repairs"])

    # 3. Gate 0 拦截：未确认 confirm_gate0 -> WaitingHumanError (exit 10)
    with pytest.raises(WaitingHumanError) as exc_info:
        orch.generate_batch(batch_id, provider_id="seedream55", confirm_gate0=False)
    assert exc_info.value.exit_code == EXIT_WAITING_HUMAN
    assert "seedream55" not in mocks  # 严禁发起任何付费/mock POST

    # 4. manual_prompt_review=True -> 即使 confirm_gate0=True 也必须暂停 (exit 10)
    with pytest.raises(WaitingHumanError) as exc_review:
        orch.generate_batch(
            batch_id,
            provider_id="seedream55",
            confirm_gate0=True,
            manual_prompt_review=True,
        )
    assert exc_review.value.exit_code == EXIT_WAITING_HUMAN
    assert "seedream55" not in mocks

    # 5. 使用 Mock seedream55 并发生成 12 套并自动导出 Stage 5 交付包
    gen_res = orch.generate_batch(
        batch_id,
        provider_id="seedream55",
        confirm_gate0=True,
        overlay_cta=False,
        max_workers=3,
        auto_export=True,
    )
    assert gen_res["status"] == "exported"
    assert gen_res["set_count"] == 12
    assert len(mocks["seedream55"].execute_calls) == 12 * 4
    assert len(orch.ledger_repo.list_for_run(plan_res["run_id"])) == 12 * 4

    export_dir = Path(gen_res["export"]["export_dir"])
    assert export_dir.is_dir()
    assert (export_dir / "preview.html").is_file()
    assert (export_dir / "文案库.xlsx").is_file()
    assert (export_dir / "export_manifest.json").is_file()
    assert (export_dir / "delivery_bundle.json").is_file()
    png_files = sorted(export_dir.glob("*.png"))
    assert len(png_files) == 12 * 4

    # 核验 4 规格真实尺寸
    for slot_code, expected_size in (("01", (970, 160)), ("02", (970, 265)), ("03", (970, 625)), ("04", (975, 500))):
        matched = [p for p in png_files if p.name.endswith(f"-{slot_code}.png")]
        assert len(matched) == 12
        with Image.open(matched[0]) as im:
            assert im.size == expected_size

    # 6. 再用第二个批次验证 Mock codex_native 路径
    plan_codex = orch.plan_batch(
        category_id="flight_landing",
        language_code="EN",
        set_count=2,
        provider_id="codex_native",
        snapshot_id=frozen.snapshot_id,
        use_llm_director=False,
        auto_refresh_signals=False,
    )
    gen_codex = orch.generate_batch(
        plan_codex["batch_id"],
        provider_id="codex_native",
        confirm_gate0=True,
        auto_export=True,
    )
    assert gen_codex["status"] == "exported"
    assert gen_codex["set_count"] == 2
    assert len(mocks["codex_native"].execute_calls) == 2 * 4
    assert any(et == "done" for et, _ in events)

    # 7. nano_banana_3 只读 Vault 回退探测（不发付费维度请求，不泄露凭据）
    probe = orch.probe_provider("nano_banana_3", live_dimensions=False)
    assert probe["provider_id"] == "nano_banana_3"
    assert probe["configured"] is True
    assert probe["status"] == "ok"
    assert probe["healthy"] is True
    assert probe["vault_fallback_used"] is True
    assert "synthetic-test-placeholder-value-not-real" not in json.dumps(probe)


def test_fastapi_endpoints_and_security_guards(tmp_path: Path) -> None:
    orch, _mocks = _build_sandbox(tmp_path)
    app = create_app(orch)
    client = TestClient(app)

    # 静态首页与 JS
    r_index = client.get("/")
    assert r_index.status_code == 200
    assert "PushLab v2" in r_index.text
    assert client.get("/static/app.js").status_code == 200

    # 健康检查 / 品类热重载 / 参考池 / 引擎
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    health_data = r_health.json()
    assert health_data["status"] == "ok"
    assert health_data["category_count"] >= 1
    assert health_data["pool_count"] == 1
    assert "synthetic-test-placeholder-value-not-real" not in r_health.text

    r_cats = client.get("/api/categories?reload=true")
    assert r_cats.status_code == 200
    assert any(c["category_id"] == "flight_landing" for c in r_cats.json()["categories"])

    r_pools = client.get("/api/pools?category_id=flight_landing")
    assert r_pools.status_code == 200
    pools_data = r_pools.json()["pools"]
    assert len(pools_data) == 1
    sample_thumb = pools_data[0]["apps"][0]["local_media_paths"][0]

    # 参考图安全回放 & 路径穿越拦截
    assert client.get("/api/reference-media", params={"path": sample_thumb}).status_code == 200
    assert client.get("/api/reference-media/flight_landing/shot_01.png").status_code == 200
    assert client.get("/api/reference-media", params={"path": "../../pyproject.toml"}).status_code == 400
    assert client.get("/api/reference-media", params={"path": str(REPO_ROOT / "pyproject.toml")}).status_code == 400

    # 引擎列表与探活
    r_provs = client.get("/api/providers")
    assert r_provs.status_code == 200
    prov_ids = {p["provider_id"] for p in r_provs.json()["providers"]}
    assert {"seedream55", "codex_native", "gpt_image_26", "nano_banana_3"}.issubset(prov_ids)

    r_probe = client.post("/api/providers/nano_banana_3/probe", json={"live_dimensions": False})
    assert r_probe.status_code == 200
    assert r_probe.json()["vault_fallback_used"] is True

    # 冻结快照 -> 规划批次 -> Gate 0 拦截(409) -> 确认生成(200) -> 导出/媒体读取
    r_snap = client.post(
        "/api/pools/snapshot",
        json={"pool_id": "pool_flight_en", "category_id": "flight_landing", "language_code": "EN"},
    )
    assert r_snap.status_code == 200
    snap_id = r_snap.json()["snapshot_id"]

    r_plan = client.post(
        "/api/batches/plan",
        json={
            "category_id": "flight_landing",
            "language_code": "EN",
            "set_count": 2,
            "provider_id": "seedream55",
            "snapshot_id": snap_id,
            "use_llm_director": False,
            "auto_refresh_signals": False,
        },
    )
    assert r_plan.status_code == 200
    batch_id = r_plan.json()["batch_id"]

    r_gate_block = client.post(
        f"/api/batches/{batch_id}/generate",
        json={"provider_id": "seedream55", "confirm_gate0": False},
    )
    assert r_gate_block.status_code == 409
    assert r_gate_block.json()["exit_code"] == EXIT_WAITING_HUMAN

    r_gen = client.post(
        f"/api/batches/{batch_id}/generate",
        json={"provider_id": "seedream55", "confirm_gate0": True},
    )
    assert r_gen.status_code == 200
    assert r_gen.json()["status"] == "exported"

    r_detail = client.get(f"/api/batches/{batch_id}")
    assert r_detail.status_code == 200
    detail = r_detail.json()
    assert detail["ledger_count"] == 8
    assert detail["manifest"] is not None

    assert client.get(f"/api/media/{batch_id}/preview.html").status_code == 200
    assert client.get(f"/api/media/{batch_id}/export_manifest.json").status_code == 200
    assert client.get(f"/api/media/{batch_id}/../../pyproject.toml").status_code in {400, 404}

    # SSE 单事件烟雾测试
    with client.stream("GET", "/api/events?max_events=1") as stream_resp:
        assert stream_resp.status_code == 200
        body = "".join(stream_resp.iter_text())
        assert "event: log" in body


def test_cli_json_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    orch, _mocks = _build_sandbox(tmp_path)

    rc = cli_main(["health", "--json"], orchestrator=orch)
    assert rc == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["exit_code"] == EXIT_OK
    assert payload["data"]["pool_count"] == 1

    rc_plan = cli_main(
        ["--json", "plan", "--category-id", "flight_landing", "--language", "EN", "--set-count", "2"],
        orchestrator=orch,
    )
    assert rc_plan == EXIT_OK
    plan_payload = json.loads(capsys.readouterr().out)
    batch_id = plan_payload["data"]["batch_id"]

    # Gate 0 未确认 -> exit 10
    rc_wait = cli_main(["generate", "--batch-id", batch_id, "--json"], orchestrator=orch)
    assert rc_wait == EXIT_WAITING_HUMAN
    wait_payload = json.loads(capsys.readouterr().out)
    assert wait_payload["ok"] is False
    assert wait_payload["exit_code"] == EXIT_WAITING_HUMAN

    # manual_prompt_review -> exit 10
    rc_rev = cli_main(
        ["generate", "--batch-id", batch_id, "--confirm-gate0", "--manual-prompt-review", "--json"],
        orchestrator=orch,
    )
    assert rc_rev == EXIT_WAITING_HUMAN
    capsys.readouterr()

    # 未知品类 -> exit 20
    rc_bad = cli_main(
        ["plan", "--category-id", "nonexistent_category_xyz", "--json"],
        orchestrator=orch,
    )
    assert rc_bad == EXIT_VALIDATION_BLOCKED
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["exit_code"] == EXIT_VALIDATION_BLOCKED

    # probe-provider -> exit 0 & 零明文泄露
    rc_probe = cli_main(["probe-provider", "--provider", "nano_banana_3", "--json"], orchestrator=orch)
    assert rc_probe == EXIT_OK
    probe_raw = capsys.readouterr().out
    assert "synthetic-test-placeholder-value-not-real" not in probe_raw


def test_prompt_batch_jaccard_dedup() -> None:
    from pushlab2.core.config_loader import ConfigLoader
    from pushlab2.providers.prompt_specs import lint_and_repair_prompt_batch, render_nano_banana_prompt_set
    from pushlab2.stages.intent_builder import build_creative_intents
    from pushlab2.stages.reference_pool import build_reference_pool_snapshot
    from pushlab2.core.contracts import FourElementEvidence, ReferenceAppEvidence

    cfg_root = Path(__file__).resolve().parents[1] / "config"
    loader = ConfigLoader(cfg_root)
    cat = loader.get_category("wallpaper")
    reg = loader.get_region("US")
    cta = loader.load_cta_presets()
    styles = {s.style_id: s for s in loader.load_styles().styles}
    app = ReferenceAppEvidence(
        app_id="wp_dd_1",
        title="DD WP",
        summary="4K",
        evidence=FourElementEvidence(hook="h", visual_motif="m", proof_point="p", action_cue="a"),
        metadata={"category_id": "wallpaper", "monetization_mode": "regular", "screenshot_paths": ["/ref/1.png"]},
    )
    snap = build_reference_pool_snapshot("pool_dd", cat, reg, primary_app=app).snapshot
    built = build_creative_intents(batch_id="dd_b", category=cat, region=reg, snapshot=snap, config_loader=loader, set_count=2)
    # 人为将两套 Prompt 设为高度重合以触发跨套去重自动修复
    p0, _ = render_nano_banana_prompt_set(
        built.intents[0], snap, category=cat, style_spec=styles[built.intents[0].style_id], cta_presets=cta
    )
    p1 = p0.model_copy(update={"intent_id": built.intents[1].intent_id})
    deduped, repairs = lint_and_repair_prompt_batch([p0, p1], built.intents, max_jaccard=0.55)
    assert len(repairs) == 1
    assert repairs[0].rule_id == "batch_prompt_jaccard_high"
    assert "Visual variation:" in deduped[1].specs[0].prompt_text


def test_master_first_expand_and_signals_api_e2e(tmp_path: Path) -> None:
    from fastapi.testclient import TestClient
    from pushlab2.api.app import create_app

    orch, mocks = _build_sandbox(tmp_path)
    frozen = orch.freeze_snapshot(
        pool_id="pool_flight_en",
        category_id="flight_landing",
        region_code="US",
        language_code="EN",
        validate_files_exist=True,
    )
    plan_res = orch.plan_batch(
        category_id="flight_landing",
        language_code="EN",
        set_count=2,
        provider_id="seedream55",
        snapshot_id=frozen.snapshot_id,
        execution_mode="master_first",
        use_llm_director=False,
        auto_refresh_signals=False,
    )
    batch_id = plan_res["batch_id"]
    assert plan_res["gate0"]["max_total_posts"] == 2  # master_first: 1 POST/set

    # 生成阶段默认不得把 snapshot 原始截图塞给 execute_set
    mf_res = orch.generate_batch(
        batch_id,
        provider_id="seedream55",
        confirm_gate0=True,
        execution_mode="master_first",
    )
    assert mf_res["status"] == "masters_ready"
    assert len(mf_res["masters"]) == 2
    assert len(mocks["seedream55"].execute_calls) == 2

    # 校验 signals API 路由可用
    app = create_app(orchestrator=orch)
    client = TestClient(app)
    r_ing = client.post(
        "/api/signals/ingest",
        json={
            "category_id": "flight_landing",
            "region_code": "US",
            "language_code": "EN",
            "records": [{"title": "Jet Stream Trend", "summary": "Dynamic runway sunset hues", "source_kind": "news"}],
        },
    )
    assert r_ing.status_code == 200
    assert r_ing.json()["ingested_count"] == 1
    r_list = client.get("/api/signals", params={"category_id": "flight_landing", "region_code": "US", "active_only": True})
    assert r_list.status_code == 200
    assert r_list.json()["count"] >= 1
    r_ref = client.post(
        "/api/signals/refresh",
        json={"category_id": "flight_landing", "region_code": "US", "language_code": "EN", "allow_network": False},
    )
    assert r_ref.status_code == 200
