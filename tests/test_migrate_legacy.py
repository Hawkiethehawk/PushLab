"""只读遗留迁移器与生成品类配置的综合测试。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sqlite3

import pytest
import yaml

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import CategorySpec
from pushlab2.core.errors import VaultError
from pushlab2.core.vault import (
    LEGACY_PUSHLAB_DPAPI_ENTROPY,
    LEGACY_PUSHLAB_DPAPI_MAGIC,
    Vault,
)
from pushlab2.storage.db import DatabaseManager
from pushlab2.storage.migrate_legacy import (
    migrate_legacy,
    resolve_category_id,
    wcag_contrast_ratio,
)
from pushlab2.storage.repos import ReferenceAppRepo, ReferencePoolRepo

REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"
CATEGORIES_DIR = CONFIG_DIR / "categories"

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\xc9\xfe\x92\xef\x00\x00\x00\x00IEND\xaeB`\x82"
)

_FORBIDDEN_PATTERNS = (
    re.compile(r"aitak", re.IGNORECASE),
    re.compile(r"(?<!\d)920(?!\d)"),
    re.compile(r"(?<!\d)950(?!\d)"),
)


def _make_fake_unprotector(payload_by_cipher: dict[bytes, bytes]):
    def _unprotect(raw: bytes, entropy: bytes | None = None) -> bytes:
        assert entropy == LEGACY_PUSHLAB_DPAPI_ENTROPY
        if raw not in payload_by_cipher:
            raise VaultError("mock decrypt failed")
        return payload_by_cipher[raw]

    return _unprotect


def test_legacy_alias_resolution() -> None:
    assert resolve_category_id("麻将游戏") == "mahjong"
    assert resolve_category_id("纸牌游戏") == "solitaire"
    assert resolve_category_id("箭头游戏") == "arrow_puzzle"
    assert resolve_category_id("麻将（网赚）") == "mahjong_reward"
    assert resolve_category_id("纸牌(网赚)") == "solitaire_reward"
    assert resolve_category_id("壁纸") == "wallpaper"
    assert resolve_category_id("合成") == "cake_merge"
    assert resolve_category_id("模拟驾驶") == "flight_landing"


def test_migrate_legacy_synthetic_fixture_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = tmp_path / "legacy_src"
    dst = tmp_path / "target_v2"
    cg = src / "data" / "content-generation"
    pools_dir = cg / "reference-pools"
    refs_dir = cg / "references"
    pools_dir.mkdir(parents=True)
    refs_dir.mkdir(parents=True)

    # 准备合法缓存图片
    png_sha = hashlib.sha256(_TINY_PNG).hexdigest()
    cached_url = "https://example.invalid/shot-1.png"
    (refs_dir / "abc123.source").write_bytes(_TINY_PNG)
    (refs_dir / "abc123.json").write_text(
        json.dumps({"id": "abc123", "url": cached_url, "sha256": png_sha}),
        encoding="utf-8",
    )

    # 准备损坏 SHA 的缓存图片
    bad_url = "https://example.invalid/shot-bad.png"
    (refs_dir / "bad123.source").write_bytes(_TINY_PNG)
    (refs_dir / "bad123.json").write_text(
        json.dumps({"id": "bad123", "url": bad_url, "sha256": "0" * 64}),
        encoding="utf-8",
    )

    # 准备越界路径测试文件（不应被复制）
    outside_img = tmp_path / "outside.png"
    outside_img.write_bytes(_TINY_PNG)

    pool_regular = {
        "version": 1,
        "id": "pool_mahjong_reg",
        "category": "麻将游戏",
        "fingerprint": "fp-reg",
        "apps": [
            {
                "appKey": "app_m1",
                "packageName": "com.demo.mahjong",
                "title": "Demo Mahjong",
                "shortDescription": "Relaxing tile match",
                "storeCategory": "GAME_BOARD",
                "country": "US",
                "language": "en",
                "status": "active",
                "screenshots": [cached_url, bad_url, str(outside_img)],
            },
            {
                "appKey": "app_m2",
                "packageName": "com.demo.mahjong.old",
                "title": "Old Mahjong",
                "country": "US",
                "language": "en",
                "status": "archived",
                "notes": "replaced by com.demo.mahjong",
                "screenshots": [],
            },
        ],
    }
    pool_reward = {
        "version": 1,
        "id": "pool_mahjong_rew",
        "category": "麻将（网赚）",
        "fingerprint": "fp-rew",
        "apps": [
            {
                "appKey": "app_mr1",
                "packageName": "com.demo.mahjong.reward",
                "title": "Reward Mahjong Quest",
                "country": "US",
                "language": "en",
                "status": "active",
                "screenshots": [],
            }
        ],
    }
    (pools_dir / "p1.json").write_text(json.dumps(pool_regular, ensure_ascii=False), encoding="utf-8")
    (pools_dir / "p2.json").write_text(json.dumps(pool_reward, ensure_ascii=False), encoding="utf-8")

    # 准备合成 operator-workflow.sqlite
    op_db = src / "data" / "operator-workflow.sqlite"
    conn = sqlite3.connect(str(op_db))
    conn.execute("CREATE TABLE operator_tasks (id TEXT PRIMARY KEY, category TEXT)")
    conn.execute("INSERT INTO operator_tasks VALUES ('t1', '壁纸')")
    conn.execute("INSERT INTO operator_tasks VALUES ('t2', '合成')")
    conn.commit()
    conn.close()

    # 准备合成 DPAPI 文件（仅测试假凭据，绝不打印）
    fake_keys_cipher = b"cipher-keys"
    fake_prof_cipher = b"cipher-profiles"
    (src / "data" / "api-keys.dpapi").write_bytes(LEGACY_PUSHLAB_DPAPI_MAGIC + fake_keys_cipher)
    (src / "data" / "api-profiles.dpapi").write_bytes(LEGACY_PUSHLAB_DPAPI_MAGIC + fake_prof_cipher)

    keys_plain = json.dumps({"version": 1, "keys": {"text": "fake-txt-cred", "image": "fake-img-cred"}}).encode("utf-8")
    prof_plain = json.dumps(
        {
            "version": 1,
            "profiles": [
                {
                    "id": "9986cd7e9cb5431aa7253a761958f469",
                    "kind": "image",
                    "name": "mock-grsai",
                    "key": "fake-grsai-cred",
                    "settings": {
                        "base_url": "https://mock.example.invalid/v1",
                        "model": "gpt-image-2.6-grsai",
                        "protocol": "openai_images",
                    },
                }
            ],
        }
    ).encode("utf-8")

    # 用固定测试主密钥写入目标 Vault，避免依赖 DPAPI
    monkeypatch.setenv("PUSHLAB2_MASTER_KEY", "ab" * 32)

    summary = migrate_legacy(
        source_root=src,
        target_root=dst,
        copy_media=True,
        migrate_secrets=True,
        unprotector=_make_fake_unprotector({fake_keys_cipher: keys_plain, fake_prof_cipher: prof_plain}),
    )

    assert summary["source_integrity"]["files_touched"] == 0
    assert summary["pools_imported"] == 2
    assert summary["apps_imported"] == 3
    assert len(summary["archived_or_delisted_apps"]) == 1
    assert summary["archived_or_delisted_apps"][0]["package_name"] == "com.demo.mahjong.old"
    assert summary["media"]["copied"] == 1
    assert summary["media"]["sha_mismatch"] == 1
    assert summary["operator_sqlite"]["status"] == "ok"
    assert summary["operator_sqlite"]["total_tasks"] == 2

    # 确认生成了 mahjong / mahjong_reward / wallpaper / cake_merge 且均无别名重复文件
    assert set(summary["categories"]) == {"cake_merge", "mahjong", "mahjong_reward", "wallpaper"}
    loader = ConfigLoader(dst / "config")
    cats = loader.reload_categories()
    assert cats["mahjong"].monetization_mode == "regular"
    assert cats["mahjong_reward"].monetization_mode == "reward"
    assert cats["wallpaper"].dual_world_mode == "high_contrast_screen_vs_ambient"

    # 确认目标 SQLite 可读写查询
    db = DatabaseManager(dst / "data" / "pushlab2.sqlite")
    try:
        pool_repo = ReferencePoolRepo(db)
        app_repo = ReferenceAppRepo(db)
        assert pool_repo.get("pool_mahjong_reg") is not None
        apps = app_repo.list_by_pool("pool_mahjong_reg")
        assert len(apps) == 2
        assert len(apps[0].metadata["local_media_paths"]) == 1
    finally:
        db.close_all()

    # 确认脱敏摘要不含明文密钥，但 Vault 内可解封
    serialized_summary = json.dumps(summary, ensure_ascii=False)
    for leak in ("fake-txt-cred", "fake-img-cred", "fake-grsai-cred"):
        assert leak not in serialized_summary
    meta_file = dst / "data" / "vault_profiles_meta.json"
    assert meta_file.exists()
    meta_text = meta_file.read_text(encoding="utf-8")
    for leak in ("fake-txt-cred", "fake-img-cred", "fake-grsai-cred"):
        assert leak not in meta_text

    vault = Vault(dst / "data" / "vault.enc")
    assert vault.get("grsai_default.api_key") is not None
    assert vault.get("grsai_default.api_key").reveal() == "fake-grsai-cred"  # type: ignore[union-attr]
    for shared_provider in ("gpt_image_26", "nano_banana_3", "seedream55"):
        assert vault.get(f"{shared_provider}.api_key") is not None
        assert vault.get(f"{shared_provider}.api_key").reveal() == "fake-grsai-cred"  # type: ignore[union-attr]
        assert vault.get(f"{shared_provider}.base_url") is not None
        assert vault.get(f"{shared_provider}.base_url").reveal() == "https://mock.example.invalid/v1"  # type: ignore[union-attr]
    assert vault.get("text_key").reveal() == "fake-txt-cred"  # type: ignore[union-attr]
    assert vault.get("image_key").reveal() == "fake-img-cred"  # type: ignore[union-attr]


def test_migrate_legacy_tolerates_missing_operator_db_and_dpapi_failure(tmp_path: Path) -> None:
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    pools_dir = src / "data" / "content-generation" / "reference-pools"
    pools_dir.mkdir(parents=True)
    (pools_dir / "only.json").write_text(
        json.dumps(
            {
                "version": 1,
                "id": "pool_custom",
                "category": "Custom Demo Tool",
                "apps": [{"appKey": "a1", "title": "Demo Tool", "screenshots": []}],
            }
        ),
        encoding="utf-8",
    )
    (src / "data" / "api-keys.dpapi").write_bytes(LEGACY_PUSHLAB_DPAPI_MAGIC + b"unreadable")

    def _boom(_raw: bytes, _entropy: bytes | None = None) -> bytes:
        raise VaultError("sandbox cannot decrypt DPAPI")

    summary = migrate_legacy(source_root=src, target_root=dst, unprotector=_boom)
    assert summary["operator_sqlite"]["status"] == "absent"
    assert summary["vault"]["status"] == "skipped_unavailable"
    assert summary["pools_imported"] == 1
    assert summary["source_integrity"]["files_touched"] == 0
    assert summary["categories_count"] == 1


def test_generated_categories_load_via_config_loader_and_pass_rules() -> None:
    yaml_files = sorted(CATEGORIES_DIR.glob("*.yaml"))
    assert len(yaml_files) >= 26

    loader = ConfigLoader(CONFIG_DIR)
    styles = {s.style_id for s in loader.load_styles().styles}
    categories = loader.reload_categories()
    assert len(categories) == len(yaml_files)

    schema = json.loads((CONFIG_DIR / "_schemas" / "category.schema.json").read_text(encoding="utf-8"))
    allowed_keys = set(schema["properties"].keys())
    required_keys = set(schema["required"])

    board_and_cartoon_games = {
        "match3",
        "match3_reward",
        "bubble_shooter",
        "block_puzzle",
        "block_puzzle_reward",
        "water_sort",
        "water_sort_reward",
        "mahjong",
        "mahjong_reward",
        "solitaire",
        "solitaire_reward",
        "arrow_puzzle",
        "arrow_puzzle_reward",
        "cake_merge",
    }

    for path in yaml_files:
        text = path.read_text(encoding="utf-8")
        for pat in _FORBIDDEN_PATTERNS:
            assert pat.search(text) is None, f"{path.name} 包含禁用引用: {pat.pattern}"
        raw = yaml.safe_load(text)
        assert isinstance(raw, dict)
        assert required_keys.issubset(raw.keys()), f"{path.name} 缺少必填字段"
        assert set(raw.keys()).issubset(allowed_keys), f"{path.name} 存在 schema 外字段"

        spec = CategorySpec.model_validate(raw)
        assert 8 <= len(spec.scenes) <= 12, f"{spec.category_id} 场景数量不在 8-12: {len(spec.scenes)}"
        assert len({s.scene_id for s in spec.scenes}) == len(spec.scenes), f"{spec.category_id} 存在重复场景 ID"
        for scene in spec.scenes:
            assert "balcony" not in scene.scene_id.lower()
            assert "balcony" not in scene.prompt_hint.lower()

        assert spec.brand_cta_hex.startswith("#")
        assert wcag_contrast_ratio(spec.brand_cta_hex) >= 4.5, f"{spec.category_id} 主色对比度不足"
        assert 4 <= len(spec.cta_palette) <= 6
        for hx in spec.cta_palette:
            assert wcag_contrast_ratio(hx) >= 4.5, f"{spec.category_id} 色板 {hx} 对比度不足"

        assert spec.allowed_styles
        assert set(spec.allowed_styles).issubset(styles)

        if spec.monetization_mode == "reward":
            assert spec.allow_reward_copy is True
            assert spec.allow_cash_emoji is True
        else:
            assert spec.allow_reward_copy is False
            assert spec.allow_cash_emoji is False

        if spec.category_id in board_and_cartoon_games:
            assert "natural_lifestyle_photo" in spec.excluded_styles
            assert "natural_lifestyle_photo" not in spec.allowed_styles

    # 历史关键品类规则校验
    wallpaper = categories["wallpaper"]
    assert wallpaper.dual_world_mode == "high_contrast_screen_vs_ambient"

    cake_merge = categories["cake_merge"]
    assert cake_merge.brand_cta_hex == "#B45309"
    assert any("cake" in s.prompt_hint.lower() or "pastry" in s.prompt_hint.lower() for s in cake_merge.scenes)

    flight = categories["flight_landing"]
    assert flight.brand_cta_hex == "#0F5FA8"
    assert any("carrier" in s.prompt_hint.lower() for s in flight.scenes)
    assert any("cockpit" in s.prompt_hint.lower() for s in flight.scenes)
    assert any("runway" in s.prompt_hint.lower() for s in flight.scenes)


def test_vault_profiles_meta_is_redacted_if_present() -> None:
    meta_path = REPO_ROOT / "data" / "vault_profiles_meta.json"
    if not meta_path.exists():
        pytest.skip("vault_profiles_meta.json not generated in this environment")
    doc = json.loads(meta_path.read_text(encoding="utf-8"))
    assert doc["version"] == 1
    for prof in doc["profiles"]:
        forbidden_keys = {"key", "api_key", "secret", "token", "password", "authorization"}
        assert forbidden_keys.isdisjoint({k.lower() for k in prof.keys()})
        assert isinstance(prof.get("has_key"), bool)
