"""Stage 1：声明式品类动态发现、变现模式隔离与热重载工具（Layer 2）。

零硬编码品类名称列表；全部品类元数据通过 ``ConfigLoader`` 从 ``config/categories/*.yaml`` 读取。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pushlab2.core.config_loader import ConfigLoader
from pushlab2.core.contracts import CategorySpec
from pushlab2.core.errors import ValidationBlockedError

MonetizationMode = Literal["regular", "reward"]

# 通用家庭级中性场景补充模板（当品类配置少于 8 条细分角度时用于凑齐 8–12 个不重复场景，不含具体品类硬编码）
_FAMILY_NEUTRAL_SCENES: dict[str, tuple[dict[str, str], ...]] = {
    "utility": (
        {"scene_id": "clean_desk_morning", "label": "bright morning desk with minimal device focus"},
        {"scene_id": "studio_softbox_grid", "label": "clean studio tabletop with organized light accents"},
        {"scene_id": "commute_sunlit_window", "label": "calm sunlit transit window with tidy foreground"},
        {"scene_id": "lounge_minimal_shelf", "label": "airy modern lounge corner with soft neutral backdrop"},
        {"scene_id": "workspace_night_lamp", "label": "cozy evening desk lit by warm diffused lamp"},
        {"scene_id": "skyline_glass_frame", "label": "high-rise window light with uncluttered pastel sky"},
        {"scene_id": "ceramic_tray_overhead", "label": "overhead matte tray framing neat everyday tools"},
        {"scene_id": "linen_mat_daylight", "label": "soft linen surface washed in crisp natural daylight"},
        {"scene_id": "arched_alcove_pastel", "label": "soft pastel architectural alcove with clean shadow play"},
        {"scene_id": "terrazzo_edge_closeup", "label": "minimal terrazzo counter with vivid focal separation"},
    ),
    "content": (
        {"scene_id": "ambient_living_corner", "label": "muted modern living corner framing glowing focal frame"},
        {"scene_id": "evening_lounge_glow", "label": "softly dimmed lounge backdrop with crisp focal luminance"},
        {"scene_id": "minimal_gallery_plinth", "label": "quiet gallery surface with clean directional spotlight"},
        {"scene_id": "window_sheer_daylight", "label": "translucent curtain daylight softening calm backdrop tones"},
        {"scene_id": "slate_table_contrast", "label": "matte slate surface giving high foreground contrast"},
        {"scene_id": "reading_nook_dusk", "label": "calm dusk reading corner with muted ambient shadows"},
        {"scene_id": "studio_gradient_sweep", "label": "smooth studio backdrop sweep with balanced depth falloff"},
        {"scene_id": "frosted_glass_layer", "label": "soft frosted glass depth pane behind bright main visual"},
        {"scene_id": "nordic_wood_calm", "label": "pale oak tabletop with restrained airy atmosphere"},
        {"scene_id": "midnight_desk_halo", "label": "quiet low-light desk highlighting luminous central display"},
    ),
    "lifestyle": (
        {"scene_id": "sunlit_cafe_table", "label": "warm cafe tabletop with crisp daylight and tidy margin"},
        {"scene_id": "botanical_patio_breeze", "label": "airy sunlit patio framed by gentle green leaf shadows"},
        {"scene_id": "kitchen_marble_morning", "label": "bright stone counter bathed in soft morning light"},
        {"scene_id": "cozy_sofa_throw", "label": "relaxed living room corner with soft woven textures"},
        {"scene_id": "weekend_park_bench", "label": "gentle outdoor light across a clean park walkway"},
        {"scene_id": "entryway_console_neat", "label": "tidy modern entryway shelf with warm welcome glow"},
        {"scene_id": "terrace_golden_hour", "label": "golden-hour terrace backdrop with clean focal separation"},
        {"scene_id": "ceramic_counter_bright", "label": "fresh ceramic counter styled with minimal props"},
        {"scene_id": "courtyard_pastel_wall", "label": "softly textured pastel courtyard wall in open shade"},
        {"scene_id": "studio_linen_flatlay", "label": "calm flat-lay linen backdrop with crisp key light"},
    ),
    "finance_reward": (
        {"scene_id": "vault_pedestal_glow", "label": "bright polished pedestal bathed in golden rim light"},
        {"scene_id": "confetti_stage_sweep", "label": "clean celebratory studio sweep with sparkling depth accents"},
        {"scene_id": "arcade_bonus_booth", "label": "tidy sunlit prize booth framing bright reward focal props"},
        {"scene_id": "marble_showcase_gold", "label": "smooth marble counter with warm specular highlight arcs"},
        {"scene_id": "pastel_carnival_ring", "label": "cheerful pastel ring stage with soft bokeh lights"},
        {"scene_id": "treasure_alcove_warm", "label": "cozy luminous alcove highlighting shiny central items"},
        {"scene_id": "starlight_gradient_bay", "label": "deep crisp studio bay accented with glowing amber particles"},
        {"scene_id": "glass_podium_daylight", "label": "translucent podium catching bright playful reflections"},
        {"scene_id": "ribbon_table_overhead", "label": "clean overhead festive surface with uncluttered edges"},
        {"scene_id": "emerald_felt_table", "label": "rich smooth tabletop framing crisp metallic focal props"},
    ),
    "game": (
        {"scene_id": "sunlit_arena_courtyard", "label": "bright stylized courtyard arena with crisp horizon depth"},
        {"scene_id": "cloud_sky_island", "label": "floating sunlit sky platform ringed by airy soft clouds"},
        {"scene_id": "pastel_town_square", "label": "cheerful stylized plaza with uncluttered focal pathway"},
        {"scene_id": "crystal_meadow_path", "label": "luminous meadow clearing framed by vibrant clean props"},
        {"scene_id": "harbor_boardwalk_breeze", "label": "crisp coastal boardwalk under bright clear sky gradients"},
        {"scene_id": "twilight_lantern_court", "label": "warm lantern-lit courtyard with vivid foreground pop"},
        {"scene_id": "neon_circuit_stage", "label": "sleek luminous stage with clean perspective grid depth"},
        {"scene_id": "garden_terrace_steps", "label": "layered terrace garden with sunny arcade bounce light"},
        {"scene_id": "alpine_ridge_vista", "label": "bright crisp overlook with dramatic clean sky contrast"},
        {"scene_id": "workshop_bench_playful", "label": "tactile playful tabletop world with rounded studio props"},
    ),
    "social": (
        {"scene_id": "rooftop_breeze_dusk", "label": "warm breezy rooftop view with soft bokeh city glow"},
        {"scene_id": "sunlit_coffee_corner", "label": "inviting bright window booth with natural warm bounce"},
        {"scene_id": "campus_quad_morning", "label": "crisp sunlit walkway with airy open background depth"},
        {"scene_id": "boardwalk_sunset_glow", "label": "friendly coastal walkway under soft warm sunset hues"},
        {"scene_id": "colorful_murals_lane", "label": "playful clean pastel street wall bathed in soft daylight"},
        {"scene_id": "studio_bubble_backdrop", "label": "cheerful clean studio gradient with soft round depth bokeh"},
        {"scene_id": "lounge_armchair_light", "label": "modern airy seating corner with inviting warm key light"},
        {"scene_id": "picnic_blanket_shade", "label": "relaxed sunlit lawn edge with clean horizontal margin"},
        {"scene_id": "music_corner_warm", "label": "cozy upbeat corner accented by soft warm backlighting"},
        {"scene_id": "glass_atrium_bright", "label": "open bright atrium interior with crisp geometric shadows"},
    ),
    "productivity": (
        {"scene_id": "architect_desk_daylight", "label": "tidy modern desk bathed in clear morning side light"},
        {"scene_id": "minimal_glass_office", "label": "clean bright workspace with calm uncluttered glass wall"},
        {"scene_id": "warm_oak_study_nook", "label": "focused oak tabletop with gentle warm task lighting"},
        {"scene_id": "library_alcove_soft", "label": "quiet modern study corner with soft diffused bounce light"},
        {"scene_id": "blueprint_table_overhead", "label": "crisp overhead work surface with structured calm geometry"},
        {"scene_id": "skyline_focus_ledge", "label": "airy window counter overlooking calm soft-focus horizon"},
        {"scene_id": "stone_desk_minimal", "label": "sleek matte stone desk surface with bold focal contrast"},
        {"scene_id": "studio_notebook_angle", "label": "clean angled desk scene with crisp sunlit stationery props"},
        {"scene_id": "pastel_planner_flatlay", "label": "harmonious pastel work surface with balanced empty space"},
        {"scene_id": "evening_focus_lamp", "label": "calm evening desk lit by focused warm key light"},
    ),
}


@dataclass(frozen=True, slots=True)
class SceneCandidate:
    """供多样性矩阵与灵感切片使用的候选场景描述符。"""

    scene_id: str
    label: str
    source: Literal["category_scene", "category_pillar", "category_keyword", "family_template"]


def is_reward_category(category: CategorySpec) -> bool:
    """判定品类是否属于奖励/激励变现模式（与普通品类严格隔离）。"""
    return bool(
        category.monetization_mode == "reward"
        or category.allow_reward_copy
        or category.family == "finance_reward"
    )


def get_monetization_mode(category: CategorySpec) -> MonetizationMode:
    """返回品类规范化变现模式：``reward`` 或 ``regular``。"""
    return "reward" if is_reward_category(category) else "regular"


def detect_dual_world_mode(category: CategorySpec) -> str | None:
    """从品类声明式字段中探测双世界对比模式标识（零硬编码品类名称）。"""
    if category.dual_world_mode == "high_contrast_screen_vs_ambient":
        return "high_contrast_screen_vs_ambient"
    corpus_parts = [
        category.description,
        *category.safety_notes,
        *(p.summary for p in category.value_pillars),
        *(a for p in category.value_pillars for a in p.angles),
    ]
    corpus = " ".join(corpus_parts).lower()
    if (
        "high_contrast_screen_vs_ambient" in corpus
        or "screen_vs_ambient" in corpus
        or ("dual_world" in corpus and "high_contrast" in corpus)
        or ("inside" in corpus and "ambient" in corpus and "screen" in corpus)
    ):
        return "high_contrast_screen_vs_ambient"
    return None


def _slugify_scene(raw: str, fallback_idx: int) -> str:
    cleaned = "".join(ch.lower() if ch.isalnum() else "_" for ch in raw.strip())
    while "__" in cleaned:
        cleaned = cleaned.replace("__", "_")
    cleaned = cleaned.strip("_")
    return cleaned[:40] if cleaned else f"scene_{fallback_idx:02d}"


def list_scene_candidates(category: CategorySpec, *, min_count: int = 8, max_count: int = 12) -> list[SceneCandidate]:
    """为品类动态组装 8–12 个互不重复的场景候选（优先消费品类声明的 ``scenes``、支柱与关键词）。"""
    target_min = max(1, min_count)
    target_max = max(target_min, max_count)
    candidates: list[SceneCandidate] = []
    seen_ids: set[str] = set()

    def _add(scene_id: str, label: str, source: Literal["category_scene", "category_pillar", "category_keyword", "family_template"]) -> None:
        if len(candidates) >= target_max:
            return
        sid = _slugify_scene(scene_id, len(candidates) + 1)
        if sid in seen_ids:
            return
        seen_ids.add(sid)
        candidates.append(SceneCandidate(scene_id=sid, label=label.strip(), source=source))

    for scene in category.scenes:
        desc = scene.label
        if scene.prompt_hint:
            desc = f"{desc} ({scene.prompt_hint})"
        _add(scene.scene_id, desc, "category_scene")

    for pillar in category.value_pillars:
        if pillar.angles:
            for idx, angle in enumerate(pillar.angles, start=1):
                label = f"{pillar.label} — {angle}".strip(" —")
                _add(f"{pillar.pillar_id}_{idx}", label, "category_pillar")
        else:
            _add(pillar.pillar_id, f"{pillar.label}: {pillar.summary}", "category_pillar")

    for idx, kw in enumerate(category.reference_keywords, start=1):
        clean_kw = kw.strip()
        if clean_kw:
            _add(f"kw_{clean_kw}_{idx}", f"{clean_kw} focal setting with crisp breathing room", "category_keyword")

    if len(candidates) < target_min:
        templates = _FAMILY_NEUTRAL_SCENES.get(category.family, _FAMILY_NEUTRAL_SCENES["utility"])
        for tpl in templates:
            _add(tpl["scene_id"], tpl["label"], "family_template")
            if len(candidates) >= max(target_min, min(10, target_max)):
                break

    return candidates[:target_max]


def list_categories(
    config_loader: ConfigLoader,
    *,
    enabled_only: bool = True,
    monetization_mode: MonetizationMode | None = None,
    reload: bool = False,
) -> list[CategorySpec]:
    """从 ``ConfigLoader`` 动态列出品类配置。"""
    raw = config_loader.reload_categories() if reload else config_loader.load_categories()
    results: list[CategorySpec] = []
    for cat in raw.values():
        if enabled_only and not cat.enabled:
            continue
        if monetization_mode is not None and get_monetization_mode(cat) != monetization_mode:
            continue
        results.append(cat)
    return sorted(results, key=lambda c: c.category_id)


def get_category(
    config_loader: ConfigLoader,
    category_id: str,
    *,
    reload: bool = False,
) -> CategorySpec:
    """读取单个品类配置；支持强制热重载或缺失时自动重扫。"""
    if reload:
        config_loader.reload_categories()
    return config_loader.get_category(category_id, auto_reload_if_missing=True)


def assert_same_monetization(
    category: CategorySpec,
    declared_mode: str | None,
    *,
    context_label: str = "reference_app",
) -> MonetizationMode:
    """校验参考对象或素材池的变现模式与目标品类严格一致。"""
    expected = get_monetization_mode(category)
    if declared_mode is None or not str(declared_mode).strip():
        return expected
    normalized = str(declared_mode).strip().lower()
    if normalized not in {"regular", "reward"}:
        raise ValidationBlockedError(
            f"非法的变现模式 '{declared_mode}'（{context_label}），仅允许 'regular' 或 'reward'"
        )
    if normalized != expected:
        raise ValidationBlockedError(
            f"变现模式隔离拦截：{context_label} 声明为 '{normalized}'，"
            f"但品类 '{category.category_id}' 为 '{expected}'"
        )
    return expected


class CategoryRegistry:
    """支持热重载的品类发现门面，封装 ``ConfigLoader``。"""

    def __init__(self, config_loader: ConfigLoader) -> None:
        self._loader = config_loader

    def reload(self) -> dict[str, CategorySpec]:
        return self._loader.reload_categories()

    def list(
        self,
        *,
        enabled_only: bool = True,
        monetization_mode: MonetizationMode | None = None,
        reload: bool = False,
    ) -> list[CategorySpec]:
        return list_categories(
            self._loader,
            enabled_only=enabled_only,
            monetization_mode=monetization_mode,
            reload=reload,
        )

    def get(self, category_id: str, *, reload: bool = False) -> CategorySpec:
        return get_category(self._loader, category_id, reload=reload)

    def monetization_mode(self, category_id: str) -> MonetizationMode:
        return get_monetization_mode(self.get(category_id))

    def scenes(self, category_id: str, *, min_count: int = 8, max_count: int = 12) -> list[SceneCandidate]:
        return list_scene_candidates(self.get(category_id), min_count=min_count, max_count=max_count)
