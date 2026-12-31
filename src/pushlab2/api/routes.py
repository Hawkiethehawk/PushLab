"""PushLab v2 FastAPI REST/SSE 路由定义（Layer 6）。

严格对齐 WebUI 契约与安全边界：
- 零栈追踪或密钥泄露；
- 所有媒体与参考截图回放均强制 ``Path.resolve().is_relative_to(...)`` 路径穿越守卫。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from pushlab2.api.sse import SseEventBroker
from pushlab2.pipeline.orchestrator import PipelineOrchestrator

router = APIRouter(prefix="/api")


class SnapshotFreezeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    pool_id: str = Field(min_length=1)
    category_id: str | None = None
    app_ids: list[str] = Field(default_factory=list)
    region_code: str = "US"
    language_code: str = "EN"
    validate_files_exist: bool = False


class BatchPlanRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category_id: str = Field(min_length=1)
    language_code: str = "EN"
    region_code: str | None = None
    set_count: int = Field(default=12, ge=1, le=20)
    live_ratio: float = Field(default=0.65, ge=0.0, le=1.0)
    provider_id: str = "seedream55"
    snapshot_id: str | None = None
    pool_id: str | None = None
    batch_id: str | None = None
    manual_prompt_review: bool = False
    use_llm_director: bool = True
    auto_refresh_signals: bool = True
    execution_mode: str = "full"


class BatchGenerateRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider_id: str | None = None
    confirm_gate0: bool = False
    overlay_cta: bool = False
    manual_prompt_review: bool = False
    max_workers: int = Field(default=3, ge=1, le=8)
    execution_mode: str = "full"
    auto_export: bool = True


class BatchExpandRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    selected_intent_ids: list[str] | None = None
    provider_id: str | None = None
    confirm_gate0: bool = False
    overlay_cta: bool = False
    max_workers: int = Field(default=3, ge=1, le=8)
    auto_export: bool = True


class SignalsRefreshRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category_id: str = Field(min_length=1)
    language_code: str = "EN"
    region_code: str | None = None
    snapshot_id: str | None = None
    allow_network: bool = True
    force_refresh: bool = False


class SignalsIngestRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category_id: str = Field(min_length=1)
    language_code: str = "EN"
    region_code: str | None = None
    snapshot_id: str = "external_daily"
    records: list[dict[str, Any]] = Field(default_factory=list)


class BatchExportRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    overlay_cta: bool = False
    provider_id: str | None = None
    folder_name: str | None = None
    embed_preview_images: bool = False


class ProviderProbeRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    sizes: list[str] | None = None
    live_dimensions: bool = False


def _get_orchestrator(request: Request) -> PipelineOrchestrator:
    return request.app.state.orchestrator


def _get_broker(request: Request) -> SseEventBroker:
    return request.app.state.sse_broker


def _guard_safe_file(raw_target: str, allowed_roots: Sequence[Path]) -> Path:
    """严格校验文件路径位于允许根目录之内，杜绝路径穿越与空字节注入。"""
    if not raw_target or "\x00" in raw_target:
        raise HTTPException(status_code=400, detail="非法文件路径参数")

    raw_path = Path(raw_target)
    if ".." in raw_path.parts:
        raise HTTPException(status_code=400, detail="禁止路径穿越访问")

    resolved_roots = [r.resolve() for r in allowed_roots if r is not None]
    candidates: list[Path] = []
    if raw_path.is_absolute():
        candidates.append(raw_path.resolve())
    else:
        for root in resolved_roots:
            candidates.append((root / raw_path).resolve())

    for cand in candidates:
        for root in resolved_roots:
            try:
                if cand.is_relative_to(root) and cand.exists() and cand.is_file():
                    return cand
            except ValueError:
                continue

    # 若绝对路径不在允许目录内，直接返回 400（越界拦截）；否则 404
    if raw_path.is_absolute():
        resolved_abs = raw_path.resolve()
        if not any(resolved_abs.is_relative_to(root) for root in resolved_roots):
            raise HTTPException(status_code=400, detail="禁止访问允许目录之外的文件")
    raise HTTPException(status_code=404, detail="目标媒体文件不存在")


@router.get("/health")
def api_health(request: Request) -> dict[str, Any]:
    return _get_orchestrator(request).health()


@router.get("/categories")
def api_categories(
    request: Request,
    reload: bool = Query(default=False),
    monetization_mode: str | None = Query(default=None),
) -> dict[str, Any]:
    return _get_orchestrator(request).list_categories(
        reload=reload,
        monetization_mode=monetization_mode,
    )


@router.get("/pools")
def api_pools(
    request: Request,
    category_id: str | None = Query(default=None),
) -> dict[str, Any]:
    return _get_orchestrator(request).list_pools(category_id=category_id)


@router.post("/pools/snapshot")
def api_freeze_snapshot(request: Request, body: SnapshotFreezeRequest) -> dict[str, Any]:
    frozen = _get_orchestrator(request).freeze_snapshot(
        pool_id=body.pool_id,
        category_id=body.category_id,
        app_ids=body.app_ids or None,
        region_code=body.region_code,
        language_code=body.language_code,
        validate_files_exist=body.validate_files_exist,
    )
    return {
        "snapshot": frozen.snapshot.model_dump(mode="json"),
        "snapshot_id": frozen.snapshot_id,
        "snapshot_hash": frozen.snapshot_fingerprint,
        "monetization_mode": frozen.monetization_mode,
        "master_reference_paths": list(frozen.master_reference_paths),
        "element_bindings": frozen.element_bindings,
    }


@router.post("/batches/plan")
def api_plan_batch(request: Request, body: BatchPlanRequest) -> dict[str, Any]:
    return _get_orchestrator(request).plan_batch(
        category_id=body.category_id,
        language_code=body.language_code,
        region_code=body.region_code,
        set_count=body.set_count,
        live_ratio=body.live_ratio,
        provider_id=body.provider_id,
        snapshot_id=body.snapshot_id,
        pool_id=body.pool_id,
        batch_id=body.batch_id,
        manual_prompt_review=body.manual_prompt_review,
        use_llm_director=body.use_llm_director,
        auto_refresh_signals=body.auto_refresh_signals,
        execution_mode=body.execution_mode,
    )


@router.get("/batches")
def api_list_batches(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    batches = _get_orchestrator(request).list_batches(limit=limit)
    return {"batches": batches, "count": len(batches)}


@router.get("/batches/{batch_id}")
def api_get_batch(request: Request, batch_id: str) -> dict[str, Any]:
    return _get_orchestrator(request).get_batch_status(batch_id)


@router.get("/providers")
def api_list_providers(
    request: Request,
    live_check: bool = Query(default=True),
) -> dict[str, Any]:
    return _get_orchestrator(request).list_providers(live_check=live_check)


@router.post("/providers/{provider_id}/probe")
def api_probe_provider(
    request: Request,
    provider_id: str,
    body: ProviderProbeRequest | None = None,
) -> dict[str, Any]:
    req = body or ProviderProbeRequest()
    return _get_orchestrator(request).probe_provider(
        provider_id,
        sizes=req.sizes,
        live_dimensions=req.live_dimensions,
    )


@router.post("/batches/{batch_id}/generate")
def api_generate_batch(
    request: Request,
    batch_id: str,
    body: BatchGenerateRequest,
) -> dict[str, Any]:
    return _get_orchestrator(request).generate_batch(
        batch_id,
        provider_id=body.provider_id,
        confirm_gate0=body.confirm_gate0,
        overlay_cta=body.overlay_cta,
        manual_prompt_review=body.manual_prompt_review,
        max_workers=body.max_workers,
        execution_mode=body.execution_mode,
        auto_export=body.auto_export,
    )


@router.post("/batches/{batch_id}/expand")
def api_expand_batch(
    request: Request,
    batch_id: str,
    body: BatchExpandRequest,
) -> dict[str, Any]:
    return _get_orchestrator(request).expand_batch_masters(
        batch_id,
        selected_intent_ids=body.selected_intent_ids,
        provider_id=body.provider_id,
        confirm_gate0=body.confirm_gate0,
        overlay_cta=body.overlay_cta,
        max_workers=body.max_workers,
        auto_export=body.auto_export,
    )


@router.get("/signals")
def api_list_signals(
    request: Request,
    category_id: str | None = Query(default=None),
    region_code: str | None = Query(default=None),
    active_only: bool = Query(default=False),
    limit: int = Query(default=100, ge=1, le=500),
) -> dict[str, Any]:
    return _get_orchestrator(request).list_signals(
        category_id=category_id,
        region_code=region_code,
        active_only=active_only,
        limit=limit,
    )


@router.post("/signals/refresh")
def api_refresh_signals(request: Request, body: SignalsRefreshRequest) -> dict[str, Any]:
    return _get_orchestrator(request).refresh_signals(
        category_id=body.category_id,
        language_code=body.language_code,
        region_code=body.region_code,
        snapshot_id=body.snapshot_id,
        allow_network=body.allow_network,
        force_refresh=body.force_refresh,
    )


@router.post("/signals/ingest")
def api_ingest_signals(request: Request, body: SignalsIngestRequest) -> dict[str, Any]:
    return _get_orchestrator(request).ingest_signals(
        body.records,
        category_id=body.category_id,
        language_code=body.language_code,
        region_code=body.region_code,
        snapshot_id=body.snapshot_id,
    )


@router.post("/batches/{batch_id}/export")
def api_export_batch(
    request: Request,
    batch_id: str,
    body: BatchExportRequest | None = None,
) -> dict[str, Any]:
    req = body or BatchExportRequest()
    return _get_orchestrator(request).export_batch(
        batch_id,
        overlay_cta=req.overlay_cta,
        provider_id=req.provider_id,
        folder_name=req.folder_name,
        embed_preview_images=req.embed_preview_images,
    )


@router.get("/events")
async def api_events(
    request: Request,
    max_events: int | None = Query(default=None, ge=1, le=1000),
) -> StreamingResponse:
    broker = _get_broker(request)
    return StreamingResponse(
        broker.stream(heartbeat_seconds=15.0, max_events=max_events),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/media/{batch_id}")
def api_media_query(
    request: Request,
    batch_id: str,
    path: str = Query(min_length=1),
    mode: str | None = Query(default=None),
) -> FileResponse:
    del mode
    orch = _get_orchestrator(request)
    allowed_roots: list[Path] = [orch.output_root, orch.data_dir]
    export_dir = orch.resolve_batch_export_dir(batch_id)
    if export_dir is not None:
        allowed_roots.insert(0, export_dir)
    target = _guard_safe_file(path, allowed_roots)
    return FileResponse(target)


@router.get("/media/{batch_id}/{filename:path}")
def api_media_file(request: Request, batch_id: str, filename: str) -> FileResponse:
    orch = _get_orchestrator(request)
    allowed_roots: list[Path] = []
    export_dir = orch.resolve_batch_export_dir(batch_id)
    if export_dir is not None:
        allowed_roots.append(export_dir)
    allowed_roots.extend(
        [
            orch.output_root / batch_id,
            orch.batches_data_dir / batch_id,
            orch.output_root,
            orch.data_dir,
        ]
    )
    target = _guard_safe_file(filename, allowed_roots)
    return FileResponse(target)


@router.get("/reference-media")
def api_reference_media_query(
    request: Request,
    path: str = Query(min_length=1),
) -> FileResponse:
    orch = _get_orchestrator(request)
    target = _guard_safe_file(path, [orch.reference_media_root])
    return FileResponse(target)


@router.get("/reference-media/{filename:path}")
def api_reference_media_file(request: Request, filename: str) -> FileResponse:
    orch = _get_orchestrator(request)
    target = _guard_safe_file(filename, [orch.reference_media_root])
    return FileResponse(target)


__all__ = ["router"]
