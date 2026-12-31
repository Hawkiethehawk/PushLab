"""PushLab v2 五阶段严格编排器（Layer 5）。

职责：
- 严格串联 Stage 1（品类动态发现）-> Stage 2（参考池冻结快照）-> Stage 3（四支柱灵感、
  6 层多样性、901–903/906 文案与 L1 自动修复）-> Stage 4（插件渲染、DispatchLedger
  受限并发派发与收口）-> Stage 5（物理校验、pHash 聚类、HTML 预览、D9 文案库 Excel
  与版本化交付包）；
- 在发起任何付费生图 POST 前强制通过 Gate 0 门禁；
- 将每条生图前 ``AutoRepairRecord`` 持久化写入 ``audit_logs``；
- 为 ``nano_banana_3`` 提供 ``grsai_default.*`` 的只读 Vault 回退适配器（零密钥回显）。
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from importlib.metadata import PackageNotFoundError, version as _pkg_version
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote
import uuid

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import (
    AutoRepairRecord,
    BatchPlan,
    CategorySpec,
    CreativeIntent,
    FinalizedAsset,
    FinalizedSetResult,
    ReferenceAppEvidence,
    ReferencePoolSnapshot,
    RegionSpec,
    utc_now_iso,
)
from pushlab2.core.errors import (
    ConfigError,
    PushLabV2Error,
    UncertainDispatchError,
    ValidationBlockedError,
    WaitingHumanError,
)
from pushlab2.core.http_client import HttpClient
from pushlab2.core.vault import RedactedSecret, Vault
from pushlab2.delivery import (
    BundleItemInput,
    ButtonOverlayPostProcessor,
    OverlayConfig,
    detect_batch_similarity_clusters,
    write_delivery_bundle,
)
from pushlab2.pipeline.gates import Gate0Evaluation, build_gate0_evaluation, enforce_gate0
from pushlab2.providers.base import MASTER_SPEC_KEY, get_master_reference_paths
from pushlab2.providers.ledger import DispatchLedger
from pushlab2.providers.prompt_specs import lint_and_repair_prompt_batch
from pushlab2.providers.registry import ProviderRegistry
from pushlab2.stages.category import (
    get_category,
    get_monetization_mode,
    list_categories,
    list_scene_candidates,
)
from pushlab2.stages.inspiration import DEFAULT_LIVE_RATIO
from pushlab2.stages.intent_builder import build_creative_intents
from pushlab2.stages.reference_pool import FrozenReferencePool, build_reference_pool_snapshot
from pushlab2.stages.signal_sources import SignalRefreshService
from pushlab2.storage.db import DatabaseManager
from pushlab2.storage.repos import (
    AuditLogRepo,
    CreativeBatchRepo,
    CreativeIntentRepo,
    DeliveryAssetRepo,
    DispatchLedgerRepo,
    InspirationSignalRepo,
    ReferenceAppRepo,
    ReferencePoolRepo,
    ReferenceSnapshotRepo,
)

EventCallback = Callable[[str, dict[str, Any]], None]

_VAULT_FALLBACK_REFS: dict[str, tuple[str, ...]] = {
    "nano_banana_3.api_key": ("grsai_default.api_key", "gpt_image_26.api_key"),
    "nano_banana_3.base_url": ("grsai_default.base_url", "gpt_image_26.base_url"),
    "seedream55.api_key": ("grsai_default.api_key", "gpt_image_26.api_key"),
    "seedream55.base_url": ("grsai_default.base_url", "gpt_image_26.base_url"),
}

_LANGUAGE_DEFAULT_REGION: dict[str, str] = {
    "EN": "US",
    "PT": "BR",
    "JA": "JP",
    "KO": "KR",
    "ES": "ES",
    "ID": "ID",
}


class _FallbackVault:
    """只读 Vault 适配器：为未单独写入的供应商键提供受控回退（如 nano_banana_3 -> grsai_default）。"""

    def __init__(self, inner: Vault | None) -> None:
        self._inner = inner

    def get(self, name: str) -> RedactedSecret | None:
        if self._inner is None:
            return None
        try:
            primary = self._inner.get(name)
        except Exception:
            primary = None
        if primary is not None and not primary.is_empty():
            return primary
        for fallback_key in _VAULT_FALLBACK_REFS.get(name.strip(), ()):
            try:
                found = self._inner.get(fallback_key)
            except Exception:
                found = None
            if found is not None and not found.is_empty():
                return found
        return None

    def list_keys(self) -> list[str]:
        if self._inner is None:
            return []
        try:
            return self._inner.list_keys()
        except Exception:
            return []


def _resolve_version() -> str:
    try:
        return _pkg_version("pushlab2")
    except PackageNotFoundError:
        return "2.0.0a1"


def _default_project_root() -> Path:
    repo_candidate = Path(__file__).resolve().parents[3]
    if (repo_candidate / "config").is_dir():
        return repo_candidate
    return Path.cwd().resolve()


def _resolve_default_db_path(data_dir: Path) -> Path:
    primary = data_dir / "pushlab2.sqlite"
    if primary.exists():
        return primary
    alt = data_dir / "pushlab2.sqlite3"
    if alt.exists():
        return alt
    return primary


def _safe_json_loads(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except Exception:
        return default


def _build_reference_media_url(path_str: str) -> str:
    return f"/api/reference-media?path={quote(path_str, safe='')}"


class PipelineOrchestrator:
    """五阶段确定性管线编排器。"""

    def __init__(
        self,
        *,
        project_root: Path | str | None = None,
        config_dir: Path | str | None = None,
        db_path: Path | str | None = None,
        vault_path: Path | str | None = None,
        output_root: Path | str | None = None,
        reference_media_root: Path | str | None = None,
        config_loader: ConfigLoader | None = None,
        db: DatabaseManager | None = None,
        vault: Vault | None = None,
        registry: ProviderRegistry | None = None,
        http_client: HttpClient | None = None,
        event_callback: EventCallback | None = None,
    ) -> None:
        self.project_root = Path(project_root).expanduser().resolve() if project_root else _default_project_root()
        self.config_dir = Path(config_dir).expanduser().resolve() if config_dir else self.project_root / "config"
        self.data_dir = self.project_root / "data"
        self.output_root = Path(output_root).expanduser().resolve() if output_root else self.project_root / "output"
        self.reference_media_root = (
            Path(reference_media_root).expanduser().resolve()
            if reference_media_root
            else self.data_dir / "reference_media"
        )
        self.batches_data_dir = self.data_dir / "batches"

        resolved_db_path = Path(db_path).expanduser().resolve() if db_path else _resolve_default_db_path(self.data_dir)
        resolved_vault_path = Path(vault_path).expanduser().resolve() if vault_path else self.data_dir / "vault.enc"

        self.config_loader = config_loader if config_loader is not None else ConfigLoader(self.config_dir)
        self.db = db if db is not None else DatabaseManager(resolved_db_path)
        self.db.initialize()
        self.vault = vault if vault is not None else Vault(resolved_vault_path)
        self.registry = registry if registry is not None else ProviderRegistry(self.config_loader)
        self.http_client = http_client if http_client is not None else HttpClient()
        self._event_callback = event_callback

        self.pool_repo = ReferencePoolRepo(self.db)
        self.app_repo = ReferenceAppRepo(self.db)
        self.snapshot_repo = ReferenceSnapshotRepo(self.db)
        self.signal_repo = InspirationSignalRepo(self.db)
        self.batch_repo = CreativeBatchRepo(self.db)
        self.intent_repo = CreativeIntentRepo(self.db)
        self.ledger_repo = DispatchLedgerRepo(self.db)
        self.asset_repo = DeliveryAssetRepo(self.db)
        self.audit_repo = AuditLogRepo(self.db)

    @property
    def effective_vault(self) -> Any:
        return _FallbackVault(self.vault)

    def set_event_callback(self, callback: EventCallback | None) -> None:
        self._event_callback = callback

    def _emit(self, event_type: str, payload: dict[str, Any]) -> None:
        if self._event_callback is None:
            return
        try:
            self._event_callback(event_type, {"event": event_type, "timestamp": utc_now_iso(), **payload})
        except Exception:
            pass

    def _resolve_region(self, language_code: str, region_code: str | None = None) -> RegionSpec:
        regions_cfg = self.config_loader.load_regions()
        if region_code and region_code.strip():
            return self.config_loader.get_region(region_code.strip().upper(), allow_fallback=True)
        lang_up = language_code.strip().upper()
        preferred_region = _LANGUAGE_DEFAULT_REGION.get(lang_up)
        if preferred_region:
            for reg in regions_cfg.regions:
                if reg.region_code.upper() == preferred_region:
                    return reg
        for reg in regions_cfg.regions:
            if reg.language_code.upper() == lang_up:
                return reg
        fallback = self.config_loader.get_region(regions_cfg.fallback_region, allow_fallback=True)
        return fallback.model_copy(update={"language_code": lang_up})

    # ------------------------------------------------------------------
    # 健康检查 / 品类 / 参考池（Stage 1 & Stage 2）
    # ------------------------------------------------------------------

    def health(self) -> dict[str, Any]:
        categories = list_categories(self.config_loader, enabled_only=True)
        with self.db.read_conn() as conn:
            pool_count = int(conn.execute("SELECT COUNT(*) FROM reference_pools").fetchone()[0])
            app_count = int(conn.execute("SELECT COUNT(*) FROM reference_apps").fetchone()[0])
            batch_count = int(conn.execute("SELECT COUNT(*) FROM creative_batches").fetchone()[0])
            snapshot_count = int(conn.execute("SELECT COUNT(*) FROM reference_snapshots").fetchone()[0])
        enabled_providers = self.registry.list_plugin_ids(enabled_only=True)
        vault_ready = bool(self.vault.vault_path.exists())
        return {
            "status": "ok",
            "version": _resolve_version(),
            "category_count": len(categories),
            "pool_count": pool_count,
            "app_count": app_count,
            "snapshot_count": snapshot_count,
            "batch_count": batch_count,
            "enabled_providers": enabled_providers,
            "vault_configured": vault_ready,
            "vault_key_count": len(self.effective_vault.list_keys()) if vault_ready else 0,
            "db_name": self.db.db_path.name,
        }

    def list_categories(
        self,
        *,
        reload: bool = False,
        enabled_only: bool = True,
        monetization_mode: str | None = None,
    ) -> dict[str, Any]:
        mode_filter = monetization_mode if monetization_mode in {"regular", "reward"} else None
        cats = list_categories(
            self.config_loader,
            enabled_only=enabled_only,
            monetization_mode=mode_filter,  # type: ignore[arg-type]
            reload=reload,
        )
        items: list[dict[str, Any]] = []
        for cat in cats:
            d = cat.model_dump(mode="json")
            d["monetization_mode"] = get_monetization_mode(cat)
            d["scene_count"] = len(cat.scenes) or len(list_scene_candidates(cat, min_count=8, max_count=12))
            d["yaml_source"] = str((self.config_loader.categories_dir / f"{cat.category_id}.yaml").name)
            items.append(d)
        return {
            "categories": items,
            "count": len(items),
            "yaml_source": str(self.config_loader.categories_dir),
            "loaded_at": utc_now_iso(),
        }

    def _serialize_pool_app(self, app: ReferenceAppEvidence) -> dict[str, Any]:
        data = app.model_dump(mode="json")
        meta = dict(app.metadata)
        local_paths = [
            p
            for p in (meta.get("local_media_paths") or [])
            if isinstance(p, str) and p.strip()
        ]
        shot_paths = [
            p
            for p in (meta.get("screenshot_paths") or [])
            if isinstance(p, str) and p.strip()
        ]
        merged_paths = list(dict.fromkeys([*shot_paths, *local_paths]))
        existing_paths = [p for p in merged_paths if Path(p).exists() and Path(p).is_file()]
        data["status"] = str(meta.get("legacy_status") or meta.get("status") or "active")
        data["local_media_paths"] = existing_paths or local_paths
        data["screenshot_paths"] = existing_paths or merged_paths
        data["preview_urls"] = [_build_reference_media_url(p) for p in existing_paths[:4]]
        data["thumbnail_url"] = data["preview_urls"][0] if data["preview_urls"] else ""
        return data

    def _get_latest_snapshot_for_pool(
        self,
        *,
        pool_id: str | None = None,
        category_id: str | None = None,
    ) -> ReferencePoolSnapshot | None:
        with self.db.read_conn() as conn:
            if pool_id:
                row = conn.execute(
                    """
                    SELECT payload_json FROM reference_snapshots
                    WHERE pool_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (pool_id,),
                ).fetchone()
            elif category_id:
                row = conn.execute(
                    """
                    SELECT payload_json FROM reference_snapshots
                    WHERE category_id = ?
                    ORDER BY created_at DESC LIMIT 1
                    """,
                    (category_id,),
                ).fetchone()
            else:
                row = None
        if row is None:
            return None
        return ReferencePoolSnapshot.model_validate_json(row["payload_json"])

    def list_pools(self, *, category_id: str | None = None) -> dict[str, Any]:
        with self.db.read_conn() as conn:
            if category_id:
                rows = conn.execute(
                    "SELECT * FROM reference_pools WHERE category_id = ? ORDER BY pool_id ASC",
                    (category_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM reference_pools ORDER BY category_id ASC, pool_id ASC").fetchall()

        pools: list[dict[str, Any]] = []
        for row in rows:
            pool_id = str(row["pool_id"])
            meta = _safe_json_loads(row["metadata_json"], {})
            apps = self.app_repo.list_by_pool(pool_id)
            serialized_apps = [self._serialize_pool_app(app) for app in apps]
            pools.append(
                {
                    "pool_id": pool_id,
                    "name": row["display_name"] or pool_id,
                    "display_name": row["display_name"] or pool_id,
                    "category_id": row["category_id"],
                    "region_code": row["region_code"],
                    "language_code": row["language_code"],
                    "source_kind": row["source_kind"],
                    "monetization_mode": meta.get("monetization_mode", "regular"),
                    "metadata": meta,
                    "app_count": len(serialized_apps),
                    "apps": serialized_apps,
                }
            )

        latest_snap = self._get_latest_snapshot_for_pool(
            category_id=category_id,
            pool_id=pools[0]["pool_id"] if category_id and len(pools) == 1 else None,
        )
        return {
            "pools": pools,
            "count": len(pools),
            "latest_snapshot": latest_snap.model_dump(mode="json") if latest_snap is not None else None,
        }

    def _prepare_app_for_snapshot(
        self,
        app: ReferenceAppEvidence,
        *,
        category: CategorySpec,
    ) -> ReferenceAppEvidence:
        meta = dict(app.metadata)
        existing_shots = meta.get("screenshot_paths") or []
        local_media = meta.get("local_media_paths") or []
        if not existing_shots and local_media:
            meta["screenshot_paths"] = list(local_media)
        if not meta.get("category_id"):
            meta["category_id"] = category.category_id
        if not meta.get("monetization_mode"):
            meta["monetization_mode"] = get_monetization_mode(category)
        return app.model_copy(update={"metadata": meta})

    def freeze_snapshot(
        self,
        *,
        pool_id: str,
        category_id: str | None = None,
        app_ids: Sequence[str] | None = None,
        region_code: str = "US",
        language_code: str = "EN",
        validate_files_exist: bool = False,
    ) -> FrozenReferencePool:
        pool_row = self.pool_repo.get(pool_id)
        if pool_row is None:
            raise FileNotFoundError(f"未找到参考池: {pool_id}")
        resolved_cat_id = category_id or str(pool_row["category_id"])
        category = get_category(self.config_loader, resolved_cat_id)
        region = self._resolve_region(language_code or str(pool_row["language_code"]), region_code or str(pool_row["region_code"]))

        apps = self.app_repo.list_by_pool(pool_id)
        if not apps:
            raise ValidationBlockedError(f"参考池 '{pool_id}' 内无参考应用，无法冻结快照")

        if app_ids:
            wanted = {aid.strip() for aid in app_ids if aid and aid.strip()}
            selected = [a for a in apps if a.app_id in wanted]
            if not selected:
                raise ValidationBlockedError(f"所选 app_ids 在参考池 '{pool_id}' 中不存在")
        else:
            # 优先选择有本地缓存截图的 active 应用作为主参考
            active_apps = [
                a for a in apps if str(a.metadata.get("legacy_status") or a.metadata.get("status") or "active") == "active"
            ]
            ordered = sorted(
                active_apps or apps,
                key=lambda a: (
                    0 if (a.metadata.get("local_media_paths") or a.metadata.get("screenshot_paths")) else 1,
                    a.app_id,
                ),
            )
            selected = ordered[:6]

        prepared = [self._prepare_app_for_snapshot(a, category=category) for a in selected]
        primary_app = prepared[0]
        auxiliary_apps = prepared[1:6]

        # 避免重复 snapshot_id 冲突：生成带短随机后缀的不可变快照 ID
        snap_id = f"snap_{pool_id[:10]}_{category.category_id}_{region.region_code.lower()}_{uuid.uuid4().hex[:8]}"
        frozen = build_reference_pool_snapshot(
            pool_id,
            category,
            region,
            primary_app=primary_app,
            auxiliary_apps=auxiliary_apps,
            snapshot_id=snap_id,
            validate_files_exist=validate_files_exist,
            pool_repo=self.pool_repo,
            app_repo=self.app_repo,
            snapshot_repo=self.snapshot_repo,
        )
        self.audit_repo.write(
            event_type="snapshot_frozen",
            actor="pipeline",
            payload={
                "pool_id": pool_id,
                "snapshot_id": frozen.snapshot_id,
                "snapshot_hash": frozen.snapshot_fingerprint,
                "category_id": category.category_id,
                "app_count": len(frozen.snapshot.apps),
            },
        )
        self._emit(
            "stage",
            {
                "stage": "reference_pool",
                "message": f"参考池快照已冻结：{frozen.snapshot_id}",
                "snapshot_id": frozen.snapshot_id,
                "snapshot_hash": frozen.snapshot_fingerprint,
            },
        )
        return frozen

    # ------------------------------------------------------------------
    # Stage 3：灵感发现、6 层多样性与 901–903/906 文案规划
    # ------------------------------------------------------------------

    def _enrich_diversity_report(
        self,
        raw_report: Any,
        intents: Sequence[CreativeIntent],
        cooldown_hits: int = 0,
    ) -> dict[str, Any]:
        report = raw_report.model_dump(mode="json") if hasattr(raw_report, "model_dump") else dict(raw_report)
        style_dist = Counter(it.style_id for it in intents)
        mode_dist = Counter(
            "live" if it.style_id == "natural_lifestyle_photo" else "stylized"
            for it in intents
        )
        unique_ss = len({(it.style_id, it.diversity_signature.scene_hash) for it in intents})
        report["style_distribution"] = dict(style_dist)
        report["subject_mode_distribution"] = dict(mode_dist)
        report["unique_style_scene_count"] = unique_ss
        report["cooldown_hits"] = cooldown_hits
        return report

    def _resolve_or_freeze_snapshot(
        self,
        *,
        category_id: str,
        language_code: str,
        region_code: str,
        snapshot_id: str | None = None,
        pool_id: str | None = None,
    ) -> ReferencePoolSnapshot:
        if snapshot_id:
            found = self.snapshot_repo.get(snapshot_id)
            if found is None:
                raise FileNotFoundError(f"未找到参考池快照: {snapshot_id}")
            return found

        existing = self._get_latest_snapshot_for_pool(pool_id=pool_id, category_id=category_id)
        if existing is not None:
            return existing

        target_pool_id = pool_id
        if not target_pool_id:
            with self.db.read_conn() as conn:
                row = conn.execute(
                    "SELECT pool_id FROM reference_pools WHERE category_id = ? ORDER BY pool_id ASC LIMIT 1",
                    (category_id,),
                ).fetchone()
            if row is not None:
                target_pool_id = str(row["pool_id"])

        if not target_pool_id:
            raise ValidationBlockedError(f"品类 '{category_id}' 尚无可用参考池或快照，请先创建并冻结参考池")

        frozen = self.freeze_snapshot(
            pool_id=target_pool_id,
            category_id=category_id,
            region_code=region_code,
            language_code=language_code,
            validate_files_exist=False,
        )
        return frozen.snapshot

    def plan_batch(
        self,
        *,
        category_id: str,
        language_code: str = "EN",
        region_code: str | None = None,
        set_count: int = 12,
        live_ratio: float = DEFAULT_LIVE_RATIO,
        provider_id: str = "seedream55",
        snapshot_id: str | None = None,
        pool_id: str | None = None,
        batch_id: str | None = None,
        copy_seed_overrides: Mapping[int, Mapping[str, Any]] | None = None,
        manual_prompt_review: bool = False,
        use_llm_director: bool = True,
        auto_refresh_signals: bool = True,
        execution_mode: str = "full",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        if not (1 <= int(set_count) <= 20):
            raise ValidationBlockedError(f"set_count 必须在 1–20 之间（推荐 10–20），当前值: {set_count}")
        eff_mode = "master_first" if str(execution_mode).strip().lower() == "master_first" else "full"

        category = get_category(self.config_loader, category_id)
        region = self._resolve_region(language_code, region_code)
        provider_cfg = self.config_loader.get_provider(provider_id)
        snapshot = self._resolve_or_freeze_snapshot(
            category_id=category.category_id,
            language_code=region.language_code,
            region_code=region.region_code,
            snapshot_id=snapshot_id,
            pool_id=pool_id,
        )

        resolved_batch_id = batch_id or f"batch_{category.category_id}_{region.language_code.lower()}_{uuid.uuid4().hex[:8]}"
        run_id = f"run_{resolved_batch_id}_{uuid.uuid4().hex[:6]}"

        self._emit(
            "stage",
            {
                "batch_id": resolved_batch_id,
                "stage": "planning",
                "message": f"开始规划 {category.category_id} ({region.language_code}) {set_count} 套创意意图",
            },
        )

        # 先构建 Stage 3 结果（暂不直接落库 intent，确保先写入父表 creative_batches 满足外键约束）
        built = build_creative_intents(
            batch_id=resolved_batch_id,
            category=category,
            region=region,
            snapshot=snapshot,
            config_loader=self.config_loader,
            set_count=int(set_count),
            intent_repo=self.intent_repo,
            signal_repo=self.signal_repo,
            live_ratio=float(live_ratio),
            copy_seed_overrides=copy_seed_overrides,
            use_llm_director=use_llm_director,
            auto_refresh_signals=auto_refresh_signals,
            http_client=self.http_client,
            vault=self.effective_vault,
            persist=False,
        )

        recent_cooldown_intents = self.intent_repo.recent_for_cooldown(
            category.category_id,
            region.language_code,
            recent_batches=category.cooldown_batches,
            exclude_batch_id=resolved_batch_id,
        )
        recent_scene_hashes = {it.diversity_signature.scene_hash for it in recent_cooldown_intents}
        cooldown_hits = sum(
            1 for it in built.intents if it.diversity_signature.scene_hash in recent_scene_hashes
        )
        diversity_report = self._enrich_diversity_report(
            built.diversity_report, built.intents, cooldown_hits=cooldown_hits
        )

        est_calls_per_set = 1 if eff_mode == "master_first" else provider_cfg.max_calls_per_set
        gate0_eval = build_gate0_evaluation(
            batch_id=resolved_batch_id,
            category_id=category.category_id,
            language_code=region.language_code,
            monetization_mode=get_monetization_mode(category),
            set_count=int(set_count),
            provider_id=provider_cfg.provider_id,
            geometry_mode=provider_cfg.geometry_mode,
            max_calls_per_set=est_calls_per_set,
            diversity_report=diversity_report,
            auto_repair_count=len(built.auto_repairs),
            manual_prompt_review=manual_prompt_review,
        )

        plan = BatchPlan(
            batch_id=resolved_batch_id,
            run_id=run_id,
            category_id=category.category_id,
            region_code=region.region_code,
            language_code=region.language_code,
            provider_id=provider_cfg.provider_id,
            set_count=int(set_count),
            max_calls_per_set=provider_cfg.max_calls_per_set,
            estimated_total_calls=int(set_count) * est_calls_per_set,
            dry_run=dry_run,
        )
        self.batch_repo.create(plan, status="planned", gate=gate0_eval.summary)

        saved_intents: list[CreativeIntent] = []
        for intent in built.intents:
            saved_intents.append(self.intent_repo.save(intent))

        # 写入生图前每条灵感信号
        for item in built.inspiration_run.items:
            for sig_id in item.signal_ids:
                self.signal_repo.save(
                    signal_id=f"{resolved_batch_id}:{sig_id}",
                    snapshot_id=snapshot.snapshot_id,
                    category_id=category.category_id,
                    region_code=region.region_code,
                    language_code=region.language_code,
                    pillar_id=item.pillar_trace.pillar_id,
                    angle=item.hook_cue or item.pillar_trace.angle,
                    payload={"source_mix": item.source_mix, "visual_cue": item.visual_cue},
                )

        # 持久化每条生图前 AutoRepairRecord 至 audit_logs
        for rec in built.auto_repairs:
            self.audit_repo.write(
                batch_id=resolved_batch_id,
                event_type="auto_repair",
                actor="stage3_auto_repair",
                severity="info",
                payload=rec.model_dump(mode="json"),
            )

        self.audit_repo.write(
            batch_id=resolved_batch_id,
            event_type="batch_planned",
            actor="pipeline",
            payload={
                "run_id": run_id,
                "snapshot_id": snapshot.snapshot_id,
                "snapshot_hash": snapshot.snapshot_hash,
                "inspiration_run_id": built.inspiration_run.inspiration_run_id,
                "set_count": int(set_count),
                "provider_id": provider_cfg.provider_id,
                "diversity_report": diversity_report,
                "auto_repair_count": len(built.auto_repairs),
                "gate0": gate0_eval.to_dict(),
            },
        )
        self._emit(
            "progress",
            {
                "batch_id": resolved_batch_id,
                "stage": "planned",
                "completed": int(set_count),
                "total": int(set_count),
                "message": f"已完成 {int(set_count)} 套创意意图规划（自动修复 {len(built.auto_repairs)} 条）",
            },
        )

        return {
            "batch_id": resolved_batch_id,
            "run_id": run_id,
            "category_id": category.category_id,
            "region_code": region.region_code,
            "language_code": region.language_code,
            "monetization_mode": get_monetization_mode(category),
            "provider_id": provider_cfg.provider_id,
            "set_count": int(set_count),
            "status": "planned",
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_hash": snapshot.snapshot_hash,
            "inspiration_run_id": built.inspiration_run.inspiration_run_id,
            "intents": [it.model_dump(mode="json") for it in saved_intents],
            "diversity_report": diversity_report,
            "auto_repairs": [r.model_dump(mode="json") for r in built.auto_repairs],
            "gate0": gate0_eval.to_dict(),
            "gate0_summary": gate0_eval.summary.model_dump(mode="json"),
        }

    # ------------------------------------------------------------------
    # Stage 4：供应商探活、Gate 0 确认与受限并发生成
    # ------------------------------------------------------------------

    def list_providers(self, *, live_check: bool = True) -> dict[str, Any]:
        eff_vault = self.effective_vault
        items: list[dict[str, Any]] = []
        for cfg in self.registry.list_configs(enabled_only=False):
            health_data: dict[str, Any]
            if live_check and cfg.enabled:
                try:
                    plugin = self.registry.get_plugin(cfg.provider_id, http_client=self.http_client, vault=eff_vault)
                    report = plugin.health_check(vault=eff_vault)
                    health_data = report.model_dump(mode="json")
                except Exception as exc:
                    health_data = {
                        "provider_id": cfg.provider_id,
                        "healthy": False,
                        "configured": False,
                        "status": "error",
                        "message": f"插件加载失败: {type(exc).__name__}",
                        "checked_at": utc_now_iso(),
                    }
            else:
                health_data = {
                    "provider_id": cfg.provider_id,
                    "healthy": False,
                    "configured": False,
                    "status": "probe_pending" if cfg.geometry_mode == "probe_pending" else "ok",
                    "message": "未执行实时探活",
                    "checked_at": utc_now_iso(),
                }
            items.append(
                {
                    "provider_id": cfg.provider_id,
                    "display_name": cfg.display_name,
                    "model_name": cfg.model_name,
                    "protocol": cfg.protocol,
                    "geometry_mode": cfg.geometry_mode,
                    "execution_topology": cfg.execution_topology,
                    "max_calls_per_set": cfg.max_calls_per_set,
                    "supports_custom_dimensions": cfg.supports_custom_dimensions,
                    "supports_master_reference": cfg.supports_master_reference,
                    "supported_sizes": {k: list(v) for k, v in cfg.supported_sizes.items()},
                    "enabled": cfg.enabled,
                    "healthy": bool(health_data.get("healthy", False)),
                    "status": str(health_data.get("status", "error")),
                    "health": health_data,
                }
            )
        return {"providers": items, "count": len(items)}

    def probe_provider(
        self,
        provider_id: str,
        *,
        sizes: Sequence[str] | None = None,
        live_dimensions: bool = False,
    ) -> dict[str, Any]:
        eff_vault = self.effective_vault
        plugin = self.registry.get_plugin(provider_id, http_client=self.http_client, vault=eff_vault)
        report = plugin.health_check(vault=eff_vault)
        result = report.model_dump(mode="json")
        result["health"] = dict(result)
        api_key_ref = f"{provider_id}.api_key"
        result["vault_fallback_used"] = bool(
            api_key_ref in _VAULT_FALLBACK_REFS
            and (
                (self.vault.get(api_key_ref) is None)
                and (eff_vault.get(api_key_ref) is not None)
            )
        )

        if live_dimensions:
            probe_fn = getattr(plugin, "probe_custom_dimensions", None)
            if callable(probe_fn):
                dim_sizes = tuple(sizes) if sizes else ("2910x480", "1940x1250")
                dim_res = probe_fn(sizes=dim_sizes, vault=eff_vault)
                result["dimension_probe"] = dim_res
        return result

    def _find_snapshot_for_intents(
        self,
        batch_row: dict[str, Any],
        intents: Sequence[CreativeIntent],
    ) -> ReferencePoolSnapshot:
        snap_id = intents[0].snapshot_id if intents else ""
        if snap_id:
            snap = self.snapshot_repo.get(snap_id)
            if snap is not None:
                return snap
        existing = self._get_latest_snapshot_for_pool(category_id=str(batch_row["category_id"]))
        if existing is not None:
            return existing
        raise ValidationBlockedError(f"批次 {batch_row['batch_id']} 缺少上游冻结快照，拒绝执行 Stage 4")

    def _collect_auto_repairs_for_batch(self, batch_id: str) -> list[AutoRepairRecord]:
        records: list[AutoRepairRecord] = []
        for entry in self.audit_repo.list_by_batch(batch_id):
            if entry.get("event_type") != "auto_repair":
                continue
            payload = _safe_json_loads(entry.get("payload_json"), {})
            if isinstance(payload, dict) and payload.get("rule_id"):
                try:
                    records.append(AutoRepairRecord.model_validate(payload))
                except Exception:
                    continue
        return records

    def _raw_manifest_path(self, batch_id: str) -> Path:
        return self.batches_data_dir / batch_id / "raw_paths.json"

    def _load_raw_paths_map(self, batch_id: str) -> dict[str, dict[str, str]]:
        path = self._raw_manifest_path(batch_id)
        if not path.exists():
            return {}
        data = _safe_json_loads(path.read_text(encoding="utf-8"), {})
        return data if isinstance(data, dict) else {}

    def _save_raw_paths_map(self, batch_id: str, mapping: dict[str, dict[str, str]]) -> None:
        path = self._raw_manifest_path(batch_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")

    def _masters_manifest_path(self, batch_id: str) -> Path:
        return self.batches_data_dir / batch_id / "masters_manifest.json"

    def generate_batch(
        self,
        batch_id: str,
        *,
        provider_id: str | None = None,
        confirm_gate0: bool = False,
        overlay_cta: bool = False,
        manual_prompt_review: bool = False,
        max_workers: int = 3,
        actor: str = "operator",
        execution_mode: str = "full",
        auto_export: bool = True,
    ) -> dict[str, Any]:
        eff_mode = "master_first" if str(execution_mode).strip().lower() == "master_first" else "full"
        batch_row = self.batch_repo.get(batch_id)
        if batch_row is None:
            raise FileNotFoundError(f"未找到批次: {batch_id}")

        intents = self.intent_repo.list_by_batch(batch_id)
        if not intents:
            raise ValidationBlockedError(f"批次 {batch_id} 无 CreativeIntent 记录，无法派发生图")

        snapshot = self._find_snapshot_for_intents(batch_row, intents)
        category = get_category(self.config_loader, str(batch_row["category_id"]))
        cta_presets = self.config_loader.load_cta_presets()
        styles_map = {s.style_id: s for s in self.config_loader.load_styles().styles}

        eff_provider_id = (provider_id or str(batch_row["provider_id"])).strip()
        provider_cfg = self.config_loader.get_provider(eff_provider_id)
        plan_data = _safe_json_loads(batch_row.get("plan_json"), {})
        run_id = str(batch_row["run_id"] or plan_data.get("run_id") or f"run_{batch_id}")

        # 组装最新 Gate 0 评估
        repairs = self._collect_auto_repairs_for_batch(batch_id)
        div_report: dict[str, Any] = {}
        for entry in self.audit_repo.list_by_batch(batch_id):
            if entry.get("event_type") == "batch_planned":
                pl = _safe_json_loads(entry.get("payload_json"), {})
                if isinstance(pl.get("diversity_report"), dict):
                    div_report = pl["diversity_report"]

        est_calls_per_set = 1 if eff_mode == "master_first" else provider_cfg.max_calls_per_set
        gate0_eval = build_gate0_evaluation(
            batch_id=batch_id,
            category_id=category.category_id,
            language_code=str(batch_row["language_code"]),
            monetization_mode=get_monetization_mode(category),
            set_count=len(intents),
            provider_id=eff_provider_id,
            geometry_mode=provider_cfg.geometry_mode,
            max_calls_per_set=est_calls_per_set,
            diversity_report=div_report or None,
            auto_repair_count=len(repairs),
            manual_prompt_review=manual_prompt_review,
        )

        # 严格执行 Gate 0 门禁（未确认或手动审阅直接抛 WaitingHumanError 退出码 10）
        try:
            approved_gate = enforce_gate0(
                gate0_eval,
                confirm_gate0=confirm_gate0,
                manual_prompt_review=manual_prompt_review,
                actor=actor,
            )
        except WaitingHumanError as exc:
            self.batch_repo.update_status(batch_id, status="waiting_human", gate=gate0_eval.summary)
            self.audit_repo.write(
                batch_id=batch_id,
                event_type="gate0_paused",
                actor=actor,
                severity="warn",
                payload={"reason": exc.details.get("reason", "waiting_human"), "gate0": gate0_eval.to_dict()},
            )
            self._emit(
                "stage",
                {
                    "batch_id": batch_id,
                    "stage": "waiting_human",
                    "message": exc.message,
                },
            )
            raise

        self.batch_repo.update_status(batch_id, status="generating", gate=approved_gate)
        self.audit_repo.write(
            batch_id=batch_id,
            event_type="gate0_approved",
            actor=actor,
            payload={"provider_id": eff_provider_id, "estimated_calls": approved_gate.estimated_calls, "execution_mode": eff_mode},
        )
        self._emit(
            "stage",
            {
                "batch_id": batch_id,
                "stage": "generating",
                "completed": 0,
                "total": len(intents),
                "message": f"Gate 0 已确认（{eff_mode}），开始使用 {eff_provider_id} 并发生成 {len(intents)} 套物料",
            },
        )

        eff_vault = self.effective_vault
        plugin = self.registry.get_plugin(eff_provider_id, http_client=self.http_client, vault=eff_vault)
        ledger = DispatchLedger(self.ledger_repo, max_calls_per_set=provider_cfg.max_calls_per_set)
        batch_work_dir = self.batches_data_dir / batch_id
        raw_paths_map = self._load_raw_paths_map(batch_id)

        # 发图前先整批渲染并执行跨套 Prompt 语义 Jaccard 去重自动修复
        rendered_list = [
            plugin.render_prompts(
                it,
                snapshot,
                category=category,
                style_spec=styles_map.get(it.style_id),
                cta_presets=cta_presets,
            )
            for it in intents
        ]
        deduped_prompt_sets, prompt_repairs = lint_and_repair_prompt_batch(rendered_list, intents)
        for rec in prompt_repairs:
            self.audit_repo.write(
                batch_id=batch_id,
                event_type="auto_repair",
                actor="stage4_prompt_dedup",
                severity="info",
                payload=rec.model_dump(mode="json"),
            )
        ps_by_intent = {ps.intent_id: ps for ps in deduped_prompt_sets}

        def _run_one_set(intent: CreativeIntent) -> tuple[CreativeIntent, FinalizedSetResult, dict[str, str]]:
            prompt_set = ps_by_intent[intent.intent_id]
            if eff_mode == "master_first":
                master_specs = tuple(sp for sp in prompt_set.specs if sp.spec_key == MASTER_SPEC_KEY)
                prompt_set = prompt_set.model_copy(update={"specs": master_specs})
            set_raw_dir = batch_work_dir / "raw" / intent.intent_id
            set_final_dir = batch_work_dir / "final" / intent.intent_id
            # Bug 修复：不再默认强制把 snapshot 原始带字商店截图透传给插件 Hop 1，避免绕过防抄图保护
            raw_results = plugin.execute_set(
                prompt_set,
                run_id=run_id,
                output_dir=set_raw_dir,
                ledger=ledger,
                vault=eff_vault,
                master_reference_paths=(),
                intent=intent,
                snapshot=snapshot,
            )
            finalized = plugin.finalize_set(raw_results, intent=intent, output_dir=set_final_dir)
            raw_map = {r.spec_key: r.local_path for r in raw_results}
            return intent, finalized, raw_map

        finalized_sets: list[FinalizedSetResult] = []
        completed_count = 0
        workers = max(1, min(int(max_workers), len(intents)))

        try:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {pool.submit(_run_one_set, it): it for it in intents}
                for fut in as_completed(future_map):
                    intent, finalized, raw_map = fut.result()
                    for asset in finalized.assets:
                        self.asset_repo.save(asset)
                    raw_paths_map[intent.intent_id] = raw_map
                    finalized_sets.append(finalized)
                    completed_count += 1
                    self._emit(
                        "asset",
                        {
                            "batch_id": batch_id,
                            "intent_id": intent.intent_id,
                            "set_index": intent.set_index,
                            "provider_id": eff_provider_id,
                            "completed": completed_count,
                            "total": len(intents),
                            "message": f"已完成第 {intent.set_index:02d} 套（{completed_count}/{len(intents)}）",
                        },
                    )
        except UncertainDispatchError as exc:
            self._save_raw_paths_map(batch_id, raw_paths_map)
            self.batch_repo.update_status(batch_id, status="uncertain")
            self.audit_repo.write(
                batch_id=batch_id,
                event_type="dispatch_uncertain",
                actor=eff_provider_id,
                severity="error",
                payload={"message": exc.message, "completed": completed_count},
            )
            self._emit("error", {"batch_id": batch_id, "message": f"外发状态不确定，已中止严禁重放：{exc.message}"})
            raise
        except PushLabV2Error as exc:
            self._save_raw_paths_map(batch_id, raw_paths_map)
            self.batch_repo.update_status(batch_id, status="failed")
            self.audit_repo.write(
                batch_id=batch_id,
                event_type="dispatch_failed",
                actor=eff_provider_id,
                severity="error",
                payload={"error_code": exc.error_code, "message": exc.message},
            )
            self._emit("error", {"batch_id": batch_id, "message": exc.message})
            raise

        self._save_raw_paths_map(batch_id, raw_paths_map)
        finalized_sets.sort(key=lambda s: next((it.set_index for it in intents if it.intent_id == s.intent_id), 0))

        if eff_mode == "master_first":
            self.batch_repo.update_status(batch_id, status="masters_ready")
            masters_info = [
                {
                    "intent_id": s.intent_id,
                    "set_index": next((it.set_index for it in intents if it.intent_id == s.intent_id), 0),
                    "master_path": s.assets[0].file_path if s.assets else "",
                    "raw_master_path": (raw_paths_map.get(s.intent_id) or {}).get(MASTER_SPEC_KEY, ""),
                }
                for s in finalized_sets
            ]
            mpath = self._masters_manifest_path(batch_id)
            mpath.parent.mkdir(parents=True, exist_ok=True)
            mpath.write_text(
                json.dumps({"batch_id": batch_id, "provider_id": eff_provider_id, "masters": masters_info}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            return {
                "batch_id": batch_id,
                "run_id": run_id,
                "provider_id": eff_provider_id,
                "execution_mode": "master_first",
                "status": "masters_ready",
                "gate0": approved_gate.model_dump(mode="json"),
                "set_count": len(finalized_sets),
                "masters": masters_info,
                "prompt_repairs_count": len(prompt_repairs),
            }

        self.batch_repo.update_status(batch_id, status="completed")

        export_result: dict[str, Any] | None = None
        if auto_export:
            export_result = self.export_batch(
                batch_id,
                overlay_cta=overlay_cta,
                provider_id=eff_provider_id,
            )

        self._emit(
            "done",
            {
                "batch_id": batch_id,
                "provider_id": eff_provider_id,
                "completed": len(finalized_sets),
                "total": len(intents),
                "message": f"批次 {batch_id} 生成完成（{len(finalized_sets)}/{len(intents)} 套）",
            },
        )
        return {
            "batch_id": batch_id,
            "run_id": run_id,
            "provider_id": eff_provider_id,
            "execution_mode": "full",
            "status": "exported" if export_result else "completed",
            "gate0": approved_gate.model_dump(mode="json"),
            "set_count": len(finalized_sets),
            "sets": [s.model_dump(mode="json") for s in finalized_sets],
            "prompt_repairs_count": len(prompt_repairs),
            "export": export_result,
            "manifest": export_result.get("manifest") if export_result else None,
        }

    def expand_batch_masters(
        self,
        batch_id: str,
        *,
        selected_intent_ids: Sequence[str] | None = None,
        provider_id: str | None = None,
        confirm_gate0: bool = False,
        overlay_cta: bool = False,
        max_workers: int = 3,
        actor: str = "operator",
        auto_export: bool = True,
    ) -> dict[str, Any]:
        """在 ``master_first`` 快筛后，仅对选中的 ``exact_625`` 母图并行展开衍生 3 尺寸（3 POST/套，防重放）。"""
        batch_row = self.batch_repo.get(batch_id)
        if batch_row is None:
            raise FileNotFoundError(f"未找到批次: {batch_id}")
        if not confirm_gate0:
            raise WaitingHumanError("展开衍生 3 尺寸前需传入 confirm_gate0=True", details={"batch_id": batch_id})

        intents = self.intent_repo.list_by_batch(batch_id)
        selected_set = set(selected_intent_ids) if selected_intent_ids else {it.intent_id for it in intents}
        target_intents = [it for it in intents if it.intent_id in selected_set]
        if not target_intents:
            raise ValidationBlockedError(f"批次 {batch_id} 无匹配的待展开母图 intent_id")

        snapshot = self._find_snapshot_for_intents(batch_row, intents)
        category = get_category(self.config_loader, str(batch_row["category_id"]))
        cta_presets = self.config_loader.load_cta_presets()
        styles_map = {s.style_id: s for s in self.config_loader.load_styles().styles}
        eff_provider_id = (provider_id or str(batch_row["provider_id"])).strip()
        provider_cfg = self.config_loader.get_provider(eff_provider_id)
        plan_data = _safe_json_loads(batch_row.get("plan_json"), {})
        run_id = str(batch_row["run_id"] or plan_data.get("run_id") or f"run_{batch_id}")

        raw_paths_map = self._load_raw_paths_map(batch_id)
        eff_vault = self.effective_vault
        plugin = self.registry.get_plugin(eff_provider_id, http_client=self.http_client, vault=eff_vault)
        ledger = DispatchLedger(self.ledger_repo, max_calls_per_set=provider_cfg.max_calls_per_set)
        batch_work_dir = self.batches_data_dir / batch_id

        def _expand_one(intent: CreativeIntent) -> tuple[CreativeIntent, FinalizedSetResult, dict[str, str]]:
            raw_map = dict(raw_paths_map.get(intent.intent_id) or {})
            master_raw_str = raw_map.get(MASTER_SPEC_KEY, "")
            if not master_raw_str or not Path(master_raw_str).exists():
                raise ValidationBlockedError(f"意图 {intent.intent_id} 缺少已生成的 exact_625 母图文件")
            full_ps = plugin.render_prompts(
                intent,
                snapshot,
                category=category,
                style_spec=styles_map.get(intent.style_id),
                cta_presets=cta_presets,
            )
            derived_specs = tuple(sp for sp in full_ps.specs if sp.spec_key != MASTER_SPEC_KEY)
            set_raw_dir = batch_work_dir / "raw" / intent.intent_id
            set_final_dir = batch_work_dir / "final" / intent.intent_id
            master_raw_path = Path(master_raw_str)
            # 逐个调用插件 _dispatch_one 复用本套 exact_625 母图，严格 3 POST、零重放母图
            if not hasattr(plugin, "_dispatch_one"):
                raise ValidationBlockedError(f"供应商 {eff_provider_id} 暂不支持 master_first 分步展开")
            raw_results = []
            for sp in derived_specs:
                import inspect
                sig = inspect.signature(plugin._dispatch_one)
                kwargs: dict[str, Any] = {
                    "run_id": run_id,
                    "intent_id": intent.intent_id,
                    "output_dir": set_raw_dir,
                    "ledger": ledger,
                    "base_url": plugin._resolve_credentials(eff_vault)[0],
                    "api_key": plugin._resolve_credentials(eff_vault)[1],
                }
                if "master_anchor_path" in sig.parameters:
                    kwargs["master_anchor_path"] = master_raw_path
                else:
                    kwargs["ref_paths"] = (master_raw_path,)
                res = plugin._dispatch_one(sp, **kwargs)
                raw_results.append(res)
                raw_map[sp.spec_key] = res.local_path
            finalized = plugin.finalize_set(raw_results, intent=intent, output_dir=set_final_dir)
            return intent, finalized, raw_map

        expanded_sets: list[FinalizedSetResult] = []
        with ThreadPoolExecutor(max_workers=max(1, min(int(max_workers), len(target_intents)))) as pool:
            futs = [pool.submit(_expand_one, it) for it in target_intents]
            for fut in as_completed(futs):
                intent, finalized, raw_map = fut.result()
                for asset in finalized.assets:
                    self.asset_repo.save(asset)
                raw_paths_map[intent.intent_id] = raw_map
                expanded_sets.append(finalized)

        self._save_raw_paths_map(batch_id, raw_paths_map)
        self.batch_repo.update_status(batch_id, status="completed")
        export_result = (
            self.export_batch(batch_id, overlay_cta=overlay_cta, provider_id=eff_provider_id)
            if auto_export
            else None
        )
        return {
            "batch_id": batch_id,
            "provider_id": eff_provider_id,
            "status": "exported" if export_result else "completed",
            "expanded_count": len(expanded_sets),
            "export": export_result,
        }

    # ------------------------------------------------------------------
    # 多源灵感查询、刷新与外部入库
    # ------------------------------------------------------------------

    def list_signals(
        self,
        *,
        category_id: str | None = None,
        region_code: str | None = None,
        active_only: bool = False,
        limit: int = 100,
    ) -> dict[str, Any]:
        if active_only and category_id and region_code:
            rows = self.signal_repo.list_active(category_id, region_code, limit=limit)
        else:
            rows = self.signal_repo.list_all(category_id=category_id, region_code=region_code, limit=limit)
        return {"signals": rows, "count": len(rows)}

    def refresh_signals(
        self,
        *,
        category_id: str,
        language_code: str = "EN",
        region_code: str | None = None,
        snapshot_id: str | None = None,
        allow_network: bool = True,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        category = get_category(self.config_loader, category_id)
        region = self._resolve_region(language_code, region_code)
        snapshot = self._resolve_or_freeze_snapshot(
            category_id=category.category_id,
            language_code=region.language_code,
            region_code=region.region_code,
            snapshot_id=snapshot_id,
        )
        service = SignalRefreshService(
            self.config_loader.config_dir,
            http_client=self.http_client,
            vault=self.effective_vault,
        )
        res = service.ensure_fresh_signals(
            category,
            region,
            snapshot,
            signal_repo=self.signal_repo,
            allow_network=allow_network,
            force_refresh=force_refresh,
        )
        return res.model_dump(mode="json")

    def ingest_signals(
        self,
        records: Sequence[Mapping[str, Any]],
        *,
        category_id: str,
        language_code: str = "EN",
        region_code: str | None = None,
        snapshot_id: str | None = None,
    ) -> dict[str, Any]:
        region = self._resolve_region(language_code, region_code)
        eff_snapshot_id = (snapshot_id or "").strip()
        if not eff_snapshot_id or eff_snapshot_id == "external_daily" or self.snapshot_repo.get(eff_snapshot_id) is None:
            resolved_snap = self._resolve_or_freeze_snapshot(
                category_id=category_id,
                language_code=region.language_code,
                region_code=region.region_code,
                snapshot_id=eff_snapshot_id if (eff_snapshot_id and eff_snapshot_id != "external_daily") else None,
            )
            eff_snapshot_id = resolved_snap.snapshot_id
        service = SignalRefreshService(
            self.config_loader.config_dir,
            http_client=self.http_client,
            vault=self.effective_vault,
        )
        ingested = service.ingest_external_signals(
            records,
            category_id=category_id,
            region_code=region.region_code,
            language_code=region.language_code,
            snapshot_id=eff_snapshot_id,
            signal_repo=self.signal_repo,
        )
        return {
            "category_id": category_id,
            "region_code": region.region_code,
            "language_code": region.language_code,
            "snapshot_id": eff_snapshot_id,
            "ingested_count": len(ingested),
            "signals": [s.model_dump(mode="json") for s in ingested],
        }

    # ------------------------------------------------------------------
    # Stage 5：导出交付包与批次状态查询
    # ------------------------------------------------------------------

    def export_batch(
        self,
        batch_id: str,
        *,
        overlay_cta: bool = False,
        provider_id: str | None = None,
        folder_name: str | None = None,
        embed_preview_images: bool = False,
    ) -> dict[str, Any]:
        batch_row = self.batch_repo.get(batch_id)
        if batch_row is None:
            raise FileNotFoundError(f"未找到批次: {batch_id}")

        intents = self.intent_repo.list_by_batch(batch_id)
        assets = self.asset_repo.list_by_batch(batch_id)
        if not assets:
            raise ValidationBlockedError(f"批次 {batch_id} 尚无已完成交付资产，无法导出")

        assets_by_intent: dict[str, list[FinalizedAsset]] = {}
        for asset in assets:
            assets_by_intent.setdefault(asset.intent_id, []).append(asset)

        raw_paths_map = self._load_raw_paths_map(batch_id)
        repairs = self._collect_auto_repairs_for_batch(batch_id)
        cta_presets = self.config_loader.load_cta_presets()

        items: list[BundleItemInput] = []
        for intent in intents:
            intent_assets = assets_by_intent.get(intent.intent_id)
            if not intent_assets:
                continue
            if provider_id:
                filtered = [a for a in intent_assets if a.provider_id == provider_id]
                if filtered:
                    intent_assets = filtered
            by_provider: dict[str, dict[str, str]] = {}
            for a in intent_assets:
                by_provider.setdefault(a.provider_id, {})[a.spec_key] = a.file_path
            for pid, spec_map in by_provider.items():
                items.append(
                    BundleItemInput(
                        intent=intent,
                        provider_id=pid,
                        spec_paths=spec_map,
                        raw_paths=raw_paths_map.get(intent.intent_id, {}),
                        repairs=repairs,
                    )
                )

        if not items:
            raise ValidationBlockedError(f"批次 {batch_id} 未匹配到可导出的物料集合")

        overlay_processor = (
            ButtonOverlayPostProcessor(OverlayConfig(enabled=True), cta_presets=cta_presets)
            if overlay_cta
            else None
        )
        bundle = write_delivery_bundle(
            items,
            output_root=self.output_root,
            batch_id=batch_id,
            prefix=str(batch_row["category_id"]),
            category_id=str(batch_row["category_id"]),
            language_code=str(batch_row["language_code"]),
            provider_id=provider_id or str(batch_row["provider_id"]),
            folder_name=folder_name,
            overlay_processor=overlay_processor,
            cta_presets=cta_presets,
            embed_preview_images=embed_preview_images,
        )

        manifest_dict = bundle.manifest.model_dump(mode="json") if bundle.manifest else None
        export_dir = bundle.manifest.export_dir if bundle.manifest else ""
        self.batch_repo.update_status(batch_id, status="exported")
        self.audit_repo.write(
            batch_id=batch_id,
            event_type="batch_exported",
            actor="pipeline",
            payload={
                "export_dir": export_dir,
                "manifest_hash": manifest_dict.get("manifest_hash", "") if manifest_dict else "",
                "overlay_cta": overlay_cta,
                "set_count": len(bundle.sets),
            },
        )
        self._emit(
            "stage",
            {
                "batch_id": batch_id,
                "stage": "exported",
                "message": f"交付包已导出：{Path(export_dir).name if export_dir else batch_id}",
                "export_dir": export_dir,
            },
        )
        return {
            "batch_id": batch_id,
            "export_dir": export_dir,
            "manifest": manifest_dict,
            "bundle": bundle.model_dump(mode="json"),
        }

    def list_batches(self, *, limit: int = 50) -> list[dict[str, Any]]:
        with self.db.read_conn() as conn:
            rows = conn.execute(
                """
                SELECT batch_id, run_id, category_id, region_code, language_code,
                       provider_id, set_count, status, gate_status, created_at, updated_at
                FROM creative_batches
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def resolve_batch_export_dir(self, batch_id: str) -> Path | None:
        logs = self.audit_repo.list_by_batch(batch_id)
        for entry in reversed(logs):
            if entry.get("event_type") == "batch_exported":
                payload = _safe_json_loads(entry.get("payload_json"), {})
                raw_dir = payload.get("export_dir")
                if isinstance(raw_dir, str) and raw_dir.strip():
                    candidate = Path(raw_dir).resolve()
                    if candidate.exists() and candidate.is_dir():
                        return candidate
        return None

    def get_batch_status(self, batch_id: str) -> dict[str, Any]:
        batch_row = self.batch_repo.get(batch_id)
        if batch_row is None:
            raise FileNotFoundError(f"未找到批次: {batch_id}")

        intents = self.intent_repo.list_by_batch(batch_id)
        assets = self.asset_repo.list_by_batch(batch_id)
        logs = self.audit_repo.list_by_batch(batch_id)
        raw_paths_map = self._load_raw_paths_map(batch_id)

        div_report: dict[str, Any] = {}
        auto_repairs: list[dict[str, Any]] = []
        latest_export_dir = ""
        for entry in logs:
            etype = entry.get("event_type")
            pl = _safe_json_loads(entry.get("payload_json"), {})
            if etype == "batch_planned" and isinstance(pl.get("diversity_report"), dict):
                div_report = pl["diversity_report"]
            elif etype == "auto_repair" and isinstance(pl, dict):
                auto_repairs.append(pl)
            elif etype == "batch_exported" and isinstance(pl.get("export_dir"), str):
                latest_export_dir = pl["export_dir"]

        manifest_data: dict[str, Any] | None = None
        bundle_file_map: dict[tuple[str, str], str] = {}
        if latest_export_dir:
            export_path = Path(latest_export_dir)
            manifest_path = export_path / "export_manifest.json"
            if manifest_path.exists():
                manifest_data = _safe_json_loads(manifest_path.read_text(encoding="utf-8"), None)
            bundle_path = export_path / "delivery_bundle.json"
            if bundle_path.exists():
                bundle_doc = _safe_json_loads(bundle_path.read_text(encoding="utf-8"), {})
                for bset in bundle_doc.get("sets") or []:
                    b_intent = str(bset.get("intent_id") or "")
                    for ba in bset.get("assets") or []:
                        b_spec = str(ba.get("spec_key") or "")
                        b_file = str(ba.get("file_path") or "")
                        if b_intent and b_spec and b_file:
                            bundle_file_map[(b_intent, b_spec)] = Path(b_file).name

        assets_by_intent: dict[str, list[dict[str, Any]]] = {}
        master_625_map: dict[str, Path] = {}
        for asset in assets:
            ad = asset.model_dump(mode="json")
            raw_p = raw_paths_map.get(asset.intent_id, {}).get(asset.spec_key, "")
            ad["raw_path"] = raw_p
            mapped_name = bundle_file_map.get((asset.intent_id, asset.spec_key))
            if mapped_name:
                ad["media_path"] = mapped_name
            elif latest_export_dir:
                fname = Path(asset.file_path).name
                if (Path(latest_export_dir) / fname).exists():
                    ad["media_path"] = fname
            assets_by_intent.setdefault(asset.intent_id, []).append(ad)
            if asset.spec_key == "exact_625":
                p = Path(asset.file_path)
                if p.exists() and p.is_file():
                    master_625_map[asset.intent_id] = p

        clusters_list: list[dict[str, Any]] = []
        if len(master_625_map) >= 2:
            try:
                clusters, _obs = detect_batch_similarity_clusters(master_625_map)
                clusters_list = [
                    {
                        "cluster_id": cl.cluster_id,
                        "member_ids": list(cl.member_ids),
                        "min_phash_distance": cl.min_phash_distance,
                        "max_hist_similarity": cl.max_hist_similarity,
                    }
                    for cl in clusters
                ]
            except Exception:
                clusters_list = []

        sets_payload: list[dict[str, Any]] = []
        for it in intents:
            it_assets = assets_by_intent.get(it.intent_id, [])
            if not it_assets:
                continue
            all_obs = [obs for a in it_assets for obs in (a.get("observations") or [])]
            sets_payload.append(
                {
                    "intent_id": it.intent_id,
                    "batch_id": batch_id,
                    "set_index": it.set_index,
                    "provider_id": it_assets[0]["provider_id"],
                    "assets": it_assets,
                    "observations": all_obs,
                    "all_blocking_ok": all(not (o.get("blocking") and not o.get("passed")) for o in all_obs),
                }
            )

        plan_data = _safe_json_loads(batch_row.get("plan_json"), {})
        gate_data = _safe_json_loads(batch_row.get("gate_json"), {})
        run_id = str(batch_row["run_id"] or "")
        ledger_entries = self.ledger_repo.list_for_run(run_id) if run_id else []

        return {
            "batch_id": batch_id,
            "run_id": run_id,
            "category_id": batch_row["category_id"],
            "region_code": batch_row["region_code"],
            "language_code": batch_row["language_code"],
            "provider_id": batch_row["provider_id"],
            "set_count": batch_row["set_count"],
            "status": batch_row["status"],
            "gate_status": batch_row["gate_status"],
            "plan": plan_data,
            "gate0": gate_data,
            "intents": [it.model_dump(mode="json") for it in intents],
            "diversity_report": div_report,
            "auto_repairs": auto_repairs,
            "sets": sets_payload,
            "manifest": manifest_data,
            "export_dir": latest_export_dir,
            "similarity_clusters": clusters_list,
            "ledger_count": len(ledger_entries),
            "created_at": batch_row["created_at"],
            "updated_at": batch_row["updated_at"],
        }


__all__ = ["EventCallback", "PipelineOrchestrator"]
