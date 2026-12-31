"""DP-5 CodexNativePlugin 单元测试（零付费调用，全量 Mock）。"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Any
from urllib.error import URLError

from PIL import Image
import pytest

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    BatchPlan,
    CategorySpec,
    Copy906Spec,
    CreativeIntent,
    DiversitySignature,
    DualWorldSpec,
    PillarTrace,
    PixelObservation,
    ReferenceAppEvidence,
    ReferencePoolSnapshot,
)
from pushlab2.core.errors import UncertainDispatchError, ValidationBlockedError
from pushlab2.providers.base import ImageProviderPlugin, TARGET_SIZES
from pushlab2.providers.ledger import DispatchLedger, LedgerStatus
from pushlab2.providers.plugins.codex_native import (
    NATIVE_3_TO_1_SIZE,
    CodexAccountPool,
    CodexAccountRecord,
    CodexConversationResult,
    CodexConversationTrace,
    CodexNativePlugin,
    build_plugin,
    discover_magpie_codex_accounts,
    isolated_account_runtime,
    parse_codex_jsonl_stream,
    parse_quota_exhaustion,
    redact_secret_text,
    verify_codex_delivery,
)
from pushlab2.storage.db import DatabaseManager
from pushlab2.storage.repos import CreativeBatchRepo, CreativeIntentRepo, DispatchLedgerRepo

REPO_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = REPO_ROOT / "src" / "pushlab2" / "providers" / "plugins" / "codex_native"


class _BoundIntent(CreativeIntent):
    """测试用带上游血缘字段的不可变 CreativeIntent 子类。"""

    inspiration_run_id: str = "insp_run_001"
    snapshot_fingerprint: str = ""


def _make_snapshot(category_id: str = "wallpaper", region: str = "US", language: str = "EN") -> ReferencePoolSnapshot:
    snap = ReferencePoolSnapshot(
        snapshot_id=f"snap_{category_id}",
        pool_id=f"pool_{category_id}",
        category_id=category_id,
        region_code=region,
        language_code=language,
        apps=(
            ReferenceAppEvidence(
                app_id="app_1",
                package_name="com.example.demo",
                title="Demo Reference App",
            ),
        ),
    )
    return snap.with_hash()


def _make_intent(
    snapshot: ReferencePoolSnapshot,
    *,
    category_id: str = "wallpaper",
    headline: str = "Glow Up Your Screen ✨",
    cta_label: str = "Try Now 🔥",
    style_id: str = "japanese_cel",
    contrast_world: str = "Muted charcoal desk backdrop",
    inspiration_run_id: str = "insp_run_001",
    snapshot_fingerprint: str | None = None,
) -> _BoundIntent:
    fp = snapshot.snapshot_hash if snapshot_fingerprint is None else snapshot_fingerprint
    intent = _BoundIntent(
        intent_id=f"intent_{category_id}_01",
        batch_id=f"batch_{category_id}",
        set_index=1,
        category_id=category_id,
        region_code=snapshot.region_code,
        language_code=snapshot.language_code,
        style_id=style_id,
        pillar_trace=PillarTrace(pillar_id="fresh_drop", label="Fresh Drop", angle="instant_thrill"),
        dual_world=DualWorldSpec(
            primary_world="Vivid luminous hero world",
            contrast_world=contrast_world,
            setting_description="Clean studio scene with generous negative space",
            lighting_mood="Crisp directional rim lighting",
            color_palette=("#0F172A", "#38BDF8", "#F97316"),
            hero_subject="Stylized centerpiece hero",
            supporting_props=("floating sparkle badge",),
            pose_profile="front_waist_up",
        ),
        diversity_signature=DiversitySignature(
            style_id=style_id,
            pillar_id="fresh_drop",
            scene_hash=f"scene_{category_id}_1",
            cta_shape_id="pill",
            cta_material_id="polished_resin",
            palette_key="slate_cyan",
            pose_profile="front_waist_up",
        ),
        copy_906=Copy906Spec(
            headline=headline,
            subheadline="Daily fresh pick",
            cta_label=cta_label,
            language_code=snapshot.language_code,
        ),
        cta_shape_id="pill",
        cta_material_id="polished_resin",
        cta_bg_hex="#1E40AF",
        cta_text_hex="#FFFFFF",
        inspiration_run_id=inspiration_run_id,
        snapshot_fingerprint=fp,
    )
    return intent.with_fingerprint()  # type: ignore[return-value]


def _make_category(category_id: str, *, dual_world_mode: str = "unified", is_game: bool = False) -> CategorySpec:
    return CategorySpec(
        category_id=category_id,
        display_name=category_id,
        family="game" if is_game else "utility",
        description=f"Test category {category_id}",
        is_game=is_game,
        dual_world_mode=dual_world_mode,  # type: ignore[arg-type]
    )


def _write_png(path: Path, size: tuple[int, int], color: tuple[int, int, int]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color)
    # 轻微绘制避免 4 张图内容 SHA-256 完全相同
    px = img.load()
    px[0, 0] = ((color[0] + 37) % 256, (color[1] + 19) % 256, (color[2] + 53) % 256)
    img.save(path, format="PNG")
    return path


def _make_ledger(tmp_path: Path, intent: CreativeIntent, *, run_id: str) -> DispatchLedger:
    db = DatabaseManager(tmp_path / "pushlab2_test.sqlite")
    db.initialize()
    CreativeBatchRepo(db).create(
        BatchPlan(
            batch_id=intent.batch_id,
            run_id=run_id,
            category_id=intent.category_id,
            region_code=intent.region_code,
            language_code=intent.language_code,
            provider_id="codex_native",
            set_count=1,
            max_calls_per_set=4,
            estimated_total_calls=4,
        )
    )
    CreativeIntentRepo(db).save(intent)
    return DispatchLedger(DispatchLedgerRepo(db), max_calls_per_set=4)


class _FakeRunner:
    def __init__(self, behaviors: list[dict[str, Any]]) -> None:
        self.behaviors = list(behaviors)
        self.calls: list[dict[str, Any]] = []

    def run_single_set(
        self,
        *,
        set_id: str,
        prompt_text: str,
        run_dir: Path,
        reference_images: list[str] | None = None,
        account_lease: Any = None,
    ) -> CodexConversationResult:
        self.calls.append(
            {
                "set_id": set_id,
                "prompt_text": prompt_text,
                "run_dir": Path(run_dir),
                "reference_images": list(reference_images or ()),
                "account_id": getattr(account_lease, "account_id", ""),
            }
        )
        spec = self.behaviors.pop(0)
        if spec.get("quota_exhausted"):
            return CodexConversationResult(
                set_id=set_id,
                status="failed",
                run_dir=str(run_dir),
                trace=CodexConversationTrace(),
                error="Codex account quota exhausted (429 usage_limit_reached)",
                account_alias=getattr(account_lease, "alias", ""),
                quota_exhausted=True,
                retry_after_seconds=spec.get("retry_after_seconds", 120.0),
            )
        if spec.get("uncertain"):
            return CodexConversationResult(
                set_id=set_id,
                status="uncertain",
                run_dir=str(run_dir),
                trace=CodexConversationTrace(),
                error="timeout",
                uncertain=True,
                account_alias=getattr(account_lease, "alias", ""),
            )
        raw_dir = Path(run_dir) / "raw_sources"
        sizes = spec.get(
            "sizes",
            {
                "exact_625": (970, 625),
                "exact_500": (975, 500),
                "exact_265": NATIVE_3_TO_1_SIZE,
                "exact_160": NATIVE_3_TO_1_SIZE,
            },
        )
        colors = {
            "exact_625": (24, 96, 180),
            "exact_500": (34, 140, 120),
            "exact_265": (200, 90, 40),
            "exact_160": (120, 48, 168),
        }
        paths = []
        for k, sz in sizes.items():
            p = _write_png(raw_dir / f"{k}.png", sz, colors[k])
            paths.append(str(p))
        trace = CodexConversationTrace(
            thread_id="thread-mock-1",
            thread_ids=["thread-mock-1"],
            thread_started_count=1,
            image_item_ids=["i1", "i2", "i3", "i4"],
            image_paths=paths,
            completed=True,
        )
        return CodexConversationResult(
            set_id=set_id,
            status="succeeded",
            run_dir=str(run_dir),
            trace=trace,
            thread_id="thread-mock-1",
            account_alias=getattr(account_lease, "alias", ""),
        )

    def probe_cli_status(self) -> dict[str, Any]:
        return {"available": True, "logged_in": True, "cli_version": "codex-cli 0.99.0"}


# ---------------------------------------------------------------------------
# 1. 静态约束：零 re.sub 提示词剥离 & 协议实现
# ---------------------------------------------------------------------------


def test_plugin_has_zero_re_sub_and_implements_protocol() -> None:
    plugin_py = (PLUGIN_DIR / "plugin.py").read_text(encoding="utf-8")
    assert "re.sub" not in plugin_py
    tree = ast.parse(plugin_py)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and "seedream" in node.module:
            raise AssertionError("codex_native plugin.py 禁止依赖 seedream")

    loader = ConfigLoader(REPO_ROOT / "config")
    plugin = build_plugin(loader.get_provider("codex_native"))
    assert isinstance(plugin, ImageProviderPlugin)
    assert plugin.provider_id == "codex_native"
    caps = plugin.capabilities()
    assert caps.max_calls_per_set == 4
    assert caps.geometry_mode == "safe_band_extract"


# ---------------------------------------------------------------------------
# 2. 直接 CreativeIntent -> 4 品类原生 3:1 Safe-Band 提示词 + 壁纸双世界 + D9 Emoji
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("category_id", "dual_world_mode", "is_game", "headline", "cta"),
    [
        ("wallpaper", "high_contrast_screen_vs_ambient", False, "4K Glow Drop ✨", "Set Now 🔥"),
        ("match3_reward", "unified", True, "Win Big Tonight 💰", "Play Free 🎉"),
        ("flight_landing", "unified", True, "Smooth Touchdown ✈️", "Fly Now"),
        ("cake_merge", "unified", True, "Sweet Merge Combo 🍰", "Merge!"),
    ],
)
def test_native_prompt_rendering_four_categories(
    category_id: str,
    dual_world_mode: str,
    is_game: bool,
    headline: str,
    cta: str,
) -> None:
    snap = _make_snapshot(category_id=category_id)
    intent = _make_intent(snap, category_id=category_id, headline=headline, cta_label=cta)
    cat = _make_category(category_id, dual_world_mode=dual_world_mode, is_game=is_game)
    style = ConfigLoader(REPO_ROOT / "config").load_styles().styles[0]
    cta_presets = ConfigLoader(REPO_ROOT / "config").load_cta_presets()

    plugin = CodexNativePlugin()
    pset = plugin.render_prompts(intent, snap, category=cat, style_spec=style, cta_presets=cta_presets)

    assert len(pset.specs) == 4
    by_key = {s.spec_key: s for s in pset.specs}

    # 宽图连续无缝场景约束
    for wk in ("exact_625", "exact_500"):
        txt = by_key[wk].prompt_text
        assert "single continuous seamless scene" in txt
        assert "NO split-screen" in txt
        assert "NO diptych" in txt
        assert "NO duplicate hero" in txt
        assert headline in txt  # D9: 原样保留 Emoji
        assert cta in txt
        if category_id == "wallpaper":
            assert "Dual-world wallpaper separation" in txt
            assert "high-contrast 4K glowing artwork" in txt
            assert "style-driven complementary" in txt
            assert "OUTSIDE the smartphone screen" in txt
            assert "match inside/outside" not in txt.casefold()
            assert "low-saturation ambient backdrop" not in txt.casefold()
        else:
            assert "Dual-world wallpaper separation" not in txt

    # 窄图 exact_265 原生 3:1 Safe-Band + 仅 CTA 零标题约束
    t265 = by_key["exact_265"].prompt_text
    assert by_key["exact_265"].slot.render_size == NATIVE_3_TO_1_SIZE
    assert "y=12%-88%" in t265
    assert "y=31%-69%" in t265
    assert "28%-35%W" in t265
    assert "ZERO headline" in t265
    assert "horizontal landscape-oriented smartphone" in t265
    assert headline not in t265
    assert cta in t265

    # 窄图 exact_160 原生 3:1 Safe-Band + 头部保护 + 零标题约束
    t160 = by_key["exact_160"].prompt_text
    assert by_key["exact_160"].slot.render_size == NATIVE_3_TO_1_SIZE
    assert "y=31%-69%" in t160
    assert "y=35%-65%" in t160
    assert "34%-38%W" in t160
    assert "full head, crown, eyes, chin, and face" in t160
    assert "single horizontal strip" in t160
    assert "NO tall portrait phone" in t160
    assert "ZERO title" in t160
    assert "ZERO standalone text" in t160
    assert headline not in t160  # exact_160 严禁出现标题文字
    assert cta in t160
    assert by_key["exact_625"].metadata["model_norm_validated"] is True
    assert "(live_4pillar)" not in t160
    assert "(evergreen_baseline)" not in t160

    session_prompt = by_key["exact_625"].metadata["session_prompt"]
    assert "raw_sources/exact_625.png" in session_prompt
    assert "raw_sources/exact_160.png" in session_prompt
    assert "4-Spec Visual Identity Lock" in session_prompt


def test_wallpaper_dual_world_dict_uses_stage_inspiration_keys() -> None:
    snap = _make_snapshot(category_id="wallpaper")
    intent = _make_intent(snap, category_id="wallpaper").model_copy(
        update={
            "wallpaper_dual_world": {
                "mode": "high_contrast_screen_vs_ambient",
                "inside_screen_desc": "electric galaxy waterfall",
                "outside_ambient_desc": "soft matte dusk desk",
                "contrast_directive": "strong luminance separation",
            }
        }
    )
    intent = intent.with_fingerprint()  # type: ignore[assignment]
    cat = _make_category("wallpaper", dual_world_mode="high_contrast_screen_vs_ambient")
    pset = CodexNativePlugin().render_prompts(intent, snap, category=cat)
    for spec in pset.specs:
        assert "electric galaxy waterfall" in spec.prompt_text
        assert "soft matte dusk desk" in spec.prompt_text
        assert "strong luminance separation" in spec.prompt_text
        if spec.spec_key in ("exact_265", "exact_160"):
            assert "horizontal landscape-oriented modern punch-hole smartphone" in spec.prompt_text
            assert "NEVER an upright tall portrait phone" in spec.prompt_text
        else:
            assert "portrait slim-bezel punch-hole smartphone" in spec.prompt_text


# ---------------------------------------------------------------------------
# 3. 上游血缘强校验阻断
# ---------------------------------------------------------------------------


def test_upstream_binding_rejects_missing_run_id_or_fingerprint_mismatch() -> None:
    snap = _make_snapshot()
    plugin = CodexNativePlugin()

    missing_run = _make_intent(snap, inspiration_run_id="")
    with pytest.raises(ValidationBlockedError):
        plugin.render_prompts(missing_run, snap)

    wrong_fp = _make_intent(snap, snapshot_fingerprint="0" * 64)
    with pytest.raises(ValidationBlockedError):
        plugin.render_prompts(wrong_fp, snap)


# ---------------------------------------------------------------------------
# 4. Magpie 配额加权、429 冷却切换、凭据脱敏与回环限制
# ---------------------------------------------------------------------------


def test_magpie_quota_weighting_cooldown_and_secret_redaction(tmp_path: Path) -> None:
    accounts = discover_magpie_codex_accounts(
        accounts=[
            {"provider": "codex", "id": "acc_low", "user": "low@example.com", "enabled": True},
            {"provider": "codex", "id": "acc_high", "user": "high@example.com", "enabled": True},
        ],
        quotas=[
            {
                "provider": "codex",
                "id": "acc_low",
                "windows": [{"name": "5h", "remaining": 20, "limit": 100}],
            },
            {
                "provider": "codex",
                "id": "acc_high",
                "windows": [
                    {"name": "5h", "remaining": 90, "limit": 100},
                    {"name": "weekly", "remaining": 80, "limit": 100},
                ],
            },
        ],
        base_url="http://127.0.0.1:3425",
    )
    assert len(accounts) == 2
    assert all("example.com" not in a.alias and "example.com" not in a.account_id for a in accounts)

    pool = CodexAccountPool(accounts)
    lease1 = pool.acquire(now=1000.0)
    assert lease1.remaining_quota_pct == pytest.approx(80.0)  # 取 5h/weekly 最紧窗口

    # 模拟 429 usage_limit_reached 冷却切换
    ex = parse_quota_exhaustion("HTTP 429 Too Many Requests: usage_limit_reached; retry after 5 minutes")
    assert ex.quota_exhausted is True
    assert ex.retry_after_seconds == pytest.approx(300.0)

    pool.mark_quota_exhausted(lease1, retry_after_seconds=ex.retry_after_seconds, now=1000.0)
    lease2 = pool.acquire(now=1050.0)
    assert lease2.account_id != lease1.account_id
    assert lease2.remaining_quota_pct == pytest.approx(20.0)
    pool.release(lease2, success=True)

    # 非回环 Magpie 地址必须拒绝
    with pytest.raises(ValueError):
        discover_magpie_codex_accounts(base_url="https://evil.example.com")

    # 隔离临时 CODEX_HOME 生成且退出自动删除
    with isolated_account_runtime(lease1.account, parent_dir=tmp_path) as (home, env):
        cfg_toml = (home / "config.toml").read_text(encoding="utf-8")
        assert 'model_provider = "magpie"' in cfg_toml
        assert "PUSHLAB2_MAGPIE_PIN" in cfg_toml
        assert "PUSHLAB2_MAGPIE_PIN" in env
        assert "CODEX_HOME" not in env
    assert not home.exists()

    # 敏感信息脱敏
    raw_log = (
        "Authorization: Bearer synthetic-redaction-sample-token-0001\n"
        'api_key="my-secret-value" user=alice@example.com '
        "token=eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.abcdefghijkl"
    )
    redacted = redact_secret_text(raw_log)
    assert "synthetic-redaction-sample-token" not in redacted
    assert "my-secret-value" not in redacted
    assert "alice@example.com" not in redacted
    assert "eyJhbGciOiJIUzI1NiIs" not in redacted
    assert "<REDACTED>" in redacted


def test_discover_handles_gateway_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    import pushlab2.providers.plugins.codex_native.account_pool as ap

    def _boom(_url: str, _timeout: float) -> Any:
        raise URLError("refused")

    monkeypatch.setattr(ap, "_fetch_json", _boom)
    res = discover_magpie_codex_accounts(base_url="http://127.0.0.1:3425", fallback_to_default=False)
    assert res == []


# ---------------------------------------------------------------------------
# 5. JSONL 解析器（含跨线程污染检测）
# ---------------------------------------------------------------------------


def test_jsonl_parser_detects_cross_thread_violation() -> None:
    lines = [
        '{"type":"thread.started","thread_id":"t1"}',
        '{"type":"item.completed","item":{"id":"img_1","tool":"image_generation","path":"raw_sources/exact_625.png"}}',
        '{"type":"thread.started","thread_id":"t2"}',
        "not json noise",
    ]
    trace = parse_codex_jsonl_stream(lines)
    assert trace.cross_thread_violation is True
    assert trace.thread_ids == ["t1", "t2"]
    assert trace.image_item_ids == ["img_1"]
    assert trace.non_json_line_count == 1


# ---------------------------------------------------------------------------
# 6. verifier: rawAspectRatio >= 2.85 + 精确尺寸 + D8 审美非阻塞
# ---------------------------------------------------------------------------


def test_verifier_checks_raw_aspect_ratio_and_forces_non_blocking_aesthetics(tmp_path: Path) -> None:
    raw_dir = tmp_path / "raw"
    del_dir = tmp_path / "del"
    raw_sources = {
        "exact_625": _write_png(raw_dir / "exact_625.png", (970, 625), (10, 20, 30)),
        "exact_500": _write_png(raw_dir / "exact_500.png", (975, 500), (40, 50, 60)),
        "exact_265": _write_png(raw_dir / "exact_265.png", (1920, 832), (70, 80, 90)),  # 2.31 < 2.85!
        "exact_160": _write_png(raw_dir / "exact_160.png", NATIVE_3_TO_1_SIZE, (100, 110, 120)),
    }
    delivered = {
        k: _write_png(del_dir / f"{k}.png", sz, (10 + i * 20, 30, 50))
        for i, (k, sz) in enumerate(TARGET_SIZES.items())
    }

    def _strict_aesthetic(spec_key: str, _path: Path) -> list[PixelObservation]:
        return [
            PixelObservation(
                spec_key=spec_key,
                check_id="aesthetic_mood",
                passed=False,
                severity="error",
                blocking=True,  # 必须被 D8 强行降级为 False
                message="simulated aesthetic complaint",
            )
        ]

    report = verify_codex_delivery(
        raw_sources=raw_sources,
        delivered_files=delivered,
        aesthetic_inspector=_strict_aesthetic,
    )
    assert report.passed is False
    assert any("exact_265" in err and "rawAspectRatio" in err for err in report.errors)
    aesthetic_obs = [o for o in report.observations if o.check_id == "aesthetic_mood"]
    assert aesthetic_obs and all(o.blocking is False for o in aesthetic_obs)


# ---------------------------------------------------------------------------
# 7. Mock execute_set（含 429 自动切换账号 + 超时 uncertain 不重放）+ finalize_set
# ---------------------------------------------------------------------------


def test_mock_execute_set_quota_failover_and_finalize_set(tmp_path: Path) -> None:
    snap = _make_snapshot()
    intent = _make_intent(snap)
    ledger = _make_ledger(tmp_path, intent, run_id="run_001")

    pool = CodexAccountPool(
        [
            CodexAccountRecord(account_id="acc_a", alias="acc-a", remaining_quota_pct=90.0),
            CodexAccountRecord(account_id="acc_b", alias="acc-b", remaining_quota_pct=60.0),
        ]
    )
    runner = _FakeRunner(
        behaviors=[
            {"quota_exhausted": True, "retry_after_seconds": 300.0},
            {},  # 第二次换到 acc_b 后成功
        ]
    )
    plugin = CodexNativePlugin(runner=runner, account_pool=pool)  # type: ignore[arg-type]
    prompt_set = plugin.render_prompts(intent, snap, category=_make_category("wallpaper", dual_world_mode="high_contrast_screen_vs_ambient"))

    out_dir = tmp_path / "run_ok"
    raw_results = plugin.execute_set(
        prompt_set,
        run_id="run_001",
        output_dir=out_dir,
        ledger=ledger,
        intent=intent,
        snapshot=snap,
    )
    assert len(runner.calls) == 2
    assert runner.calls[0]["account_id"] != runner.calls[1]["account_id"]
    assert len(raw_results) == 4
    assert ledger.count_for_intent("run_001", intent.intent_id) == 4
    for spec_key in TARGET_SIZES:
        assert ledger.get_status("run_001", intent.intent_id, spec_key) == LedgerStatus.SUCCEEDED

    finalized = plugin.finalize_set(raw_results, intent=intent, output_dir=out_dir)
    assert finalized.all_blocking_ok is True
    assert len(finalized.assets) == 4
    by_spec = {a.spec_key: a for a in finalized.assets}
    for spec_key, expected_size in TARGET_SIZES.items():
        asset = by_spec[spec_key]
        assert (asset.width, asset.height) == expected_size
        with Image.open(asset.file_path) as img:
            assert img.size == expected_size
    assert (out_dir / "delivery_manifest.json").is_file()


def test_execute_set_timeout_marks_ledger_unknown_without_replay(tmp_path: Path) -> None:
    snap = _make_snapshot()
    intent = _make_intent(snap)
    ledger = _make_ledger(tmp_path, intent, run_id="run_timeout")
    pool = CodexAccountPool([CodexAccountRecord(account_id="acc_only", alias="only", remaining_quota_pct=80.0)])
    runner = _FakeRunner(behaviors=[{"uncertain": True}])
    plugin = CodexNativePlugin(runner=runner, account_pool=pool)  # type: ignore[arg-type]
    prompt_set = plugin.render_prompts(intent, snap)

    with pytest.raises(UncertainDispatchError):
        plugin.execute_set(
            prompt_set,
            run_id="run_timeout",
            output_dir=tmp_path / "run_timeout",
            ledger=ledger,
            intent=intent,
            snapshot=snap,
        )
    assert len(runner.calls) == 1  # 严禁自动重试
    for spec_key in TARGET_SIZES:
        assert ledger.get_status("run_timeout", intent.intent_id, spec_key) == LedgerStatus.UNKNOWN


def test_runner_isolated_magpie_env_and_probe_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess
    from pushlab2.providers.plugins.codex_native import CodexNativeRunConfig, CodexNativeRunner

    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-should-be-cleared-0001")
    captured: list[dict[str, Any]] = []

    def _fake_subproc(cmd: Any, **kwargs: Any) -> Any:
        captured.append({"cmd": list(cmd), "env": dict(kwargs.get("env") or {}), "kwargs": kwargs})
        if cmd[1:] == ["--version"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="codex-cli 1.2.3\n", stderr="")
        if cmd[1:] == ["login", "status"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="Logged in using Magpie\n", stderr="")
        stdout = (
            '{"type":"thread.started","thread_id":"t-run"}\n'
            '{"type":"item.completed","item":{"id":"g1","tool":"image_generation"}}\n'
        )
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_subproc)
    runner = CodexNativeRunner(CodexNativeRunConfig(model="codex-native-image", codex_bin="codex"))

    probe = runner.probe_cli_status()
    assert probe["available"] is True
    assert probe["logged_in"] is True
    assert probe["cli_version"] == "codex-cli 1.2.3"

    accounts = discover_magpie_codex_accounts(
        accounts=[{"provider": "codex", "id": "acc_pin", "enabled": True}],
        quotas=[{"provider": "codex", "id": "acc_pin", "remaining_quota_pct": 75.0}],
        base_url="http://127.0.0.1:3425",
    )
    pool = CodexAccountPool(accounts)
    lease = pool.acquire()
    res = runner.run_single_set("set_1", "hello", tmp_path / "run_cli", account_lease=lease)
    pool.release(lease, success=res.succeeded)

    assert res.succeeded is True
    exec_call = captured[-1]
    assert "--ignore-user-config" not in exec_call["cmd"]
    model_val = exec_call["cmd"][exec_call["cmd"].index("--model") + 1]
    assert model_val == "codex/codex-native-image"
    assert "OPENAI_API_KEY" not in exec_call["env"]
    assert exec_call["env"]["PUSHLAB2_MAGPIE_PIN"] == "codex/acc_pin"
    assert not Path(exec_call["env"]["CODEX_HOME"]).exists()  # 退出即清理
    receipt = (tmp_path / "run_cli" / "command_receipt.json").read_text(encoding="utf-8")
    assert "synthetic-should-be-cleared" not in receipt
    assert "codex/acc_pin" not in receipt

