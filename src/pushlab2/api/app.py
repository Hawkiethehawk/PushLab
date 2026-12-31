"""PushLab v2 FastAPI 应用工厂（Layer 6）。

默认托管于 ``127.0.0.1:8770``：
- ``/`` 返回 ``web_static/index.html``；
- ``/static`` 挂载 ``web_static/``；
- ``/api/*`` 暴露完整 REST/SSE 接口并统一将业务异常映射为无密钥泄露的 JSON 响应。
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from pushlab2.api.routes import router as api_router
from pushlab2.api.sse import SseEventBroker
from pushlab2.core.errors import (
    ConfigError,
    PushLabV2Error,
    UncertainDispatchError,
    ValidationBlockedError,
    WaitingHumanError,
)
from pushlab2.pipeline.orchestrator import PipelineOrchestrator

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8770


def _resolve_version() -> str:
    try:
        return _pkg_version("pushlab2")
    except PackageNotFoundError:
        return "2.0.0a1"


def _resolve_web_static_dir() -> Path:
    return Path(__file__).resolve().parents[1] / "web_static"


def _error_payload(
    *,
    error_code: str,
    exit_code: int,
    message: str,
    details: dict[str, object] | None = None,
) -> dict[str, object]:
    return {
        "ok": False,
        "exit_code": exit_code,
        "error_code": error_code,
        "detail": message,
        "summary": message,
        "errors": [message],
        "data": details or {},
    }


def create_app(
    orchestrator: PipelineOrchestrator | None = None,
    *,
    static_dir: Path | str | None = None,
) -> FastAPI:
    """构建并返回配置完毕的 ``FastAPI`` 实例。"""
    broker = SseEventBroker()
    orch = orchestrator if orchestrator is not None else PipelineOrchestrator(event_callback=broker.publish)
    if orchestrator is not None and orch._event_callback is None:
        orch.set_event_callback(broker.publish)

    app = FastAPI(
        title="PushLab v2",
        version=_resolve_version(),
        description="声明式多品类推送物料五阶段生成管线",
    )
    app.state.orchestrator = orch
    app.state.sse_broker = broker

    @app.exception_handler(WaitingHumanError)
    async def _handle_waiting_human(_req: Request, exc: WaitingHumanError) -> JSONResponse:
        return JSONResponse(
            status_code=409,
            content=_error_payload(
                error_code=exc.error_code,
                exit_code=exc.exit_code,
                message=exc.message,
                details=exc.details,
            ),
        )

    @app.exception_handler(ValidationBlockedError)
    async def _handle_validation_blocked(_req: Request, exc: ValidationBlockedError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_payload(
                error_code=exc.error_code,
                exit_code=exc.exit_code,
                message=exc.message,
                details=exc.details,
            ),
        )

    @app.exception_handler(ConfigError)
    async def _handle_config_error(_req: Request, exc: ConfigError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=_error_payload(
                error_code=exc.error_code,
                exit_code=exc.exit_code,
                message=exc.message,
                details=exc.details,
            ),
        )

    @app.exception_handler(UncertainDispatchError)
    async def _handle_uncertain(_req: Request, exc: UncertainDispatchError) -> JSONResponse:
        return JSONResponse(
            status_code=502,
            content=_error_payload(
                error_code=exc.error_code,
                exit_code=exc.exit_code,
                message=exc.message,
                details=exc.details,
            ),
        )

    @app.exception_handler(PushLabV2Error)
    async def _handle_pushlab_error(_req: Request, exc: PushLabV2Error) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=_error_payload(
                error_code=exc.error_code,
                exit_code=exc.exit_code,
                message=exc.message,
                details=exc.details,
            ),
        )

    @app.exception_handler(FileNotFoundError)
    async def _handle_not_found(_req: Request, exc: FileNotFoundError) -> JSONResponse:
        return JSONResponse(
            status_code=404,
            content=_error_payload(
                error_code="not_found",
                exit_code=20,
                message=str(exc) or "目标资源不存在",
            ),
        )

    @app.exception_handler(ValueError)
    async def _handle_value_error(_req: Request, exc: ValueError) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content=_error_payload(
                error_code="bad_request",
                exit_code=20,
                message=str(exc) or "请求参数无效",
            ),
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(_req: Request, exc: Exception) -> JSONResponse:
        return JSONResponse(
            status_code=500,
            content=_error_payload(
                error_code="internal_error",
                exit_code=1,
                message=f"服务内部错误 ({type(exc).__name__})",
            ),
        )

    app.include_router(api_router)

    web_dir = Path(static_dir).resolve() if static_dir else _resolve_web_static_dir()
    if web_dir.exists() and web_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    @app.get("/", include_in_schema=False)
    def serve_index() -> FileResponse:
        index_file = web_dir / "index.html"
        if not index_file.exists():
            raise FileNotFoundError("未找到 WebUI index.html")
        return FileResponse(index_file, media_type="text/html; charset=utf-8")

    return app


__all__ = ["DEFAULT_HOST", "DEFAULT_PORT", "create_app"]
