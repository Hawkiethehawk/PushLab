"""PushLab v2 确定性 ``argparse`` CLI（Layer 7）。

支持退出码：
- ``0``：成功
- ``10``：等待人工确认（Gate 0 / ``manual_prompt_review``）
- ``20``：校验或配置阻断（``ValidationBlockedError`` / ``ConfigError``）
- ``30``：外发状态不确定（``UncertainDispatchError``，严禁自动重放）
- ``1``：未预期系统错误
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from pathlib import Path
import sys
from typing import Any

from pushlab2.api.app import DEFAULT_HOST, DEFAULT_PORT, create_app
from pushlab2.core.contracts import CliResult
from pushlab2.core.errors import (
    EXIT_OK,
    EXIT_SYSTEM_ERROR,
    EXIT_VALIDATION_BLOCKED,
    PushLabV2Error,
)
from pushlab2.pipeline.orchestrator import PipelineOrchestrator
from pushlab2.stages.inspiration import run_inspiration_engine
from pushlab2.storage.migrate_legacy import migrate_legacy


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="以确定性 CliResult JSON 格式输出",
    )


def _add_project_root_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project-root",
        default=None,
        help="可选 PushLab v2 项目根目录（默认自动探测）",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pushlab2",
        description="PushLab v2: 声明式多品类推送物料五阶段生成管线 CLI",
    )
    _add_json_flag(parser)
    _add_project_root_flag(parser)
    sub = parser.add_subparsers(dest="command", required=True)

    # health
    p_health = sub.add_parser("health", help="检查服务配置、迁移计数与可用供应商")
    _add_json_flag(p_health)
    _add_project_root_flag(p_health)

    # migrate-legacy
    p_mig = sub.add_parser("migrate-legacy", help="只读迁移旧版 PushLab 配置与参考池")
    p_mig.add_argument("--source-root", default="", help="旧版只读源目录（必填）")
    p_mig.add_argument("--target-root", default=".", help="目标目录")
    p_mig.add_argument("--no-copy-media", action="store_true", default=False, help="跳过参考图拷贝")
    p_mig.add_argument("--no-secrets", action="store_true", default=False, help="跳过凭据迁移")
    _add_json_flag(p_mig)

    # categories
    p_cats = sub.add_parser("categories", help="列出全部声明式品类配置")
    p_cats.add_argument("--reload", action="store_true", default=False, help="强制热重载 YAML")
    p_cats.add_argument("--monetization-mode", choices=("regular", "reward"), default=None)
    _add_json_flag(p_cats)
    _add_project_root_flag(p_cats)

    # pools
    p_pools = sub.add_parser("pools", help="列出参考池及其应用和缓存截图")
    p_pools.add_argument("--category-id", default=None)
    _add_json_flag(p_pools)
    _add_project_root_flag(p_pools)

    # inspire
    p_insp = sub.add_parser("inspire", help="运行 Stage 3A 四支柱灵感发现")
    p_insp.add_argument("--category-id", required=True)
    p_insp.add_argument("--language", default="EN")
    p_insp.add_argument("--region", default=None)
    p_insp.add_argument("--set-count", type=int, default=12)
    p_insp.add_argument("--live-ratio", type=float, default=0.65)
    p_insp.add_argument("--snapshot-id", default=None)
    p_insp.add_argument("--pool-id", default=None)
    _add_json_flag(p_insp)
    _add_project_root_flag(p_insp)

    # plan
    p_plan = sub.add_parser("plan", help="规划 Stage 3 不可变 CreativeIntent 批次与 Gate 0 摘要")
    p_plan.add_argument("--category-id", required=True)
    p_plan.add_argument("--language", default="EN")
    p_plan.add_argument("--region", default=None)
    p_plan.add_argument("--set-count", type=int, default=12)
    p_plan.add_argument("--live-ratio", type=float, default=0.65)
    p_plan.add_argument("--provider", default="seedream55")
    p_plan.add_argument("--snapshot-id", default=None)
    p_plan.add_argument("--pool-id", default=None)
    p_plan.add_argument("--batch-id", default=None)
    p_plan.add_argument("--manual-prompt-review", action="store_true", default=False)
    p_plan.add_argument("--no-llm-director", action="store_true", default=False)
    p_plan.add_argument("--no-refresh-signals", action="store_true", default=False)
    p_plan.add_argument("--execution-mode", choices=("full", "master_first"), default="full")
    _add_json_flag(p_plan)
    _add_project_root_flag(p_plan)

    # generate
    p_gen = sub.add_parser("generate", help="执行 Stage 4–5 生图派发与交付（须通过 Gate 0）")
    p_gen.add_argument("--batch-id", required=True)
    p_gen.add_argument("--provider", default=None)
    p_gen.add_argument("--confirm-gate0", action="store_true", default=False)
    p_gen.add_argument("--overlay-cta", action="store_true", default=False)
    p_gen.add_argument("--manual-prompt-review", action="store_true", default=False)
    p_gen.add_argument("--max-workers", type=int, default=3)
    p_gen.add_argument("--execution-mode", choices=("full", "master_first"), default="full")
    p_gen.add_argument("--no-auto-export", action="store_true", default=False)
    _add_json_flag(p_gen)
    _add_project_root_flag(p_gen)

    # expand (master_first -> 展开衍生 3 尺寸)
    p_exp_m = sub.add_parser("expand", help="将 master_first 筛选后的母图展开生成衍生 3 尺寸")
    p_exp_m.add_argument("--batch-id", required=True)
    p_exp_m.add_argument("--intent-ids", default=None, help="逗号分隔的 intent_id 列表")
    p_exp_m.add_argument("--provider", default=None)
    p_exp_m.add_argument("--confirm-gate0", action="store_true", default=False)
    p_exp_m.add_argument("--overlay-cta", action="store_true", default=False)
    p_exp_m.add_argument("--max-workers", type=int, default=3)
    p_exp_m.add_argument("--no-auto-export", action="store_true", default=False)
    _add_json_flag(p_exp_m)
    _add_project_root_flag(p_exp_m)

    # signals (多源灵感管理)
    p_sig = sub.add_parser("signals", help="管理多源灵感信号（list / refresh / ingest）")
    p_sig.add_argument("action", choices=("list", "refresh", "ingest"))
    p_sig.add_argument("--category-id", default=None)
    p_sig.add_argument("--language", default="EN")
    p_sig.add_argument("--region", default=None)
    p_sig.add_argument("--snapshot-id", default=None)
    p_sig.add_argument("--active-only", action="store_true", default=False)
    p_sig.add_argument("--force-refresh", action="store_true", default=False)
    p_sig.add_argument("--no-network", action="store_true", default=False)
    p_sig.add_argument("--from-file", default=None, help="ingest 时读取的 JSON 文件路径")
    _add_json_flag(p_sig)
    _add_project_root_flag(p_sig)

    # providers
    p_provs = sub.add_parser("providers", help="列出供应商插件能力与健康状态")
    p_provs.add_argument("--no-live-check", action="store_true", default=False)
    _add_json_flag(p_provs)
    _add_project_root_flag(p_provs)

    # probe-provider
    p_probe = sub.add_parser("probe-provider", help="探测指定供应商插件凭据与可选尺寸支持")
    p_probe.add_argument("--provider", required=True)
    p_probe.add_argument("--live-dimensions", action="store_true", default=False)
    p_probe.add_argument("--sizes", default=None, help="逗号分隔尺寸列表，如 2910x480,1940x1250")
    _add_json_flag(p_probe)
    _add_project_root_flag(p_probe)

    # export
    p_exp = sub.add_parser("export", help="导出批次 Stage 5 本地交付包")
    p_exp.add_argument("--batch-id", required=True)
    p_exp.add_argument("--overlay-cta", action="store_true", default=False)
    p_exp.add_argument("--provider", default=None)
    p_exp.add_argument("--folder-name", default=None)
    _add_json_flag(p_exp)
    _add_project_root_flag(p_exp)

    # serve
    p_serve = sub.add_parser("serve", help="启动 FastAPI + WebUI 本地工作台")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    _add_json_flag(p_serve)
    _add_project_root_flag(p_serve)

    return parser


def _emit_result(result: CliResult, *, as_json: bool) -> int:
    if as_json:
        print(result.model_dump_json(indent=2))
    else:
        status = "OK" if result.ok else f"ERR({result.exit_code})"
        print(f"[{status}] {result.command}: {result.summary}")
        if result.errors:
            for err in result.errors:
                print(f"  - {err}", file=sys.stderr)
    return result.exit_code


def _build_orchestrator(args: argparse.Namespace) -> PipelineOrchestrator:
    root = getattr(args, "project_root", None)
    return PipelineOrchestrator(project_root=Path(root) if root else None)


def _dispatch(args: argparse.Namespace, *, orchestrator: PipelineOrchestrator | None = None) -> CliResult:
    cmd = str(args.command)
    if cmd == "migrate-legacy":
        if not str(args.source_root or "").strip():
            return CliResult(
                ok=False,
                exit_code=EXIT_VALIDATION_BLOCKED,
                command=cmd,
                summary="migrate-legacy 需要显式传入 --source-root",
                errors=["缺少必填参数 --source-root"],
            )
        data = migrate_legacy(
            source_root=args.source_root,
            target_root=args.target_root,
            copy_media=not args.no_copy_media,
            migrate_secrets=not args.no_secrets,
        )
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary="旧版只读迁移完成",
            data=data,
        )

    if cmd == "serve":
        import uvicorn

        orch = orchestrator if orchestrator is not None else _build_orchestrator(args)
        app = create_app(orch)
        uvicorn.run(app, host=args.host, port=args.port, log_level="info")
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"服务已停止 ({args.host}:{args.port})",
            data={"host": args.host, "port": args.port},
        )

    orch = orchestrator if orchestrator is not None else _build_orchestrator(args)

    if cmd == "health":
        data = orch.health()
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=(
                f"PushLab v2 {data['version']} 就绪 "
                f"({data['category_count']} 品类 / {data['pool_count']} 参考池 / {len(data['enabled_providers'])} 引擎)"
            ),
            data=data,
        )

    if cmd == "categories":
        data = orch.list_categories(reload=args.reload, monetization_mode=args.monetization_mode)
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"已加载 {data['count']} 个品类配置",
            data=data,
        )

    if cmd == "pools":
        data = orch.list_pools(category_id=args.category_id)
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"查询到 {data['count']} 个参考池",
            data=data,
        )

    if cmd == "inspire":
        category = orch.config_loader.get_category(args.category_id)
        region = orch._resolve_region(args.language, args.region)
        snapshot = orch._resolve_or_freeze_snapshot(
            category_id=category.category_id,
            language_code=region.language_code,
            region_code=region.region_code,
            snapshot_id=args.snapshot_id,
            pool_id=args.pool_id,
        )
        run = run_inspiration_engine(
            category,
            region,
            snapshot,
            set_count=args.set_count,
            live_ratio=args.live_ratio,
        )
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"已生成 {len(run.items)} 条灵感切片 ({run.inspiration_run_id})",
            data=run.model_dump(mode="json"),
        )

    if cmd == "plan":
        data = orch.plan_batch(
            category_id=args.category_id,
            language_code=args.language,
            region_code=args.region,
            set_count=args.set_count,
            live_ratio=args.live_ratio,
            provider_id=args.provider,
            snapshot_id=args.snapshot_id,
            pool_id=args.pool_id,
            batch_id=args.batch_id,
            manual_prompt_review=args.manual_prompt_review,
            use_llm_director=not args.no_llm_director,
            auto_refresh_signals=not args.no_refresh_signals,
            execution_mode=args.execution_mode,
        )
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=(
                f"批次 {data['batch_id']} 规划完成 "
                f"({data['set_count']} 套, 自动修复 {len(data['auto_repairs'])} 条)"
            ),
            data=data,
        )

    if cmd == "generate":
        data = orch.generate_batch(
            args.batch_id,
            provider_id=args.provider,
            confirm_gate0=args.confirm_gate0,
            overlay_cta=args.overlay_cta,
            manual_prompt_review=args.manual_prompt_review,
            max_workers=args.max_workers,
            execution_mode=args.execution_mode,
            auto_export=not args.no_auto_export,
        )
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"批次 {args.batch_id} 生成完成 ({data['set_count']} 套, mode={data.get('execution_mode', 'full')})",
            data=data,
        )

    if cmd == "expand":
        ids = [s.strip() for s in args.intent_ids.split(",") if s.strip()] if args.intent_ids else None
        data = orch.expand_batch_masters(
            args.batch_id,
            selected_intent_ids=ids,
            provider_id=args.provider,
            confirm_gate0=args.confirm_gate0,
            overlay_cta=args.overlay_cta,
            max_workers=args.max_workers,
            auto_export=not args.no_auto_export,
        )
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"批次 {args.batch_id} 母图展开完成 ({data['expanded_count']} 套)",
            data=data,
        )

    if cmd == "signals":
        import json as _json
        if args.action == "list":
            data = orch.list_signals(
                category_id=args.category_id,
                region_code=args.region,
                active_only=args.active_only,
            )
            return CliResult(ok=True, exit_code=EXIT_OK, command=cmd, summary=f"共 {data['count']} 条灵感信号", data=data)
        if args.action == "refresh":
            if not args.category_id:
                raise ValueError("signals refresh 需要 --category-id")
            data = orch.refresh_signals(
                category_id=args.category_id,
                language_code=args.language,
                region_code=args.region,
                snapshot_id=args.snapshot_id,
                allow_network=not args.no_network,
                force_refresh=args.force_refresh,
            )
            return CliResult(
                ok=True,
                exit_code=EXIT_OK,
                command=cmd,
                summary=f"已刷新 {data['refreshed_count']} 条信号 (sources={data['sources_used']})",
                data=data,
            )
        if args.action == "ingest":
            if not args.category_id or not args.from_file:
                raise ValueError("signals ingest 需要 --category-id 与 --from-file")
            raw_records = _json.loads(Path(args.from_file).read_text(encoding="utf-8"))
            records = raw_records if isinstance(raw_records, list) else raw_records.get("records", [])
            data = orch.ingest_signals(
                records,
                category_id=args.category_id,
                language_code=args.language,
                region_code=args.region,
                snapshot_id=args.snapshot_id or "external_daily",
            )
            return CliResult(
                ok=True,
                exit_code=EXIT_OK,
                command=cmd,
                summary=f"已入库 {data['ingested_count']} 条外部多源灵感信号",
                data=data,
            )

    if cmd == "providers":
        data = orch.list_providers(live_check=not args.no_live_check)
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"共 {data['count']} 个已配置供应商插件",
            data=data,
        )

    if cmd == "probe-provider":
        sizes = [s.strip() for s in args.sizes.split(",") if s.strip()] if args.sizes else None
        data = orch.probe_provider(
            args.provider,
            sizes=sizes,
            live_dimensions=args.live_dimensions,
        )
        return CliResult(
            ok=bool(data.get("healthy", False) or data.get("configured", False)),
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"引擎 {args.provider} 探活状态: {data.get('status', 'unknown')}",
            data=data,
        )

    if cmd == "export":
        data = orch.export_batch(
            args.batch_id,
            overlay_cta=args.overlay_cta,
            provider_id=args.provider,
            folder_name=args.folder_name,
        )
        return CliResult(
            ok=True,
            exit_code=EXIT_OK,
            command=cmd,
            summary=f"批次 {args.batch_id} 已导出至 {data['export_dir']}",
            data=data,
        )

    return CliResult(
        ok=False,
        exit_code=EXIT_VALIDATION_BLOCKED,
        command=cmd,
        summary=f"未知子命令: {cmd}",
        errors=(f"未知子命令: {cmd}",),
    )


def main(
    argv: Sequence[str] | None = None,
    *,
    orchestrator: PipelineOrchestrator | None = None,
) -> int:
    parser = build_parser()
    # 兼容 `pushlab2 --json health` 与 `pushlab2 health --json`
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    as_json_hint = "--json" in raw_argv
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else EXIT_VALIDATION_BLOCKED
        if code == 0:
            return EXIT_OK
        if as_json_hint:
            res = CliResult(
                ok=False,
                exit_code=EXIT_VALIDATION_BLOCKED,
                command="parse",
                summary="CLI 参数解析失败",
                errors=("参数格式错误，请使用 --help 查看用法",),
            )
            print(res.model_dump_json(indent=2))
        return EXIT_VALIDATION_BLOCKED

    as_json = bool(getattr(args, "json", False) or as_json_hint)
    cmd = str(getattr(args, "command", "unknown"))
    try:
        result = _dispatch(args, orchestrator=orchestrator)
        return _emit_result(result, as_json=as_json)
    except PushLabV2Error as exc:
        res = CliResult(
            ok=False,
            exit_code=exc.exit_code,
            command=cmd,
            summary=exc.message,
            data={"error_code": exc.error_code, **exc.details},
            errors=(exc.message,),
        )
        return _emit_result(res, as_json=as_json)
    except FileNotFoundError as exc:
        res = CliResult(
            ok=False,
            exit_code=EXIT_VALIDATION_BLOCKED,
            command=cmd,
            summary=str(exc) or "目标资源不存在",
            errors=(str(exc) or "目标资源不存在",),
        )
        return _emit_result(res, as_json=as_json)
    except Exception as exc:
        res = CliResult(
            ok=False,
            exit_code=EXIT_SYSTEM_ERROR,
            command=cmd,
            summary=f"未预期错误: {type(exc).__name__}",
            errors=(f"执行失败 ({type(exc).__name__})",),
        )
        return _emit_result(res, as_json=as_json)


if __name__ == "__main__":
    raise SystemExit(main())
