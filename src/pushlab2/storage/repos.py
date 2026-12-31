"""PushLab v2 9 张核心表的类型化 Repository（Layer 1）。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from pushlab2.core.contracts import (
    BatchPlan,
    CreativeIntent,
    FinalizedAsset,
    Gate0Summary,
    PixelObservation,
    ReferenceAppEvidence,
    ReferencePoolSnapshot,
    utc_now_iso,
)
from pushlab2.core.errors import ValidationBlockedError
from pushlab2.core.vault import REDACTED_PLACEHOLDER, RedactedSecret
from pushlab2.storage.db import DatabaseManager

_SENSITIVE_KEY_SUBSTRINGS: tuple[str, ...] = (
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "authorization",
    "credential",
    "bearer",
)


def _redact_payload(value: Any) -> Any:
    """递归脱敏审计日志载荷中的敏感键名与 RedactedSecret 对象。"""
    if isinstance(value, RedactedSecret):
        return REDACTED_PLACEHOLDER
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if any(sub in key_str.lower() for sub in _SENSITIVE_KEY_SUBSTRINGS):
                cleaned[key_str] = REDACTED_PLACEHOLDER
            else:
                cleaned[key_str] = _redact_payload(v)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [_redact_payload(item) for item in value]
    return value


def _dumps(data: Any) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class ReferencePoolRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def upsert(
        self,
        *,
        pool_id: str,
        category_id: str,
        region_code: str,
        language_code: str,
        display_name: str = "",
        source_kind: str = "manual",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO reference_pools (
                    pool_id, category_id, region_code, language_code,
                    display_name, source_kind, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pool_id) DO UPDATE SET
                    category_id=excluded.category_id,
                    region_code=excluded.region_code,
                    language_code=excluded.language_code,
                    display_name=excluded.display_name,
                    source_kind=excluded.source_kind,
                    metadata_json=excluded.metadata_json,
                    updated_at=excluded.updated_at
                """,
                (
                    pool_id,
                    category_id,
                    region_code,
                    language_code,
                    display_name,
                    source_kind,
                    _dumps(metadata or {}),
                    now,
                    now,
                ),
            )

    def get(self, pool_id: str) -> dict[str, Any] | None:
        with self._db.read_conn() as conn:
            row = conn.execute("SELECT * FROM reference_pools WHERE pool_id = ?", (pool_id,)).fetchone()
            return dict(row) if row is not None else None


class ReferenceAppRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def upsert(self, pool_id: str, app: ReferenceAppEvidence) -> None:
        now = utc_now_iso()
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO reference_apps (
                    app_id, pool_id, package_name, title, store_url, region_code,
                    rating, installs_label, summary, evidence_json, metadata_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(pool_id, app_id) DO UPDATE SET
                    package_name=excluded.package_name,
                    title=excluded.title,
                    store_url=excluded.store_url,
                    region_code=excluded.region_code,
                    rating=excluded.rating,
                    installs_label=excluded.installs_label,
                    summary=excluded.summary,
                    evidence_json=excluded.evidence_json,
                    metadata_json=excluded.metadata_json
                """,
                (
                    app.app_id,
                    pool_id,
                    app.package_name,
                    app.title,
                    app.store_url,
                    app.region_code,
                    app.rating,
                    app.installs_label,
                    app.summary,
                    _dumps(app.evidence.model_dump(mode="json")),
                    _dumps(app.metadata),
                    now,
                ),
            )

    def list_by_pool(self, pool_id: str) -> list[ReferenceAppEvidence]:
        with self._db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM reference_apps WHERE pool_id = ? ORDER BY app_id ASC",
                (pool_id,),
            ).fetchall()
        results: list[ReferenceAppEvidence] = []
        for row in rows:
            results.append(
                ReferenceAppEvidence.model_validate(
                    {
                        "app_id": row["app_id"],
                        "package_name": row["package_name"],
                        "title": row["title"],
                        "store_url": row["store_url"],
                        "region_code": row["region_code"],
                        "rating": row["rating"],
                        "installs_label": row["installs_label"],
                        "summary": row["summary"],
                        "evidence": json.loads(row["evidence_json"]),
                        "metadata": json.loads(row["metadata_json"]),
                    }
                )
            )
        return results


class ReferenceSnapshotRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def save(self, snapshot: ReferencePoolSnapshot) -> ReferencePoolSnapshot:
        hashed = snapshot if snapshot.snapshot_hash else snapshot.with_hash()
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO reference_snapshots (
                    snapshot_id, pool_id, category_id, region_code, language_code,
                    snapshot_hash, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hashed.snapshot_id,
                    hashed.pool_id,
                    hashed.category_id,
                    hashed.region_code,
                    hashed.language_code,
                    hashed.snapshot_hash,
                    _dumps(hashed.model_dump(mode="json")),
                    hashed.created_at,
                ),
            )
        return hashed

    def get(self, snapshot_id: str) -> ReferencePoolSnapshot | None:
        with self._db.read_conn() as conn:
            row = conn.execute(
                "SELECT payload_json FROM reference_snapshots WHERE snapshot_id = ?",
                (snapshot_id,),
            ).fetchone()
        if row is None:
            return None
        return ReferencePoolSnapshot.model_validate_json(row["payload_json"])


class InspirationSignalRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def save(
        self,
        *,
        signal_id: str,
        snapshot_id: str,
        category_id: str,
        region_code: str,
        language_code: str,
        pillar_id: str,
        angle: str,
        payload: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> None:
        now = created_at or utc_now_iso()
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO inspiration_signals (
                    signal_id, snapshot_id, category_id, region_code, language_code,
                    pillar_id, angle, signal_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    signal_id,
                    snapshot_id,
                    category_id,
                    region_code.upper(),
                    language_code.upper(),
                    pillar_id,
                    angle,
                    _dumps(payload or {}),
                    now,
                ),
            )

    def save_signal_record(
        self,
        *,
        signal_id: str,
        snapshot_id: str,
        category_id: str,
        region_code: str,
        language_code: str,
        pillar_id: str,
        angle: str,
        payload: dict[str, Any],
        created_at: str | None = None,
    ) -> None:
        self.save(
            signal_id=signal_id,
            snapshot_id=snapshot_id,
            category_id=category_id,
            region_code=region_code,
            language_code=language_code,
            pillar_id=pillar_id,
            angle=angle,
            payload=payload,
            created_at=created_at,
        )

    def list_by_snapshot(self, snapshot_id: str) -> list[dict[str, Any]]:
        with self._db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM inspiration_signals WHERE snapshot_id = ? ORDER BY created_at ASC",
                (snapshot_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    @staticmethod
    def _is_row_expired(row: dict[str, Any], now_iso: str) -> bool:
        from datetime import datetime, timedelta, timezone

        try:
            now_dt = datetime.fromisoformat(now_iso.replace("Z", "+00:00"))
            if now_dt.tzinfo is None:
                now_dt = now_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            now_dt = datetime.now(timezone.utc)
        payload = json.loads(row.get("signal_json") or "{}") if isinstance(row.get("signal_json"), str) else (row.get("signal_json") or {})
        if payload.get("expired") is True:
            return True
        expires_at = payload.get("expires_at")
        if isinstance(expires_at, str) and expires_at.strip():
            try:
                exp_dt = datetime.fromisoformat(expires_at.strip().replace("Z", "+00:00"))
                if exp_dt.tzinfo is None:
                    exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                return now_dt > exp_dt
            except ValueError:
                pass
        ttl_days = payload.get("ttl_days")
        created_raw = str(row.get("created_at") or "")
        if isinstance(ttl_days, (int, float)) and ttl_days > 0 and created_raw:
            try:
                c_dt = datetime.fromisoformat(created_raw.replace("Z", "+00:00"))
                if c_dt.tzinfo is None:
                    c_dt = c_dt.replace(tzinfo=timezone.utc)
                return now_dt > (c_dt + timedelta(days=float(ttl_days)))
            except ValueError:
                pass
        return False

    def list_active(
        self,
        category_id: str,
        region_code: str,
        *,
        language_code: str | None = None,
        now_iso: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        check_now = now_iso or utc_now_iso()
        sql = "SELECT * FROM inspiration_signals WHERE category_id = ? AND region_code = ?"
        params: list[Any] = [category_id, region_code.upper()]
        if language_code:
            sql += " AND language_code = ?"
            params.append(language_code.upper())
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        with self._db.read_conn() as conn:
            rows = [dict(r) for r in conn.execute(sql, params).fetchall()]
        return [r for r in rows if not self._is_row_expired(r, check_now)]

    def list_all(
        self,
        *,
        category_id: str | None = None,
        region_code: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if category_id:
            clauses.append("category_id = ?")
            params.append(category_id)
        if region_code:
            clauses.append("region_code = ?")
            params.append(region_code.upper())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(int(limit))
        with self._db.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM inspiration_signals {where} ORDER BY created_at DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def prune_expired(self, now_iso: str | None = None) -> int:
        check_now = now_iso or utc_now_iso()
        with self._db.read_conn() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM inspiration_signals").fetchall()]
        expired_ids = [str(r["signal_id"]) for r in rows if self._is_row_expired(r, check_now)]
        if not expired_ids:
            return 0
        with self._db.write_tx() as conn:
            conn.executemany(
                "DELETE FROM inspiration_signals WHERE signal_id = ?",
                [(sid,) for sid in expired_ids],
            )
        return len(expired_ids)


class CreativeBatchRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def create(
        self,
        plan: BatchPlan,
        *,
        status: str = "planned",
        gate: Gate0Summary | None = None,
    ) -> None:
        now = utc_now_iso()
        gate_status = gate.status if gate is not None else "pending"
        gate_json = _dumps(gate.model_dump(mode="json")) if gate is not None else "{}"
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO creative_batches (
                    batch_id, run_id, category_id, region_code, language_code,
                    provider_id, set_count, status, gate_status, plan_json, gate_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.batch_id,
                    plan.run_id,
                    plan.category_id,
                    plan.region_code,
                    plan.language_code,
                    plan.provider_id,
                    plan.set_count,
                    status,
                    gate_status,
                    _dumps(plan.model_dump(mode="json")),
                    gate_json,
                    plan.created_at,
                    now,
                ),
            )

    def update_status(self, batch_id: str, *, status: str, gate: Gate0Summary | None = None) -> None:
        now = utc_now_iso()
        with self._db.write_tx() as conn:
            if gate is not None:
                conn.execute(
                    """
                    UPDATE creative_batches
                    SET status = ?, gate_status = ?, gate_json = ?, updated_at = ?
                    WHERE batch_id = ?
                    """,
                    (status, gate.status, _dumps(gate.model_dump(mode="json")), now, batch_id),
                )
            else:
                conn.execute(
                    "UPDATE creative_batches SET status = ?, updated_at = ? WHERE batch_id = ?",
                    (status, now, batch_id),
                )

    def get(self, batch_id: str) -> dict[str, Any] | None:
        with self._db.read_conn() as conn:
            row = conn.execute("SELECT * FROM creative_batches WHERE batch_id = ?", (batch_id,)).fetchone()
            return dict(row) if row is not None else None


class CreativeIntentRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def save(self, intent: CreativeIntent) -> CreativeIntent:
        hashed = intent if intent.fingerprint else intent.with_fingerprint()
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT INTO creative_intents (
                    intent_id, batch_id, set_index, category_id, region_code, language_code,
                    style_id, pillar_id, scene_hash, fingerprint, intent_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    hashed.intent_id,
                    hashed.batch_id,
                    hashed.set_index,
                    hashed.category_id,
                    hashed.region_code,
                    hashed.language_code,
                    hashed.style_id,
                    hashed.pillar_trace.pillar_id,
                    hashed.diversity_signature.scene_hash,
                    hashed.fingerprint,
                    _dumps(hashed.model_dump(mode="json")),
                    hashed.created_at,
                ),
            )
        return hashed

    def get(self, intent_id: str) -> CreativeIntent | None:
        with self._db.read_conn() as conn:
            row = conn.execute(
                "SELECT intent_json FROM creative_intents WHERE intent_id = ?",
                (intent_id,),
            ).fetchone()
        if row is None:
            return None
        return CreativeIntent.model_validate_json(row["intent_json"])

    def list_by_batch(self, batch_id: str) -> list[CreativeIntent]:
        with self._db.read_conn() as conn:
            rows = conn.execute(
                "SELECT intent_json FROM creative_intents WHERE batch_id = ? ORDER BY set_index ASC",
                (batch_id,),
            ).fetchall()
        return [CreativeIntent.model_validate_json(r["intent_json"]) for r in rows]

    def recent_for_cooldown(
        self,
        category_id: str,
        language_code: str,
        *,
        recent_batches: int = 3,
        exclude_batch_id: str | None = None,
    ) -> list[CreativeIntent]:
        """冷却账本查询：返回指定 ``(category_id, language_code)`` 最近 N 个批次的不可变意图。"""
        if recent_batches <= 0:
            return []
        with self._db.read_conn() as conn:
            if exclude_batch_id:
                batch_rows = conn.execute(
                    """
                    SELECT DISTINCT batch_id, MAX(created_at) AS latest_at
                    FROM creative_intents
                    WHERE category_id = ? AND language_code = ? AND batch_id != ?
                    GROUP BY batch_id
                    ORDER BY latest_at DESC
                    LIMIT ?
                    """,
                    (category_id, language_code, exclude_batch_id, recent_batches),
                ).fetchall()
            else:
                batch_rows = conn.execute(
                    """
                    SELECT DISTINCT batch_id, MAX(created_at) AS latest_at
                    FROM creative_intents
                    WHERE category_id = ? AND language_code = ?
                    GROUP BY batch_id
                    ORDER BY latest_at DESC
                    LIMIT ?
                    """,
                    (category_id, language_code, recent_batches),
                ).fetchall()
            batch_ids = [r["batch_id"] for r in batch_rows]
            if not batch_ids:
                return []
            placeholders = ",".join("?" for _ in batch_ids)
            rows = conn.execute(
                f"""
                SELECT intent_json
                FROM creative_intents
                WHERE category_id = ? AND language_code = ? AND batch_id IN ({placeholders})
                ORDER BY created_at DESC, set_index ASC
                """,
                (category_id, language_code, *batch_ids),
            ).fetchall()
        return [CreativeIntent.model_validate_json(r["intent_json"]) for r in rows]


class DispatchLedgerRepo:
    """外发调用防重放账本（``UNIQUE(run_id, intent_id, spec_key)``）。"""

    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def reserve(
        self,
        *,
        run_id: str,
        intent_id: str,
        spec_key: str,
        provider_id: str,
        request_fingerprint: str = "",
    ) -> int:
        """原子占位；同一 ``(run_id, intent_id, spec_key)`` 重复占位时立即阻断。"""
        now = utc_now_iso()
        try:
            with self._db.write_tx() as conn:
                cur = conn.execute(
                    """
                    INSERT INTO dispatch_ledger (
                        run_id, intent_id, spec_key, provider_id,
                        request_fingerprint, status, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?)
                    """,
                    (run_id, intent_id, spec_key, provider_id, request_fingerprint, now, now),
                )
                return int(cur.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            raise ValidationBlockedError(
                f"DispatchLedger 防重放拦截：({run_id}, {intent_id}, {spec_key}) 已存在外发记录",
                details={"run_id": run_id, "intent_id": intent_id, "spec_key": spec_key, "err": str(exc)},
            ) from None

    def mark_submitted(self, ledger_id: int, *, remote_request_id: str = "") -> None:
        self._update_status(ledger_id, status="submitted", remote_request_id=remote_request_id)

    def mark_succeeded(
        self, ledger_id: int, *, remote_request_id: str = "", http_status: int | None = 200
    ) -> None:
        self._update_status(
            ledger_id, status="succeeded", remote_request_id=remote_request_id, http_status=http_status
        )

    def mark_failed(
        self, ledger_id: int, *, error_message: str, http_status: int | None = None
    ) -> None:
        self._update_status(
            ledger_id, status="failed", error_message=error_message, http_status=http_status
        )

    def mark_uncertain(self, ledger_id: int, *, error_message: str) -> None:
        self._update_status(ledger_id, status="uncertain", error_message=error_message)

    def _update_status(
        self,
        ledger_id: int,
        *,
        status: str,
        remote_request_id: str | None = None,
        http_status: int | None = None,
        error_message: str | None = None,
    ) -> None:
        now = utc_now_iso()
        with self._db.write_tx() as conn:
            conn.execute(
                """
                UPDATE dispatch_ledger
                SET status = ?,
                    remote_request_id = COALESCE(?, remote_request_id),
                    http_status = COALESCE(?, http_status),
                    error_message = COALESCE(?, error_message),
                    updated_at = ?
                WHERE ledger_id = ?
                """,
                (status, remote_request_id, http_status, error_message, now, ledger_id),
            )

    def get_entry(self, run_id: str, intent_id: str, spec_key: str) -> dict[str, Any] | None:
        with self._db.read_conn() as conn:
            row = conn.execute(
                """
                SELECT * FROM dispatch_ledger
                WHERE run_id = ? AND intent_id = ? AND spec_key = ?
                """,
                (run_id, intent_id, spec_key),
            ).fetchone()
            return dict(row) if row is not None else None

    def count_for_intent(self, run_id: str, intent_id: str) -> int:
        with self._db.read_conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM dispatch_ledger WHERE run_id = ? AND intent_id = ?",
                (run_id, intent_id),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def list_for_run(self, run_id: str) -> list[dict[str, Any]]:
        with self._db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM dispatch_ledger WHERE run_id = ? ORDER BY ledger_id ASC",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]


class DeliveryAssetRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def save(self, asset: FinalizedAsset) -> None:
        with self._db.write_tx() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO delivery_assets (
                    asset_id, intent_id, batch_id, spec_key, provider_id,
                    file_path, width, height, file_size_bytes, sha256,
                    observations_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    asset.asset_id,
                    asset.intent_id,
                    asset.batch_id,
                    asset.spec_key,
                    asset.provider_id,
                    asset.file_path,
                    asset.width,
                    asset.height,
                    asset.file_size_bytes,
                    asset.sha256,
                    _dumps([obs.model_dump(mode="json") for obs in asset.observations]),
                    asset.created_at,
                ),
            )

    def list_by_batch(self, batch_id: str) -> list[FinalizedAsset]:
        with self._db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM delivery_assets WHERE batch_id = ? ORDER BY created_at ASC",
                (batch_id,),
            ).fetchall()
        results: list[FinalizedAsset] = []
        for row in rows:
            obs_raw = json.loads(row["observations_json"])
            observations = tuple(PixelObservation.model_validate(item) for item in obs_raw)
            results.append(
                FinalizedAsset(
                    asset_id=row["asset_id"],
                    intent_id=row["intent_id"],
                    batch_id=row["batch_id"],
                    spec_key=row["spec_key"],
                    provider_id=row["provider_id"],
                    file_path=row["file_path"],
                    width=row["width"],
                    height=row["height"],
                    file_size_bytes=row["file_size_bytes"],
                    sha256=row["sha256"],
                    observations=observations,
                    created_at=row["created_at"],
                )
            )
        return results


class AuditLogRepo:
    def __init__(self, db: DatabaseManager) -> None:
        self._db = db

    def write(
        self,
        *,
        event_type: str,
        batch_id: str | None = None,
        intent_id: str | None = None,
        actor: str = "system",
        severity: str = "info",
        payload: dict[str, Any] | None = None,
    ) -> int:
        now = utc_now_iso()
        redacted = _redact_payload(payload or {})
        with self._db.write_tx() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (
                    batch_id, intent_id, actor, event_type, severity, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (batch_id, intent_id, actor, event_type, severity, _dumps(redacted), now),
            )
            return int(cur.lastrowid or 0)

    def list_by_batch(self, batch_id: str) -> list[dict[str, Any]]:
        with self._db.read_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM audit_logs WHERE batch_id = ? ORDER BY log_id ASC",
                (batch_id,),
            ).fetchall()
        return [dict(r) for r in rows]
