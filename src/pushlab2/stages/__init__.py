"""PushLab v2 Layer 2：Stage 1–3 品类、参考池、四支柱灵感、多样性规划与文案引擎。

依赖边界：仅允许导入 ``pushlab2.core`` 与 ``pushlab2.storage``，严禁导入 ``providers`` / ``delivery`` / ``pipeline``。
"""

from pushlab2.stages.category import (
    CategoryRegistry,
    detect_dual_world_mode,
    get_category,
    get_monetization_mode,
    is_reward_category,
    list_categories,
    list_scene_candidates,
)
from pushlab2.stages.copy_901_903 import (
    CopyAutoRepair,
    CopyGenerationResult,
    CopyPool,
    CopyPoolLoader,
    generate_set_copy,
)
from pushlab2.stages.diversity_linter import (
    BatchDiversityReport,
    DiversityLintIssue,
    auto_repair_batch_diversity,
    lint_batch_diversity,
)
from pushlab2.stages.diversity_planner import (
    COPY_ANGLES,
    SUBJECT_MODES,
    CooldownLedger,
    DiversityPlan,
    DiversitySlot,
    plan_batch_diversity,
)
from pushlab2.stages.google_play import (
    GooglePlayMetadata,
    ScreenshotFetchResult,
    fetch_google_play_metadata,
    fetch_screenshot_bytes,
    parse_google_play_html,
)
from pushlab2.stages.inspiration import (
    COMPETITOR_DNA_TTL_DAYS,
    DEFAULT_LIVE_RATIO,
    POP_TROPE_TTL_DAYS,
    EvidenceFocus,
    InspirationItem,
    InspirationRun,
    InspirationSignal,
    run_inspiration_engine,
)
from pushlab2.stages.intent_builder import (
    BuiltIntentBatch,
    CreativeIntentEnvelope,
    WallpaperDualWorld,
    build_creative_intents,
)
from pushlab2.stages.reference_pool import (
    MAX_AUXILIARY_APPS,
    REQUIRED_ELEMENTS,
    FrozenReferencePool,
    build_reference_pool_snapshot,
    extract_master_reference_paths,
    verify_snapshot_integrity,
)

__all__ = [
    "COMPETITOR_DNA_TTL_DAYS",
    "COPY_ANGLES",
    "DEFAULT_LIVE_RATIO",
    "MAX_AUXILIARY_APPS",
    "REQUIRED_ELEMENTS",
    "SUBJECT_MODES",
    "POP_TROPE_TTL_DAYS",
    "BatchDiversityReport",
    "BuiltIntentBatch",
    "CategoryRegistry",
    "CooldownLedger",
    "CopyAutoRepair",
    "CopyGenerationResult",
    "CopyPool",
    "CopyPoolLoader",
    "CreativeIntentEnvelope",
    "DiversityLintIssue",
    "DiversityPlan",
    "DiversitySlot",
    "EvidenceFocus",
    "FrozenReferencePool",
    "GooglePlayMetadata",
    "InspirationItem",
    "InspirationRun",
    "InspirationSignal",
    "ScreenshotFetchResult",
    "WallpaperDualWorld",
    "auto_repair_batch_diversity",
    "build_creative_intents",
    "build_reference_pool_snapshot",
    "detect_dual_world_mode",
    "extract_master_reference_paths",
    "fetch_google_play_metadata",
    "fetch_screenshot_bytes",
    "generate_set_copy",
    "get_category",
    "get_monetization_mode",
    "is_reward_category",
    "lint_batch_diversity",
    "list_categories",
    "list_scene_candidates",
    "parse_google_play_html",
    "plan_batch_diversity",
    "run_inspiration_engine",
    "verify_snapshot_integrity",
]
