"""只读遗留 PushLab 数据迁移器（Layer 1）。

设计原则：
- 对旧版源目录严格只读（SQLite 仅使用 ``?mode=ro`` URI），迁移前后核验源文件
  ``(size, mtime_ns)`` 零变化；
- 绝不打印、记录或落盘任何明文 API 密钥/令牌，仅输出脱敏元信息（host/model/protocol/has_key）；
- 不包含任何历史禁用词或旧频道标识；
- 生成的 ``config/categories/*.yaml`` 全部通过 ``CategorySpec`` 契约校验后再写入。
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
from typing import Any, Callable, Iterable
from urllib.parse import urlparse

import yaml

from pushlab2.core.contracts import CategorySpec, FourElementEvidence, ReferenceAppEvidence
from pushlab2.core.errors import VaultError
from pushlab2.core.vault import (
    LEGACY_PUSHLAB_DPAPI_ENTROPY,
    LEGACY_PUSHLAB_DPAPI_MAGIC,
    LEGACY_PUSHLAB_MAX_FILE_BYTES,
    RedactedSecret,
    Vault,
    dpapi_unprotect,
    unprotect_pushlab_dpapi_file,
)
from pushlab2.storage.db import DatabaseManager
from pushlab2.storage.repos import ReferenceAppRepo, ReferencePoolRepo

_REWARD_SUFFIX_RE = re.compile(r"[（(]\s*网赚\s*[）)]")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")

# 风格 ID 集合（与 config/styles.yaml 保持一致，避免硬编码外部逻辑依赖）
_ALL_GENERAL_STYLES: tuple[str, ...] = (
    "japanese_cel",
    "korean_manhwa",
    "american_pop",
    "modern_flat",
    "clay_paper",
    "watercolor_storybook",
    "natural_lifestyle_photo",
    "miniature_3d",
)
_ILLUSTRATED_GAME_STYLES: tuple[str, ...] = (
    "japanese_cel",
    "korean_manhwa",
    "american_pop",
    "modern_flat",
    "clay_paper",
    "watercolor_storybook",
    "miniature_3d",
    "neon_arcade",
    "retro_pixel",
)
_ALL_GAME_STYLES: tuple[str, ...] = (*_ALL_GENERAL_STYLES, "neon_arcade", "retro_pixel")

# 规范中文名 / 历史别名 -> 规范 category_id 映射（含常规与奖励版本严格分离）
LEGACY_CATEGORY_ALIASES: dict[str, str] = {
    "QR扫描": "qr_scanner",
    "二维码扫描": "qr_scanner",
    "扫码": "qr_scanner",
    "PDF": "pdf_tools",
    "PDF工具": "pdf_tools",
    "文档阅读": "pdf_tools",
    "清理": "cleaner",
    "手机清理": "cleaner",
    "文件恢复": "file_recovery",
    "照片恢复": "file_recovery",
    "下载器": "downloader",
    "视频下载": "downloader",
    "音量均衡器": "volume_equalizer",
    "音效均衡器": "volume_equalizer",
    "均衡器": "volume_equalizer",
    "圣经": "bible",
    "壁纸": "wallpaper",
    "动态壁纸": "wallpaper",
    "短剧（网赚）": "short_drama_reward",
    "短剧(网赚)": "short_drama_reward",
    "消除": "match3",
    "三消": "match3",
    "消除（网赚）": "match3_reward",
    "消除(网赚)": "match3_reward",
    "泡泡龙": "bubble_shooter",
    "方块拼图": "block_puzzle",
    "方块": "block_puzzle",
    "方块拼图（网赚）": "block_puzzle_reward",
    "方块拼图(网赚)": "block_puzzle_reward",
    "水排序": "water_sort",
    "水排序（网赚）": "water_sort_reward",
    "水排序(网赚)": "water_sort_reward",
    "麻将": "mahjong",
    "麻将游戏": "mahjong",
    "麻将（网赚）": "mahjong_reward",
    "麻将(网赚)": "mahjong_reward",
    "纸牌": "solitaire",
    "纸牌游戏": "solitaire",
    "纸牌（网赚）": "solitaire_reward",
    "纸牌(网赚)": "solitaire_reward",
    "箭头": "arrow_puzzle",
    "箭头游戏": "arrow_puzzle",
    "箭头（网赚）": "arrow_puzzle_reward",
    "箭头(网赚)": "arrow_puzzle_reward",
    "合成": "cake_merge",
    "蛋糕合成": "cake_merge",
    "巴士排队": "bus_queue",
    "解环": "ring_untangle",
    "整理排序": "room_sort",
    "模拟驾驶": "flight_landing",
    "飞行模拟": "flight_landing",
    "填色": "coloring",
    "跑酷": "parkour_runner",
    "网赚游戏": "reward_game_hub",
}

_DEFAULT_UTIL_CTA: dict[str, str] = {
    "EN": "Open Now",
    "PT": "Abrir Agora",
    "JA": "今すぐ開く",
    "KO": "지금 열기",
    "ES": "Abrir Ahora",
    "ID": "Buka Sekarang",
}
_DEFAULT_GAME_CTA: dict[str, str] = {
    "EN": "Play Now",
    "PT": "Jogar Agora",
    "JA": "今すぐ遊ぶ",
    "KO": "지금 플레이",
    "ES": "Jugar Ahora",
    "ID": "Main Sekarang",
}
_DEFAULT_REWARD_CTA: dict[str, str] = {
    "EN": "Claim & Play",
    "PT": "Jogar e Ganhar",
    "JA": "報酬と遊ぶ",
    "KO": "보상 받기",
    "ES": "Jugar y Ganar",
    "ID": "Main & Klaim",
}


def _scene(scene_id: str, label: str, prompt_hint: str, lighting: str) -> dict[str, str]:
    return {
        "scene_id": scene_id,
        "label": label,
        "prompt_hint": prompt_hint,
        "lighting": lighting,
    }


def _pillar(pillar_id: str, label: str, summary: str, *angles: str) -> dict[str, Any]:
    return {
        "pillar_id": pillar_id,
        "label": label,
        "summary": summary,
        "angles": list(angles),
    }


def _reward_safety_notes(extra: Iterable[str] = ()) -> list[str]:
    return [
        "奖励品类仅表达真实任务进度、抽奖转盘、礼盒或金币反馈，不承诺固定收益或保底提现金额",
        "不虚构具体到账数字、银行流水或瞬时暴富界面",
        *extra,
    ]


def _reward_forbidden_terms(extra: Iterable[str] = ()) -> list[str]:
    return [
        "guaranteed payout",
        "100% cash out",
        "get rich quick",
        "instant bank deposit",
        "fixed daily income",
        "zero effort salary",
        *extra,
    ]


def _build_category_blueprints() -> dict[str, dict[str, Any]]:
    """声明式 30 个规范品类蓝图（含 8–10 个独立场景，绝无通用阳台回退）。"""
    return {
        # -------------------- 实用 / 效率 / 内容 / 生活（常规） --------------------
        "qr_scanner": {
            "category_id": "qr_scanner",
            "display_name": "QR扫描",
            "family": "utility",
            "monetization_mode": "regular",
            "description": "快捷二维码与条形码识别工具，聚焦取景对焦、商品比价与票据核验。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["modern_flat", "natural_lifestyle_photo", "miniature_3d"],
            "excluded_styles": ["neon_arcade", "retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#1D4ED8",
            "cta_palette": ["#1D4ED8", "#0F766E", "#1E40AF", "#0369A1", "#334155"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "align abstract viewfinder brackets toward stylized barcode or label prop",
                "forbidden_visuals": ["real scannable QR code", "readable URL", "personal contact info"],
                "ui_focus": "clean scan frame corners and subtle light beam",
            },
            "forbidden_terms": ["guaranteed virus free", "secret wifi hack", "real scannable qr"],
            "scenes": [
                _scene("cafe_counter_scan", "咖啡馆点单台", "espresso bar counter with stylized table menu card and sleek scanning frame", "warm morning cafe window light"),
                _scene("parcel_shipping_desk", "包裹分拣台", "neat wooden shipping desk holding kraft parcel box with abstract striped label", "bright crisp daylight studio"),
                _scene("grocery_aisle_tag", "超市货架标签", "clean grocery aisle featuring fresh produce crate and abstract price tag", "even retail overhead illumination"),
                _scene("museum_exhibit_plaque", "展馆导览铭牌", "minimalist gallery pedestal next to framed artwork and small guide plaque", "soft architectural gallery spotlight"),
                _scene("airport_gate_kiosk", "登机口自助台", "modern travel gate kiosk displaying abstract boarding pass stub", "cool airy terminal daylight"),
                _scene("bookstore_spine_check", "书店图书核对", "tidy independent bookstore table with stacked hardcover books and barcode sticker", "gentle warm pendant lighting"),
                _scene("transit_turnstile_entry", "地铁闸机入口", "clean transit entry gate with abstract pass card held over illuminated pad", "modern cool daylight transit hall"),
                _scene("office_badge_checkin", "办公前台签到", "bright reception desk with visitor lanyard badge and sleek scanner stand", "clear neutral office daylight"),
                _scene("farmers_market_stall", "市集手工艺摊", "cheerful artisan craft table with ceramic mug tag and abstract scan mark", "golden late morning outdoor shade"),
            ],
            "value_pillars": [
                _pillar("instant_focus", "秒速对焦识别", "突出对准即扫的干脆手感", "curiosity", "instant_thrill"),
                _pillar("daily_errands", "日常票据与包裹", "连接购物、取件、点单真实高频场景", "calm_ritual", "fresh_drop"),
                _pillar("clean_frame", "简洁无干扰取景", "强调干净取景框与清晰反馈", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["QR scanner", "barcode reader", "viewfinder", "label scan"],
            "safety_notes": ["严禁生成真实可扫描的二维码矩阵、真实网址或个人联系方式"],
        },
        "pdf_tools": {
            "category_id": "pdf_tools",
            "display_name": "PDF",
            "family": "productivity",
            "monetization_mode": "regular",
            "description": "多格式文档阅读、拆分合并、扫描归档与电子签名效率工具。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["modern_flat", "miniature_3d", "natural_lifestyle_photo"],
            "excluded_styles": ["neon_arcade", "retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#B91C1C",
            "cta_palette": ["#B91C1C", "#1E40AF", "#0F766E", "#374151", "#991B1B"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "organize, merge, annotate, or sign crisp layered document sheets",
                "forbidden_visuals": ["fake compression percentage", "readable real contract PII", "system virus alert"],
                "ui_focus": "clean paper stack, highlight bar, stylized signature pen nib",
            },
            "forbidden_terms": ["fake file size", "legally binding guarantee", "system corrupted"],
            "scenes": [
                _scene("architect_drafting_desk", "建筑师绘图桌", "wide studio drafting table with neatly layered paper blueprints and brass pen", "crisp diffused north window light"),
                _scene("library_study_carrel", "图书馆阅览桌", "quiet wooden study table with tabbed binder, fountain pen, and reading lamp", "soft warm study lamp glow"),
                _scene("co_working_glass_booth", "共享办公隔间", "bright minimalist booth with sleek tablet showing abstract page thumbnails", "airy daylight through frosted glass"),
                _scene("campus_lecture_desk", "校园阶梯教室桌", "clean classroom desk with color-coded lecture handouts and highlighter marker", "bright morning classroom light"),
                _scene("print_shop_sorting_tray", "图文店整理台", "organized print studio counter with crisp bound reports and paper trimmer", "neutral overhead studio lighting"),
                _scene("cafe_notebook_review", "咖啡桌文档审阅", "quiet corner wooden table with neat folder, spectacles, and ceramic cup", "warm afternoon dappled sunlight"),
                _scene("home_office_organizer", "居家办公归档架", "tidy floating wooden wall shelf with slim color-tabbed document boxes", "clean natural morning daylight"),
                _scene("studio_flatlay_contract", "桌面俯拍批注", "overhead flatlay of stacked ivory document sheets, red ribbon clip, and stylus", "soft even shadowless studio light"),
                _scene("commuter_train_tablet", "通勤列车阅读", "calm train window tray holding slim tablet and sleek e-pen over paper stack", "golden sunrise window light"),
            ],
            "value_pillars": [
                _pillar("merge_and_split", "分拆合并一步到位", "用整洁叠页传达快速文档整理", "instant_thrill", "fresh_drop"),
                _pillar("clean_signing", "随时批注与签名", "强调清晰笔触与轻量办公体验", "calm_ritual", "curiosity"),
                _pillar("multi_format_hub", "多格式随身归档", "呈现多种文件标签井然有序", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["PDF reader", "document scanner", "merge PDF", "sign docs"],
            "safety_notes": ["不伪造具体压缩前后体积数字或真实个人证件/合同信息"],
        },
        "cleaner": {
            "category_id": "cleaner",
            "display_name": "清理",
            "family": "utility",
            "monetization_mode": "regular",
            "description": "相册整理、重复文件识别与存储空间清爽管理实用工具。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["modern_flat", "miniature_3d", "clay_paper"],
            "excluded_styles": ["neon_arcade", "retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#0F766E",
            "cta_palette": ["#0F766E", "#0369A1", "#1D4ED8", "#047857", "#1E3A8A"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "tidy cluttered abstract tiles or photo cards into crisp empty organizer trays",
                "forbidden_visuals": ["fake GB numbers", "fake virus warning", "fake 100% cleaned meter"],
                "ui_focus": "breezy sparkles, neat photo stacks, clean open tray contrast",
            },
            "forbidden_terms": ["virus detected", "phone will crash", "freed 10gb", "100% cleaned"],
            "scenes": [
                _scene("linen_closet_refresh", "清爽衣柜收纳", "open wooden closet shelf transitioning into neatly folded crisp pastel stacks", "bright fresh morning breeze daylight"),
                _scene("photo_album_table", "相片桌面整理", "clean studio desk sorting fanned glossy photo cards into neat tidy piles", "clear even daylight"),
                _scene("ceramic_desk_reset", "极简书桌归位", "calm workspace tray holding sleek brush, sparkling glass jar, and stacked cards", "soft airy morning light"),
                _scene("atelier_drawer_grid", "分格收纳抽屉", "top-down wooden drawer with neat geometric compartments and tidy paper tabs", "clean bright diffused light"),
                _scene("botanical_laundry_shelf", "阳光洗护架", "fresh white shelf with folded linen towels, glass spray bottle, and eucalyptus sprig", "crisp sunlit morning glare-free light"),
                _scene("gallery_wall_curation", "画廊墙面精简", "minimal white studio wall showing curated duplicate photo frames pared to one hero", "soft directional gallery daylight"),
                _scene("stationery_tray_sparkle", "文具托盘焕新", "orderly mint ceramic tray holding neat geometric blocks and sparkling dust wisps", "cool bright studio key light"),
                _scene("archive_box_labeling", "归档箱分拣角", "bright tidy storage corner with clean translucent bins and neat color tags", "clear natural daylight"),
                _scene("breezy_window_desk", "明净窗边工作台", "uncluttered light-wood desk with gentle breeze curtains and sparkling clean surface", "luminous clean morning sun"),
            ],
            "value_pillars": [
                _pillar("calm_declutter", "轻松告别杂乱", "用从杂乱到整洁的视觉秩序传达清爽感", "calm_ritual", "fresh_drop"),
                _pillar("photo_sorting", "相册相似图精简", "展示叠放照片卡片整理成单一精选", "curiosity", "light_challenge"),
                _pillar("breezy_space", "呼吸感空间体验", "明亮色调与留白突出轻量感", "instant_thrill"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["storage cleaner", "photo organizer", "duplicate cleanup", "tidy files"],
            "safety_notes": ["禁止伪造具体容量数字、清理完成状态、品牌词或系统恐吓弹窗"],
        },
        "file_recovery": {
            "category_id": "file_recovery",
            "display_name": "文件恢复",
            "family": "utility",
            "monetization_mode": "regular",
            "description": "面向误删照片、视频与文档的检索扫描与预览恢复工具。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["modern_flat", "miniature_3d", "natural_lifestyle_photo"],
            "excluded_styles": ["neon_arcade", "retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#0369A1",
            "cta_palette": ["#0369A1", "#0F766E", "#1D4ED8", "#334155", "#1E40AF"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "surface faded photo or media thumbnail cards from layered archive trays for preview",
                "forbidden_visuals": ["100% recovery guarantee", "fake recovered count", "alarming red error dialog"],
                "ui_focus": "magnifier sweep revealing crisp thumbnail cards inside organized folders",
            },
            "forbidden_terms": ["guaranteed recovery", "100% restored", "permanently lost warning"],
            "scenes": [
                _scene("darkroom_light_table", "暗房看片灯箱", "warm illuminated light table displaying crisp glowing photo slides and loupe lens", "soft focused backlight table glow"),
                _scene("memory_box_desk", "铁盒相册书桌", "open keepsake tin revealing neatly preserved travel snapshot cards and magnifying glass", "warm gentle afternoon light"),
                _scene("film_archive_shelf", "胶片档案柜台", "clean studio shelf holding labeled media reels and tidy translucent sleeve folders", "even neutral studio illumination"),
                _scene("editor_preview_desk", "剪辑台缩略图", "calm editing desk with clean grid of glowing video thumbnail tiles under soft beam", "balanced cool-warm studio light"),
                _scene("archivist_flatlay", "归档整理俯拍", "overhead view of faded outline cards snapping cleanly into crisp full-color prints", "soft diffused daylight"),
                _scene("ceramic_tray_scan", "托盘检索台", "tidy slate tray where glowing glass magnifier passes over crisp square media tiles", "clean crisp cool key light"),
                _scene("sunlit_journal_table", "阳光回忆手账桌", "open linen scrapbook table gathering loose photo prints back into neat rows", "soft warm morning sun"),
                _scene("cloud_folder_bridge", "云端文件夹台", "clean desk pedestal connecting translucent archive box to glowing display frame", "bright airy daylight"),
                _scene("studio_gallery_rack", "工作室陈列架", "minimal oak rack holding glowing square video frames in calm sequence", "soft architectural gallery light"),
            ],
            "value_pillars": [
                _pillar("preview_first", "先预览再找回选项", "只邀请查看检索结果，绝不夸张保证", "curiosity", "calm_ritual"),
                _pillar("media_types", "照片视频文档分区", "多类型缩略图阵列一目了然", "fresh_drop", "light_challenge"),
                _pillar("gentle_reassurance", "安心冷静的视觉", "稳定蓝青色调安抚误删焦虑", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["photo recovery", "video thumbnail", "restore files", "media preview"],
            "safety_notes": ["仅邀请用户查看可恢复预览选项，禁止承诺 100% 找回或虚构恢复数量"],
        },
        "downloader": {
            "category_id": "downloader",
            "display_name": "下载器",
            "family": "utility",
            "monetization_mode": "regular",
            "description": "高清媒体保存、离线播放列表与下载队列管理工具。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["modern_flat", "miniature_3d", "japanese_cel"],
            "excluded_styles": ["neon_arcade", "retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#1E40AF",
            "cta_palette": ["#1E40AF", "#0E7490", "#6D28D9", "#0F766E", "#1D4ED8"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "guide stylized media reel cards smoothly downward into an organized offline tray",
                "forbidden_visuals": ["fake copyright bypass claim", "privacy/adblock promise", "real platform logos"],
                "ui_focus": "crisp downward arrow token, clean progress bar, neat media queue cards",
            },
            "forbidden_terms": ["bypass copyright", "block all ads", "download any private video"],
            "scenes": [
                _scene("cinema_lounge_desk", "家庭影音桌面", "cozy media desk with sleek portable display holding abstract film cards and tray", "soft moody cool-warm accent light"),
                _scene("commuter_window_seat", "高铁离线观影", "modern train window seat with headphones resting beside glowing offline clip cards", "crisp golden morning window light"),
                _scene("studio_media_conveyor", "媒体队列滑道", "minimalist studio ramp guiding colorful abstract video tiles into tidy docking box", "bright clean daylight studio"),
                _scene("night_desk_queue", "夜读下载书桌", "calm evening desk with neat vertical playlist stack and warm ambient strip lamp", "cozy warm dusk lamp light"),
                _scene("cafe_earbuds_pause", "咖啡桌耳机缓存", "clean table setup with wireless earbuds case beside tidy square video thumbnails", "soft natural overcast light"),
                _scene("flight_tray_offline", "机舱离线片单", "calm airplane window tray holding slim tablet with neatly cached travel reels", "bright high-altitude cloud light"),
                _scene("library_media_station", "影音整理站", "tidy birch counter displaying sorted resolution badges and clean reel sleeves", "even neutral studio lighting"),
                _scene("creator_shelf_stack", "创作素材架", "orderly creative shelf organizing glowing filmstrip blocks in sleek slots", "balanced warm-cool key light"),
                _scene("pastel_dock_tray", "极简收纳坞", "clean pastel pedestal where crisp arrow icon nests media cards in a neat dock", "airy bright shadowless light"),
            ],
            "value_pillars": [
                _pillar("queue_clarity", "下载列表清晰可控", "展示有序媒体队列与离线就绪感", "calm_ritual", "fresh_drop"),
                _pillar("fast_save", "轻点即存随时看", "突出下行箭头与收纳完成的利落感", "instant_thrill", "curiosity"),
                _pillar("offline_freedom", "通勤离线不卡顿", "呈现列车与机舱等离线观影场景", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["video downloader", "media queue", "offline save", "playlist manager"],
            "safety_notes": ["仅参考下载列表与媒体选择，不延伸至隐私保护、广告拦截或绕过版权承诺"],
        },
        "volume_equalizer": {
            "category_id": "volume_equalizer",
            "display_name": "音量均衡器",
            "family": "utility",
            "monetization_mode": "regular",
            "description": "多频段音效均衡、低音调校与频谱可视化音频工具。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "modern_flat", "korean_manhwa"],
            "excluded_styles": ["retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#5B21B6",
            "cta_palette": ["#5B21B6", "#0E7490", "#1E40AF", "#BE185D", "#4338CA"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "slide tactile multi-band EQ faders alongside luminous acoustic spectrum bars",
                "forbidden_visuals": ["exaggerated 1000% volume claim", "broken speaker warning"],
                "ui_focus": "clean vertical sliders, rotary bass knob, smooth glowing wave ribbons",
            },
            "forbidden_terms": ["200% boost", "500% boost", "1000% louder", "blown speaker"],
            "scenes": [
                _scene("vinyl_listening_nook", "黑胶试听角", "warm walnut shelf with turntable, glowing spectrum strip, and sleek EQ sliders", "amber dusk studio mood light"),
                _scene("mixing_console_closeup", "调音台推子特写", "angled studio audio console with tactile metallic faders and crisp glowing bars", "clean indigo and coral rim light"),
                _scene("subway_headphones_glow", "通勤耳机律动", "stylized sleek headphones floating amid translucent violet acoustic wave ribbons", "crisp twilight atmospheric glow"),
                _scene("midnight_synth_desk", "深夜音频桌面", "tidy studio desk featuring compact speaker monitor, rotary dial, and soft equalizer arc", "warm tungsten lamp with cool cyan rim"),
                _scene("acoustic_foam_booth", "录音棚声学墙", "minimal textured acoustic wall framing suspended glowing frequency equalizer columns", "balanced soft studio key light"),
                _scene("home_theater_shelf", "客厅声场音箱", "clean contemporary soundbar credenza with subtle rising pastel audio wave curves", "gentle evening living-room glow"),
                _scene("jogging_park_audio", "晨跑音频节奏", "clean park trail bench with sleek earbuds case radiating crisp geometric sound rings", "fresh bright sunrise daylight"),
                _scene("cafe_focus_audio", "咖啡馆降噪调音", "calm wooden cafe corner with matte headphones and neat floating EQ knob dial", "soft warm afternoon daylight"),
                _scene("minimal_pedestal_waves", "极简声波陈列台", "sleek matte slate plinth holding illuminated glass spectrum equalizer bars", "crisp dramatic museum rim light"),
            ],
            "value_pillars": [
                _pillar("tactile_faders", "多段推子细腻调校", "用精致旋钮和推子传达专业可控感", "curiosity", "calm_ritual"),
                _pillar("living_spectrum", "可视化律动频谱", "干净发光波纹呈现层次清晰的音色", "instant_thrill", "fresh_drop"),
                _pillar("daily_listening", "耳机与音箱随心切换", "贴近通勤、试听与夜晚专注场景", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["equalizer", "bass booster", "audio spectrum", "EQ faders"],
            "safety_notes": ["避免夸大音量倍率数字（如 500%/1000%）或损坏扬声器的夸张表达"],
        },
        "bible": {
            "category_id": "bible",
            "display_name": "圣经",
            "family": "content",
            "monetization_mode": "regular",
            "description": "每日经文卡片、安静阅读计划与离线章节浏览应用。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["watercolor_storybook", "natural_lifestyle_photo", "clay_paper"],
            "excluded_styles": ["neon_arcade", "retro_pixel", "american_pop"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#7C2D12",
            "cta_palette": ["#7C2D12", "#92400E", "#1E3A5F", "#3F6212", "#6B21A8"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "present serene open-book reading pages, warm verse card, and silk ribbon bookmark",
                "forbidden_visuals": ["active audio player promises", "denominational conflict imagery", "cluttered neon badges"],
                "ui_focus": "ivory reading card, botanical olive sprig, gentle warm light beam",
            },
            "forbidden_terms": ["guaranteed miracle", "audio bible live now", "prosperity cash"],
            "scenes": [
                _scene("morning_sun_table", "晨光木桌阅读", "open linen-bound book beside ceramic tea cup and olive branch on sunlit oak table", "warm golden sunrise window light"),
                _scene("stained_glass_window", "彩窗柔光长凳", "quiet arched stone sill illuminated by gentle colorful stained-glass sunlight beams", "serene diffused morning cathedral glow"),
                _scene("botanical_garden_bench", "静谧花园长椅", "weathered cedar garden bench holding ribbon-marked daily verse card beneath leaves", "soft dappled afternoon sun"),
                _scene("evening_candle_desk", "暮色书灯桌角", "peaceful study corner with warm linen lampshade, open cream page, and brass bookmark", "gentle cozy amber evening light"),
                _scene("coastal_dawn_ledge", "海岸黎明石台", "calm limestone overlook with open journal and morning verse card facing misty sea", "soft pastel dawn horizon light"),
                _scene("library_window_nook", "木质书房窗台", "cozy arched reading nook cushion with neatly folded blanket and crisp cream pages", "bright gentle overcast daylight"),
                _scene("meadow_picnic_cloth", "草地亚麻晨读", "simple folded woven linen cloth holding slim pocket book and wildflowers", "airy fresh morning sunlight"),
                _scene("courtyard_fountain_edge", "庭院水池边", "quiet Mediterranean stone courtyard edge with terracotta planter and open cream page", "warm tranquil late-afternoon light"),
                _scene("minimal_flatlay_verse", "素雅经文俯拍", "overhead flatlay of handmade cotton paper card, pressed dried leaf, and gold clip", "soft calm diffused studio light"),
            ],
            "value_pillars": [
                _pillar("daily_verse", "每日一句安静陪伴", "以柔和纸感经文卡营造晨间仪式", "calm_ritual", "fresh_drop"),
                _pillar("clear_reading", "护眼浅色离线阅读", "突出简洁舒适的排版与丝带书签", "curiosity"),
                _pillar("steady_plan", "按日打卡温习计划", "温和鼓励每天片刻宁静阅读", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["daily verse", "holy bible", "reading plan", "quiet devotion"],
            "safety_notes": ["听经等功能若未上线不作为当前卖点展示，视觉保持克制宁静"],
        },
        "wallpaper": {
            "category_id": "wallpaper",
            "display_name": "壁纸",
            "family": "lifestyle",
            "monetization_mode": "regular",
            "description": "4K 高清静态与动态手机壁纸精选库，突出屏幕高对比视觉与环境光反差。",
            "is_game": False,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "japanese_cel", "korean_manhwa", "watercolor_storybook", "natural_lifestyle_photo"],
            "excluded_styles": ["retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#1D4ED8",
            "cta_palette": ["#1D4ED8", "#6D28D9", "#0E7490", "#BE123C", "#1E3A8A"],
            "dual_world_mode": "high_contrast_screen_vs_ambient",
            "gameplay_contract": {
                "core_action": "display ultra-vivid glowing 4K artwork strictly inside a flagship portrait smartphone screen against a calm muted ambient backdrop",
                "forbidden_visuals": ["match world/theme/palette inside and outside phone", "trademarked car/superhero brands", "cropped blurry lock screen"],
                "ui_focus": "razor-sharp luminous phone display contrasting crisply with desaturated calm surroundings",
            },
            "forbidden_terms": ["match world inside outside", "match palette inside outside", "free brand logo"],
            "scenes": [
                _scene("slate_desk_aurora", "暗板桌面极光屏", "matte charcoal desk framing flagship phone glowing with vivid emerald-violet aurora art", "muted dim slate ambient vs blazing 4K screen"),
                _scene("linen_bedside_nebula", "亚麻床头星云屏", "desaturated warm-gray linen nightstand holding phone lit by luminous magenta nebula", "soft low ambient twilight vs crisp luminous screen"),
                _scene("concrete_plinth_koi", "素混凝土锦鲤屏", "minimal pale concrete pedestal supporting sleek phone glowing with radiant scarlet koi art", "neutral overcast gray backdrop vs vivid bright screen"),
                _scene("misty_window_mountain", "雾窗边雪峰屏", "quiet foggy gray studio window ledge displaying phone alive with sunlit alpine glow", "muted cool mist outside vs golden-cyan glowing display"),
                _scene("matte_wood_botanical", "原木桌翡翠叶屏", "calm desaturated ash-wood surface holding phone glowing with jewel-toned tropical glass leaves", "restrained neutral ambient vs vibrant backlit screen"),
                _scene("velvet_tray_ocean", "灰绒托盘深海屏", "minimalist smoke-gray tray cradling phone radiating luminous turquoise bioluminescent waves", "low-key quiet ambient vs high-contrast vivid screen"),
                _scene("travertine_arch_sunset", "洞石拱台落日屏", "neutral sand travertine surface contrasting a sleek phone blazing with molten amber sunset art", "calm matte beige ambient vs radiant glowing screen"),
                _scene("brushed_metal_cyber", "拉丝金属霓虹屏", "dark quiet brushed-aluminum desk holding phone glowing with electric sapphire city reflections", "subdued cool gray ambient vs crisp high-contrast screen"),
                _scene("ceramic_shelf_blossom", "素陶架樱花光屏", "soft desaturated stone shelf displaying flagship phone glowing with vivid sunlit blossom art", "quiet neutral daylight vs luminous vivid display"),
            ],
            "value_pillars": [
                _pillar("screen_pop", "一亮屏就惊艳", "严格保持手机屏内高对比 4K 发光画面与屏外克制低饱和环境的双世界反差", "instant_thrill", "fresh_drop"),
                _pillar("curated_packs", "每日精选主题合集", "呈现清晰干净的分组切换与高品位审美", "curiosity", "calm_ritual"),
                _pillar("fresh_refresh", "一键焕新锁屏气质", "用质感光影传达换壁纸的愉悦瞬间", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_UTIL_CTA),
            "reference_keywords": ["4K wallpaper", "live wallpaper", "lock screen", "dual world screen contrast"],
            "safety_notes": [
                "强制 dual_world_mode=high_contrast_screen_vs_ambient：旗舰竖屏手机内为高对比发光 4K 作品，屏外为克制低饱和背景",
                "禁止使用屏内外同主题/同配色融合表述，不照搬第三方受保护车型或 IP",
            ],
        },
        # -------------------- 内容（网赚） --------------------
        "short_drama_reward": {
            "category_id": "short_drama_reward",
            "display_name": "短剧（网赚）",
            "family": "content",
            "monetization_mode": "reward",
            "description": "竖屏高能短剧追更应用，结合观剧进度、礼盒与金币奖励任务反馈。",
            "is_game": False,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["korean_manhwa", "japanese_cel", "miniature_3d"],
            "excluded_styles": ["retro_pixel"],
            "allowed_styles": list(_ALL_GENERAL_STYLES),
            "brand_cta_hex": "#BE123C",
            "cta_palette": ["#BE123C", "#B45309", "#7E22CE", "#9D174D", "#C2410C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "combine dramatic episodic cliffhanger reel cards with crisp reward chest, coin, or gift-box cues",
                "forbidden_visuals": ["guaranteed cash amounts", "fake bank transfer screenshots", "explicit violent imagery"],
                "ui_focus": "glowing vertical episode frames paired with golden reward emblem and clean progress ribbon",
            },
            "forbidden_terms": _reward_forbidden_terms(["binge to retire", "instant paypal proof"]),
            "scenes": [
                _scene("velvet_cinema_reel", "丝绒影院卷轴", "dramatic crimson curtain backdrop framing glowing vertical drama frame and golden gift box", "rich theatrical spotlight rim light"),
                _scene("penthouse_twist_night", "夜景露台反转", "sleek twilight city-view lounge highlighting luminous episode card and sparkling reward coins", "glamorous deep indigo and amber neon"),
                _scene("rooftop_rain_hook", "雨夜街头悬念", "stylish wet city crosswalk reflecting warm marquee lights beside glowing golden ticket stub", "moody cinematic magenta-blue rain glow"),
                _scene("ballroom_reveal_stage", "华丽舞会揭晓", "grand chandelier bokeh backdrop with suspended gilded reel card and mystery prize ribbon", "warm sparkling golden event lighting"),
                _scene("espresso_drama_break", "午休追剧桌面", "cozy stylish cafe table holding portrait drama card beside popping gold bonus chest", "soft warm afternoon key light"),
                _scene("subway_cliffhanger", "通勤追剧时刻", "modern evening window reflection paired with bright glowing play button and coin burst", "crisp twilight blue-gold contrast"),
                _scene("vintage_marquee_box", "复古灯箱剧场", "charming illuminated theater marquee frame wrapped around glowing drama preview card", "warm incandescent golden marquee glow"),
                _scene("studio_clapper_reward", "片场打板礼盒", "sleek film clapperboard resting beside radiant episode preview card and gift ribbon", "crisp studio three-point lighting"),
                _scene("starlight_gift_lounge", "星光礼遇客厅", "plush modern sofa corner illuminated by soft drama screen glow and floating golden sparkles", "cozy warm dusk ambient glow"),
            ],
            "value_pillars": [
                _pillar("cliffhanger_hook", "高能反转停不下来", "用戏剧感分镜钩住下一集好奇心", "curiosity", "instant_thrill"),
                _pillar("watch_reward_loop", "追剧解锁任务礼盒", "明确呈现金币、礼盒与任务进度反馈，不虚构收益", "reward_hook", "fresh_drop"),
                _pillar("bite_size_binge", "碎片时间随时看", "突出一集两分钟的轻松节奏", "calm_ritual", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["short drama", "vertical reels", "episode rewards", "gift chest"],
            "safety_notes": _reward_safety_notes(["短剧画面保持健康正向，避免低俗或暴力冲突"]),
        },
        # -------------------- 游戏（常规） --------------------
        "match3": {
            "category_id": "match3",
            "display_name": "消除",
            "family": "game",
            "monetization_mode": "regular",
            "description": "经典三消与连击消除益智游戏，聚焦清脆爆裂手感与色彩爽感。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "clay_paper", "japanese_cel", "american_pop"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#BE123C",
            "cta_palette": ["#BE123C", "#1D4ED8", "#0F766E", "#B45309", "#6D28D9"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "match three or more glossy faceted tiles on one crisp unified game board with sparkling combo burst",
                "forbidden_visuals": ["duplicate boards", "cash/coin payout banner in regular mode", "photorealistic human face clutter"],
                "ui_focus": "single clear grid segment, glowing matched trio, juicy particle burst",
            },
            "forbidden_terms": ["win real money", "cash out", "daily payout"],
            "scenes": [
                _scene("candy_island_board", "糖果浮岛棋盘", "floating pastel island plinth supporting glossy gem match-3 grid mid combo burst", "bright joyful sunny sky light"),
                _scene("enchanted_grove_tiles", "森林宝石阵", "mossy sunlit clearing with luminous carved stone match board and glowing leaf sparkles", "warm golden dappled forest beams"),
                _scene("bakery_glaze_tray", "甜品釉面盘", "glossy frosted pastry tray filled with colorful matching macaron and berry tiles", "crisp cheerful patisserie lighting"),
                _scene("crystal_cavern_glow", "水晶洞窟盘面", "clean sapphire crystal alcove illuminating crisp glowing faceted matching gems", "luminous cool-warm crystalline rim light"),
                _scene("meadow_picnic_grid", "花甸野餐棋盘", "bright stylized spring meadow board packed with vivid juicy fruit and blossom tiles", "airy cheerful daylight"),
                _scene("clockwork_toy_table", "发条玩具桌", "charming painted wooden workshop table holding rounded tactile tile matching frame", "warm cozy studio key light"),
                _scene("coral_reef_bubbles", "珊瑚海砖阵", "sunny shallow turquoise reef framing glossy pearl and shell match tiles with bubbles", "sparkling sunlit underwater caustics"),
                _scene("festival_lantern_board", "灯笼庆典盘", "vibrant stylized twilight plaza glowing with jade and amber lanterns around a crisp tile board", "warm festive lantern rim light"),
                _scene("starlit_arcade_stage", "星辉舞台盘", "glossy midnight arcade platform bursting with neon confetti above matched trio tiles", "electric cyan and magenta glow"),
            ],
            "value_pillars": [
                _pillar("juicy_combo", "三连爆裂超解压", "强化高亮消除瞬间与清脆粒子反馈", "instant_thrill", "light_challenge"),
                _pillar("visual_variety", "色彩丰富一眼读懂", "高辨识度棋子形状与清晰单盘面", "fresh_drop", "curiosity"),
                _pillar("casual_flow", "随时随地轻松来一局", "传递碎片时间的治愈爽感", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["match 3", "tile match", "combo burst", "puzzle board"],
            "safety_notes": ["常规品类严格隔离网赚现金/提现暗示；排除自然生活摄影风格"],
        },
        "bubble_shooter": {
            "category_id": "bubble_shooter",
            "display_name": "泡泡龙",
            "family": "game",
            "monetization_mode": "regular",
            "description": "弹射瞄准与连环爆泡休闲益智游戏，突出通透玻璃泡泡光泽与反弹路径。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "japanese_cel", "american_pop", "clay_paper"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#0E7490",
            "cta_palette": ["#0E7490", "#BE123C", "#1D4ED8", "#6D28D9", "#0F766E"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "launch a glossy colored bubble along a dotted aim arc into a clustered honeycomb of shining bubbles",
                "forbidden_visuals": ["realistic photography background", "cash payout claims", "crowded messy split panels"],
                "ui_focus": "clean launcher, glowing dotted aim line, radiant popping bubble cluster",
            },
            "forbidden_terms": ["win real money", "cash out", "guaranteed prize"],
            "scenes": [
                _scene("sunny_lagoon_pop", "阳光泻湖泡阵", "bright stylized turquoise bay framed by glowing iridescent bubble clusters above a wooden cannon", "sparkling sunlit ocean caustics"),
                _scene("sky_clouds_arc", "云端彩虹泡链", "fluffy sunlit cloud arena with crisp rainbow-tinted glass bubbles bursting into star mist", "bright airy azure sky daylight"),
                _scene("botanical_glasshouse", "玻璃花房泡景", "clean sunlit conservatory vault filled with suspended dewy jewel bubbles and curved aim dots", "soft luminous greenhouse daylight"),
                _scene("starlight_carousel", "星光旋转舞台", "playful carnival awning glowing with pastel spotlights illuminating glossy clustered bubbles", "warm sparkling twilight glow"),
                _scene("bamboo_waterfall", "翠竹瀑布泡池", "serene stylized bamboo alcove framing floating clear jade and coral bubbles", "fresh misty morning sunbeams"),
                _scene("candy_arcade_ring", "甜趣弹射台", "clean glossy pop-art lane featuring bouncing candy-colored spheres and snappy shockwave rings", "punchy bright studio key light"),
                _scene("twilight_pier_glow", "暮色码头泡灯", "stylized painted wooden pier overlooking shimmering pastel bubbles lit from within", "golden dusk rim glow"),
                _scene("crystal_dome_pop", "水晶穹顶连爆", "clean faceted ice dome reflecting rainbow arcs of popping cyan and violet spheres", "crisp crystalline rim lighting"),
                _scene("orchard_canopy_pop", "果园树冠彩泡", "cheerful sunlit orchard clearing with berry-bright glossy bubbles sparkling mid-air", "warm afternoon golden light"),
            ],
            "value_pillars": [
                _pillar("aim_and_pop", "瞄准反弹连环爆", "突出虚线瞄准与清脆爆裂快感", "instant_thrill", "light_challenge"),
                _pillar("glossy_clarity", "晶莹通透视觉爽感", "彩虹高光泡泡带来极强视觉吸引", "fresh_drop", "curiosity"),
                _pillar("relaxing_rhythm", "零压力解压节奏", "轻松清屏的舒缓成就感", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["bubble shooter", "aim arc", "color pop", "bubble cluster"],
            "safety_notes": ["排除自然生活摄影，保持游戏化晶莹质感与单连续场景"],
        },
        "block_puzzle": {
            "category_id": "block_puzzle",
            "display_name": "方块拼图",
            "family": "game",
            "monetization_mode": "regular",
            "description": "木质与宝石积木拖拽填行消除益智游戏，主打清爽整行清除与脑力满足。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "clay_paper", "modern_flat", "american_pop"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#B45309",
            "cta_palette": ["#B45309", "#1E40AF", "#0F766E", "#7C2D12", "#4338CA"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "snap geometric wooden or jewel block shapes into a single crisp square grid to clear a glowing full line",
                "forbidden_visuals": ["natural photo clutter", "duplicate puzzle grids", "reward cash overlays"],
                "ui_focus": "single grid board, glowing cleared row sweep, tactile beveled block pieces",
            },
            "forbidden_terms": ["win real money", "cash out", "daily income"],
            "scenes": [
                _scene("walnut_craft_board", "胡桃木工坊棋盘", "warm sculpted oak game board framed by smooth painted wood blocks mid row clear", "soft warm workshop daylight"),
                _scene("pastel_clay_grid", "奶油黏土拼盘", "cozy sculpted matte clay grid with rounded pastel blocks clicking into place", "bright even tabletop studio light"),
                _scene("jade_temple_table", "翡翠石案积木", "clean carved cream stone grid filled with glowing amber and teal gem blocks", "crisp golden angled key light"),
                _scene("neon_grid_pulse", "霓虹几何清行", "sleek midnight grid plate lighting up a crisp horizontal streak of cyan and gold cubes", "vivid electric rim illumination"),
                _scene("sunlit_study_board", "晨光书房桌盘", "tidy birch tabletop holding crisp geometric wooden tile tray with glowing clear line", "airy soft morning daylight"),
                _scene("coastal_driftwood", "海岸暖木棋盘", "bright stylized seaside dock table with smooth sea-glass and honey-wood puzzle blocks", "fresh golden coastal sun"),
                _scene("origami_paper_grid", "折纸艺术格子", "layered crisp paper-craft square matrix holding bold folded geometric block shapes", "clean shadowless craft light"),
                _scene("autumn_cabin_hearth", "秋意木屋棋局", "cozy stylized timber desk featuring warm maple and amber block pieces glowing on row clear", "warm late-afternoon window sun"),
                _scene("minimal_mint_tray", "薄荷极简托盘", "sleek matte mint pedestal framing crisp beveled coral, navy, and gold block tiles", "bright balanced studio light"),
            ],
            "value_pillars": [
                _pillar("line_clear_snap", "一放即消整行爽感", "聚焦木块卡位与整行发光清除瞬间", "instant_thrill", "light_challenge"),
                _pillar("calm_strategy", "不限时烧脑刚刚好", "呈现干净有序的方块逻辑美感", "calm_ritual", "curiosity"),
                _pillar("tactile_blocks", "温润积木精致手感", "强调倒角立体材质与高对比配色", "fresh_drop"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["block puzzle", "wood block", "line clear", "grid logic"],
            "safety_notes": ["常规品类不含网赚/提现元素；排除自然生活摄影风格"],
        },
        "water_sort": {
            "category_id": "water_sort",
            "display_name": "水排序",
            "family": "game",
            "monetization_mode": "regular",
            "description": "彩色液体试管倾倒归类益智游戏，强调通透玻璃质感与流畅倾倒弧线。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "japanese_cel", "watercolor_storybook", "clay_paper"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#0E7490",
            "cta_palette": ["#0E7490", "#6D28D9", "#1D4ED8", "#0F766E", "#BE123C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "pour a crisp ribbon of glowing colored liquid between clear rounded glass tubes until each tube holds one solid color",
                "forbidden_visuals": ["natural photo clutter", "cash payout claims in regular mode", "broken shattered glass"],
                "ui_focus": "single tilted pouring tube, smooth laminar stream, vivid crisp color layers",
            },
            "forbidden_terms": ["win real money", "cash out", "instant withdrawal"],
            "scenes": [
                _scene("alchemy_glass_rack", "奇幻玻璃试管架", "polished brass-trimmed rack holding glowing layered crystal tubes mid sleek pour", "bright sunlit studio rim light"),
                _scene("pastel_lab_counter", "马卡龙试验台", "clean glossy pastel tabletop with crisp rounded tubes pouring vibrant cyan liquid", "airy shadowless softbox lighting"),
                _scene("botanical_apothecary", "植物花露工坊", "bright stylized conservatory sill displaying vivid botanical colored elixir vials", "warm golden sunlit leaf glow"),
                _scene("ice_crystal_bar", "冰晶虹彩水台", "frosted translucent glacier plinth framing radiant sapphire, coral, and lemon tubes", "crisp cool crystalline backlight"),
                _scene("watercolor_studio_tray", "水彩颜料调液", "bright painted tabletop holding sleek clear vials pouring luminous jewel pigments", "soft diffused daylight"),
                _scene("starlight_potion_ring", "星辉彩液圆台", "midnight indigo pedestal glowing softly under iridescent layered glass flasks", "vivid cyan and gold magical rim light"),
                _scene("ceramic_tea_infusion", "琉璃茶汤分装", "clean sculpted ceramic tray with crisp glass tubes pouring glowing amber and jade layers", "gentle calm morning sunbeams"),
                _scene("retro_arcade_tubes", "复古像素液管", "crisp playful pixel-art laboratory shelf bursting with sparkling matched color tubes", "bright arcade accent lighting"),
                _scene("coastal_glass_stand", "海风玻璃陈列架", "clean white coastal plinth holding bright sea-glass colored tubes with sparkling droplets", "fresh bright ocean daylight"),
            ],
            "value_pillars": [
                _pillar("smooth_pour", "丝滑倾倒极度治愈", "突出彩液倾倒弧线与水面波纹", "calm_ritual", "instant_thrill"),
                _pillar("color_satisfaction", "同色归满瞬间解压", "高对比分层液体一眼读懂规则", "fresh_drop", "curiosity"),
                _pillar("tidy_brain_teaser", "一步错步步想的巧思", "激发轻松挑战与整理欲", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["water sort", "color tubes", "liquid pour", "sorting puzzle"],
            "safety_notes": ["常规版本不出现现金或提现文案；排除自然生活摄影"],
        },
        "mahjong": {
            "category_id": "mahjong",
            "display_name": "麻将",
            "family": "game",
            "monetization_mode": "regular",
            "description": "经典立牌与整行滑动消除麻将益智游戏，呈现温润玉质牌面与清爽配对。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "watercolor_storybook", "japanese_cel", "clay_paper"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#0F766E",
            "cta_palette": ["#0F766E", "#166534", "#9A3412", "#1E40AF", "#7C2D12"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "pair crisp ivory-and-jade mahjong tiles on a calm tidy tabletop board with glowing matched tile pair",
                "forbidden_visuals": ["casino chip pile in regular mode", "gambling debt messaging", "photorealistic cluttered room"],
                "ui_focus": "large legible classic engraved tile motifs, gentle glow halo between matching pair",
            },
            "forbidden_terms": ["win real money", "casino jackpot", "guaranteed payout"],
            "scenes": [
                _scene("jade_tea_pavilion", "竹亭翠玉牌桌", "serene stylized garden pavilion table with ivory-jade mahjong tiles glowing mid pair", "warm morning breeze sunlight"),
                _scene("bamboo_scroll_desk", "竹韵书案棋盘", "calm carved cedar tabletop holding neat glowing tile rows and subtle bamboo motif", "soft dappled golden daylight"),
                _scene("courtyard_koi_edge", "锦鲤庭院石桌", "bright stylized courtyard table near calm turquoise pond with crisp raised jade tiles", "fresh airy afternoon sun"),
                _scene("cherry_blossom_mat", "樱庭春色牌局", "soft pink petal accents framing a crisp teal mat stacked with glossy ivory tile pairs", "gentle warm spring daylight"),
                _scene("lantern_veranda_evening", "灯笼廊下晚局", "cozy glowing paper-lantern eaves illuminating polished bamboo-backed tile rows", "warm amber evening glow"),
                _scene("celadon_studio_tray", "青瓷釉面棋盘", "refined matte celadon tray featuring sculpted beveled tiles snapping together cleanly", "crisp even studio illumination"),
                _scene("maple_autumn_table", "枫叶秋日牌桌", "warm crimson maple edge accent framing a clean cream-and-jade tile layout", "golden late-autumn sunlight"),
                _scene("minimal_silk_table", "素锦大字清晰盘", "calm slate-teal silk mat displaying extra-legible bold engraved matching pair tiles", "clean soft overhead daylight"),
                _scene("clay_diorama_parlor", "黏土微缩茶室", "tactile handcrafted miniature tea parlor table crowned by chunky glossy mahjong tiles", "cozy bright studio key light"),
            ],
            "value_pillars": [
                _pillar("large_clear_tiles", "大字清晰护眼好认", "突出温润玉质牌面与一目了然的配对", "calm_ritual", "fresh_drop"),
                _pillar("crisp_pair_snap", "成对消除清脆爽感", "聚焦高亮配对连线与温润光晕", "instant_thrill", "curiosity"),
                _pillar("daily_zen_match", "每天一局练眼力", "传递宁静从容的益智陪伴", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["mahjong", "tile pairing", "jade tiles", "board puzzle"],
            "safety_notes": ["不带币数、通关状态或赌博表达；排除自然生活摄影"],
        },
        "solitaire": {
            "category_id": "solitaire",
            "display_name": "纸牌",
            "family": "game",
            "monetization_mode": "regular",
            "description": "经典克朗代克纸牌接龙游戏，聚焦顺畅翻牌列叠与沉稳桌面质感。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "modern_flat", "watercolor_storybook", "japanese_cel"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#166534",
            "cta_palette": ["#166534", "#0F766E", "#1E40AF", "#991B1B", "#7C2D12"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "cascade crisp fanned playing cards along clean classic felt columns toward a neat glowing ace stack",
                "forbidden_visuals": ["gambling chips in regular mode", "fake no-ads badges", "cashout banners"],
                "ui_focus": "single clean felt tabletop, crisp corner suit glyphs, dynamic card flip arc",
            },
            "forbidden_terms": ["win real money", "casino bet", "cash out", "guaranteed win"],
            "scenes": [
                _scene("emerald_felt_classic", "经典祖母绿绒面", "crisp emerald felt table framing neatly cascaded classic cards mid golden arc flip", "balanced bright overhead table light"),
                _scene("coastal_breeze_table", "海风蓝绒接龙", "airy cerulean tabletop with clean ivory fanned card columns and gentle gull sky glow", "fresh sunny coastal daylight"),
                _scene("autumn_oak_lounge", "橡木秋意牌局", "warm walnut card table inlaid with teal mat and crisp gilded deck flips", "warm afternoon window glow"),
                _scene("botanical_conservatory_deck", "温室花影桌牌", "bright airy stylized garden desk framed by sunlit leaves around tidy card stacks", "soft dappled morning sunlight"),
                _scene("midnight_velvet_ace", "午夜星绒叠牌", "deep navy velvet tabletop sparkling softly beneath soaring glowing suit cards", "crisp warm-gold and cyan rim light"),
                _scene("paper_craft_columns", "纸艺层叠接龙", "tactile matte layered cardstock columns casting gentle crisp shadows on sage table", "clean even studio key light"),
                _scene("cafe_brass_lamp", "咖啡馆铜灯纸牌", "cozy illustrated table glowing softly under vintage dome lamp with neat card spread", "warm inviting evening glow"),
                _scene("festival_gold_cascade", "庆典金弧飞牌", "cheerful clean royal-blue felt lit by crisp celebratory trailing arc of flipped cards", "luminous bright key lighting"),
                _scene("nordic_minimal_slate", "北欧极简灰蓝盘", "clean muted slate-teal surface showcasing extra-crisp large-index classic card suits", "bright crisp diffused daylight"),
            ],
            "value_pillars": [
                _pillar("classic_cascade", "经典接龙丝滑翻牌", "呈现干净牌列与顺畅飞牌弧线", "calm_ritual", "instant_thrill"),
                _pillar("clear_large_suits", "大花色清晰易读", "高对比红黑花色减少视觉疲劳", "fresh_drop", "curiosity"),
                _pillar("daily_deal", "每日一局轻松动脑", "温和吸引玩家开启挑战", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["solitaire", "klondike", "card cascade", "daily deal"],
            "safety_notes": ["避免容量、无广告或必胜承诺；常规模式不含赌博/现金要素；排除自然生活摄影"],
        },
        "arrow_puzzle": {
            "category_id": "arrow_puzzle",
            "display_name": "箭头",
            "family": "game",
            "monetization_mode": "regular",
            "description": "方向箭头解谜逃脱游戏，点击疏通交错彩箭路径并清屏过关。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "modern_flat", "american_pop", "clay_paper"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#1D4ED8",
            "cta_palette": ["#1D4ED8", "#0F766E", "#6D28D9", "#B45309", "#BE123C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "slide crisp glowing directional arrows clear out of a neat interlocking puzzle grid without colliding",
                "forbidden_visuals": ["natural photo clutter", "cash payout banners in regular mode", "messy unreadable mazes"],
                "ui_focus": "bold colorful directional arrow blocks, glowing exit motion trail",
            },
            "forbidden_terms": ["win real money", "cash out", "daily earnings"],
            "scenes": [
                _scene("ivory_grid_studio", "象牙白清晰棋盘", "clean sculpted ivory square board with bold coral, teal, and indigo arrows sliding free", "crisp bright studio key light"),
                _scene("slate_neon_escape", "午夜霓虹矢阵", "sleek dark slate board where luminous cyan and amber arrows streak smoothly outward", "electric rim-lit glow"),
                _scene("pastel_clay_arrows", "黏土积木箭阵", "soft rounded clay puzzle frame holding chunky smiling directional arrow tiles", "cheerful even tabletop light"),
                _scene("wooden_maze_tray", "原木滑道解谜", "refined pale birch box tray guiding crisp painted arrows along clean exit grooves", "warm morning daylight"),
                _scene("sky_island_arrows", "天空浮岛路径", "floating minimal geometric platform with vivid glossy arrows zipping off open edges", "fresh airy sunlit sky"),
                _scene("blueprint_vector_pad", "极简蓝图矢道", "stylish cobalt drafting mat highlighting one glowing golden arrow breaking free", "clean diffused studio light"),
                _scene("coral_arcade_deck", "波普街机箭头", "punchy solid-color pop-art board radiating dynamic speed streaks behind exiting arrows", "high-energy crisp lighting"),
                _scene("jade_courtyard_grid", "青玉庭院石阵", "calm sculpted cream stone grid adorned with glossy emerald and vermilion arrow tiles", "gentle angled golden sun"),
                _scene("frosted_glass_board", "磨砂玻璃矢局", "layered translucent frosted-glass tiles casting crisp colorful shadows as arrows glide", "cool crisp modern daylight"),
            ],
            "value_pillars": [
                _pillar("tap_to_unblock", "找准顺序一键飞出", "用流光尾迹表现疏通箭阵的畅快", "instant_thrill", "light_challenge"),
                _pillar("clean_logic", "极简规则一眼就懂", "鲜明方向与配色降低理解门槛", "curiosity", "fresh_drop"),
                _pillar("satisfying_clear", "逐一清空强迫症福音", "营造整洁清屏的治愈感", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["arrow puzzle", "tap away", "direction escape", "clear grid"],
            "safety_notes": ["常规模式排除现金/网赚文案；排除自然生活摄影风格"],
        },
        "cake_merge": {
            "category_id": "cake_merge",
            "display_name": "合成",
            "family": "game",
            "monetization_mode": "regular",
            "description": "默认以蛋糕与甜点合并为核心的休闲合成游戏，突出焦糖琥珀烘焙质感与升级惊喜。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "clay_paper", "watercolor_storybook", "japanese_cel"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#B45309",
            "cta_palette": ["#B45309", "#9A3412", "#BE185D", "#78350F", "#B91C1C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "slide and merge two matching glossy cake or pastry slices into a bigger decadent tiered dessert on a clean bakery counter",
                "forbidden_visuals": ["natural photo clutter", "cash payout claims", "savory fast food or unrelated items"],
                "ui_focus": "default cake/dessert merge chain, caramel glaze shine, sparkling golden upgrade burst",
            },
            "forbidden_terms": ["win real money", "cash out", "diet cure"],
            "scenes": [
                _scene("parisian_patisserie_counter", "法式甜品展示台", "warm marble patisserie counter glowing with merging cream puffs and caramel layer cakes", "soft golden morning bakery light"),
                _scene("caramel_oven_board", "焦糖烘焙烤盘", "clean amber ceramic baking tray where glossy tarts merge into a crowned tiered cake", "warm cozy golden rim light"),
                _scene("strawberry_tea_stand", "草莓下午茶架", "tiered porcelain dessert stand shimmering as twin berry cupcakes fuse into a frosted cake", "airy bright sunlit afternoon"),
                _scene("clay_bakery_diorama", "黏土微缩蛋糕屋", "tactile handcrafted miniature bakery tabletop brimming with plump frosting cake tiles", "cheerful diffused studio light"),
                _scene("honeycomb_dessert_tray", "蜂蜜釉面棋盘", "warm honey-glazed hexagonal board glowing with glossy mousse and choux merge sparkles", "warm luminous golden light"),
                _scene("matcha_cafe_plate", "抹茶慕斯圆盘", "stylish ivory plate with delicate cream swirl merging glossy matcha and caramel cakes", "soft calm diffused daylight"),
                _scene("festival_cake_showcase", "庆典糖霜舞台", "cheerful awning-lit cake showcase bursting with gold confetti around a towering tiered cake", "bright joyful warm spotlights"),
                _scene("midnight_cocoa_bar", "可可暗金甜品吧", "rich matte espresso counter highlighting luminous amber caramel drizzle and glowing cake merge", "warm moody gold accent light"),
                _scene("watercolor_bake_journal", "水彩甜点菜单盘", "whimsical hand-painted patisserie plate with radiant merged fruit tarts and icing sparkles", "soft luminous daylight wash"),
            ],
            "value_pillars": [
                _pillar("dessert_merge_joy", "两两合并升级大蛋糕", "默认聚焦蛋糕甜点合成链，强化升级光效", "instant_thrill", "fresh_drop"),
                _pillar("warm_caramel_appeal", "焦糖琥珀治愈食欲", "温润釉面与糖霜高光带来愉悦感", "calm_ritual", "curiosity"),
                _pillar("cozy_combo", "连锁合成越堆越大", "轻量策略与满满成就感", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["cake merge", "dessert merge", "pastry puzzle", "slide and merge"],
            "safety_notes": ["默认主题聚焦蛋糕/甜点合成（品牌色 #B45309 焦糖琥珀）；排除自然生活摄影"],
        },
        "bus_queue": {
            "category_id": "bus_queue",
            "display_name": "巴士排队",
            "family": "game",
            "monetization_mode": "regular",
            "description": "彩色巴士疏导停车与同色乘客有序上车排队益智游戏。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "clay_paper", "american_pop", "modern_flat"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#1D4ED8",
            "cta_palette": ["#1D4ED8", "#0F766E", "#B45309", "#BE123C", "#1E40AF"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "guide colorful chunky buses out of an organized lot to pick up matching colored waiting passenger queues",
                "forbidden_visuals": ["realistic traffic crash", "angry road rage", "real transit logos"],
                "ui_focus": "vivid color-matched bus and passenger queue, clear open exit lane",
            },
            "forbidden_terms": ["real crash", "road rage", "win real money"],
            "scenes": [
                _scene("sunny_city_terminal", "阳光彩色总站", "bright isometric city station with vivid coral, teal, and yellow mini buses lining up neatly", "crisp cheerful morning sun"),
                _scene("coastal_boardwalk_stop", "海岸步道站台", "breezy painted seaside bus stop where turquoise buses glide past cheerful color queues", "bright airy ocean daylight"),
                _scene("pastel_clay_depot", "黏土微缩车场", "tactile sculpted toy parking plaza holding chunky rounded buses clearing a neat exit lane", "soft even tabletop studio light"),
                _scene("autumn_park_loop", "秋意公园环岛", "warm golden-leaved plaza framing crisp painted buses sorting waiting passenger groups", "warm late-afternoon sunshine"),
                _scene("airport_shuttle_bay", "航站楼接驳湾", "clean modern shuttle loop guiding matching colored buses cleanly out to loading bays", "bright neutral daylight"),
                _scene("theme_park_gate", "乐园入口候车区", "cheerful festive plaza awning framing vivid rounded tour buses picking up neat lines", "joyful sunlit daylight"),
                _scene("hillside_campus_stop", "校园林荫车站", "tidy brick-accent lane with bright blue and amber buses gliding cleanly into position", "soft morning sunlight"),
                _scene("harbor_ferry_plaza", "港湾渡口广场", "painted stone harbor drop-off yard with crisp lane arrows guiding colorful shuttle vans", "crisp blue-sky coastal light"),
                _scene("night_neon_depot", "霓虹夜间发车场", "clean glowing midnight transit lot where bright headlight beams highlight the open lane", "vibrant cyan and amber dusk glow"),
            ],
            "value_pillars": [
                _pillar("unblock_traffic", "看准出口一键疏导", "高亮可出车道与爽快放行瞬间", "instant_thrill", "light_challenge"),
                _pillar("color_match_queue", "同色乘客秒速登车", "清晰的色彩对应关系一看即懂", "curiosity", "fresh_drop"),
                _pillar("tidy_parking_order", "从拥堵到井然有序", "满足整理强迫症的治愈反馈", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["bus queue", "parking jam", "color sort bus", "traffic puzzle"],
            "safety_notes": ["避免真实交通事故或拥堵焦虑感，保持明快玩具微缩质感；排除自然生活摄影"],
        },
        "ring_untangle": {
            "category_id": "ring_untangle",
            "display_name": "解环",
            "family": "game",
            "monetization_mode": "regular",
            "description": "旋转解扣金属与琉璃圆环的空间逻辑解谜游戏。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "modern_flat", "japanese_cel", "clay_paper"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#6D28D9",
            "cta_palette": ["#6D28D9", "#0E7490", "#1D4ED8", "#B45309", "#0F766E"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "rotate gleaming notched rings cleanly past gaps until every colorful interlocking ring pops free",
                "forbidden_visuals": ["broken bent scrap metal", "messy dark clutter", "cash payout banners"],
                "ui_focus": "crisp glossy interlocking C-rings, clear open notch gap, joyful release sparkle",
            },
            "forbidden_terms": ["win real money", "cash out", "guaranteed payout"],
            "scenes": [
                _scene("velvet_puzzle_box", "丝绒解谜底座", "clean slate plinth holding gleaming enameled indigo and coral notched rings mid unlock", "crisp angled studio rim light"),
                _scene("marble_gallery_plinth", "白大理石陈列台", "bright sculpted stone pedestal displaying smooth iridescent rings separating cleanly", "clean bright museum daylight"),
                _scene("wooden_atelier_jig", "木艺巧解台面", "warm birch puzzle tray with smooth painted lacquered rings rotating smoothly free", "soft golden workshop light"),
                _scene("frosted_glass_rings", "磨砂琉璃环阵", "airy translucent frosted surface illuminating glowing cyan and amber notched loops", "cool luminous studio key light"),
                _scene("midnight_halo_stage", "午夜光环舞台", "sleek deep navy backdrop bursting with crisp neon sparks as interlocking rings unhook", "vivid cyan-magenta rim glow"),
                _scene("ceramic_craft_tray", "陶釉手作盘", "calm cream ceramic tray holding plump pastel clay rings popping apart cleanly", "bright softbox daylight"),
                _scene("botanical_stone_slab", "庭院清风石盘", "serene sunlit limestone tile framing glossy jade and gold rings gliding out of notches", "warm dappled afternoon sun"),
                _scene("clockwork_brass_desk", "黄铜机巧桌", "tidy stylized brass-accent workbench featuring precision beveled rings releasing smoothly", "warm focused spotlight"),
                _scene("pop_color_pedestal", "撞色波普展台", "clean solid cobalt stage making bright tangerine and mint rings pop with crisp arcs", "punchy even commercial light"),
            ],
            "value_pillars": [
                _pillar("aha_unlock", "旋转对缺口瞬间解开", "抓住圆环脱扣飞出的解压高光", "instant_thrill", "curiosity"),
                _pillar("spatial_clarity", "干净精致空间结构", "高对比材质区分每一道环扣", "light_challenge", "fresh_drop"),
                _pillar("zen_tinkering", "慢下来享受巧思乐趣", "传递安静专注的解压手感", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["untangle rings", "rotate rings", "unlock puzzle", "interlocking loop"],
            "safety_notes": ["常规模式排除现金/网赚文案；排除自然生活摄影"],
        },
        "room_sort": {
            "category_id": "room_sort",
            "display_name": "整理排序",
            "family": "game",
            "monetization_mode": "regular",
            "description": "温馨房间物品分类归位与收纳整理治愈益智游戏。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "clay_paper", "watercolor_storybook", "japanese_cel"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#0F766E",
            "cta_palette": ["#0F766E", "#B45309", "#1D4ED8", "#9D174D", "#047857"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "sort cozy everyday miniature objects cleanly by shape or color into matching compartments inside a tidy room nook",
                "forbidden_visuals": ["gross messy trash", "realistic photo clutter", "cash payout claims"],
                "ui_focus": "crisp compartment grid, sparkling neatly placed final item",
            },
            "forbidden_terms": ["win real money", "cash out", "gross hoard"],
            "scenes": [
                _scene("cozy_vanity_drawer", "奶油梳妆分格", "warm pastel vanity tray filled with neatly aligned miniature brushes, jars, and ribbons", "soft warm morning daylight"),
                _scene("sunlit_kitchen_pantry", "阳光厨房储物柜", "tidy stylized pantry cupboard organizing glass spice jars and pastel tins in crisp rows", "bright golden kitchen light"),
                _scene("pastel_bookshelf_nook", "彩色书架整理角", "charming wooden bookshelf with color-graded books, mini plants, and cute ceramic figurines", "airy cozy afternoon daylight"),
                _scene("craft_desk_organizer", "手作桌面收纳格", "clean overhead craft table sorting colorful spools, pencils, stickers, and clay buttons", "even bright studio light"),
                _scene("wardrobe_fold_cubes", "折叠衣橱方格", "warm oak closet cubes displaying crisply folded sweaters, hats, and color-coded baskets", "soft warm bedroom sun"),
                _scene("bakery_display_rack", "甜品店整理架", "tidy pastel counter arranging miniature jars, tea tins, and cake boxes neatly by size", "cheerful sunlit cafe glow"),
                _scene("travel_suitcase_pack", "旅行箱完美装箱", "open pastel suitcase packed snugly with tidy folded outfits, camera, and travel bottles", "fresh bright holiday daylight"),
                _scene("bathroom_spa_caddy", "洗漱台治愈收纳", "clean mint tiled nook aligning smooth soap bottles, rolled towels, and glass tumblers", "crisp airy spa daylight"),
                _scene("art_studio_palette_box", "画室颜料归位盒", "charming watercolor studio box organizing vibrant pigment pans, brushes, and paper clips", "gentle soft window illumination"),
            ],
            "value_pillars": [
                _pillar("perfect_fit", "严丝合缝强迫症治愈", "强调物品咔哒归位的满足感", "calm_ritual", "instant_thrill"),
                _pillar("cozy_mini_world", "精致微缩小世界", "温暖可爱的日常物件激发收藏欲", "fresh_drop", "curiosity"),
                _pillar("tidy_flow", "一眼理清秩序之美", "从待整理到闪亮整洁的爽快", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["room sort", "tidy objects", "cozy organizing", "compartment puzzle"],
            "safety_notes": ["保持温馨可爱、干净无脏乱垃圾元素；排除自然生活摄影"],
        },
        "flight_landing": {
            "category_id": "flight_landing",
            "display_name": "模拟驾驶",
            "family": "game",
            "monetization_mode": "regular",
            "description": "硬核又爽快的模拟飞行、航母着舰、复杂天气进近与驾驶舱降落体验。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["miniature_3d", "japanese_cel", "korean_manhwa", "natural_lifestyle_photo", "american_pop"],
            "excluded_styles": ["retro_pixel"],
            "allowed_styles": list(_ALL_GAME_STYLES),
            "brand_cta_hex": "#0F5FA8",
            "cta_palette": ["#0F5FA8", "#0369A1", "#1E40AF", "#0F766E", "#1E3A8A"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "pilot a crisp commercial jet or carrier aircraft on a dramatic stabilized approach toward a glowing runway, carrier deck, or mountain strip",
                "forbidden_visuals": ["fiery fatal crash", "smoke disaster debris", "real airline logo trademarks"],
                "ui_focus": "gleaming aircraft silhouette, luminous runway centerline, sleek glass cockpit HUD cues",
            },
            "forbidden_terms": ["fatal crash", "plane disaster", "win real money", "real airline brand"],
            "scenes": [
                _scene("carrier_deck_final", "航母甲板着舰", "sleek swept-wing jet descending steadily toward sunlit ocean aircraft carrier angled deck", "crisp high-contrast maritime daylight"),
                _scene("alpine_runway_approach", "雪山峡谷进近", "modern twin-engine airliner aligned above crisp snow-capped alpine valley runway lights", "clear golden-hour mountain sun"),
                _scene("night_cockpit_hud", "夜间驾驶舱进近", "clean glass cockpit perspective framing glowing emerald and amber runway centerline ahead", "dramatic deep indigo night instrument glow"),
                _scene("coastal_sunset_touchdown", "海岸日落接地", "silver jet flaring gracefully above seaside tarmac bathed in glowing amber ocean horizon", "rich molten sunset rim light"),
                _scene("storm_break_beacon", "穿云破雾寻灯", "determined aircraft emerging from sculpted slate clouds toward dazzling runway approach lights", "cinematic cool storm-blue and warm beacon"),
                _scene("tropical_atoll_strip", "珊瑚环礁跑道", "vivid turquoise island airstrip framed cleanly beneath descending crisp white-and-blue plane", "bright vivid tropical daylight"),
                _scene("desert_canyon_pass", "赤岩峡谷低飞", "sleek jet lining up past warm terracotta mesa ridges toward a crisp sunlit desert runway", "crisp clear late-afternoon sun"),
                _scene("foggy_harbor_glide", "雾港海岸下滑", "refined seaplane-bay coastal approach with crisp warm tower beacons piercing soft morning mist", "gentle luminous dawn fog"),
                _scene("rooftop_sky_carrier", "高空云海甲板", "dynamic stylized jet banking above sunlit sea of clouds toward gleaming sky-platform strip", "bright epic golden-blue sky light"),
                _scene("tarmac_taxi_golden", "晨曦停机坪起飞", "clean angled commercial jet poised on crisp wet runway centerline reflecting dawn sky", "fresh luminous sunrise reflection"),
            ],
            "value_pillars": [
                _pillar("precision_touchdown", "精准接地瞬间燃爆", "航母着舰、峡谷跑道与驾驶舱进近带来极强临场感", "instant_thrill", "light_challenge"),
                _pillar("sky_and_cockpit", "云海与仪表双重视角", "丰富的航空天气与跑道光影刺激点击欲", "fresh_drop", "curiosity"),
                _pillar("captain_focus", "掌控节奏平稳降落", "冷静专业的蓝色调传达可靠飞行感", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["flight landing", "carrier deck", "cockpit approach", "runway simulator"],
            "safety_notes": ["严禁出现坠机爆炸或真实航司商标；品牌主色锁定 #0F5FA8 航空蓝"],
        },
        "coloring": {
            "category_id": "coloring",
            "display_name": "填色",
            "family": "game",
            "monetization_mode": "regular",
            "description": "治愈系数字与自由填色解压游戏，轻点铺色焕亮线稿艺术。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["watercolor_storybook", "japanese_cel", "clay_paper", "modern_flat"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#BE185D",
            "cta_palette": ["#BE185D", "#0F766E", "#6D28D9", "#B45309", "#1D4ED8"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "bloom vibrant watercolor or solid pigment cleanly inside crisp botanical or whimsical line-art regions",
                "forbidden_visuals": ["natural photo clutter", "messy scribbled chaos", "cash payout banners"],
                "ui_focus": "half-inked half-blooming illustration, clean color swatch dots, delicate brush nib",
            },
            "forbidden_terms": ["win real money", "cash out", "daily payout"],
            "scenes": [
                _scene("botanical_bloom_page", "花朵线稿绽放", "crisp white line-art peony blooming halfway into radiant coral and teal watercolor washes", "bright airy daylight"),
                _scene("sunlit_studio_easel", "阳光画室桌面", "clean wooden desk holding half-colored storybook cottage beside jewel paint pans", "soft warm morning window light"),
                _scene("stained_glass_mandala", "彩窗曼陀罗填充", "symmetrical crisp mandala segments lighting up smoothly in sapphire, amber, and jade", "luminous radiant backlight"),
                _scene("cozy_cat_sketchbook", "萌宠线稿上色", "charming rounded cat line drawing glowing cleanly as pastel peach and mint paint fills in", "cheerful softbox studio light"),
                _scene("butterfly_garden_wash", "蝶舞花园渐染", "airy botanical meadow line-art shifting smoothly from crisp ink to glowing rainbow hues", "warm sparkling spring sun"),
                _scene("ceramic_tile_mosaic", "釉彩瓷砖涂绘", "clean geometric Mediterranean tile pattern filling softly with cobalt, saffron, and turquoise", "bright crisp afternoon light"),
                _scene("paper_cut_forest", "纸艺森林上色", "layered crisp white paper trees transforming smoothly into vibrant emerald and gold tones", "gentle diffused daylight"),
                _scene("seaside_lighthouse_ink", "灯塔明信片渐彩", "crisp inked coastal lighthouse bursting gently with azure sky and coral sunset washes", "fresh sunlit coastal glow"),
                _scene("starry_owl_storybook", "星空猫头鹰绘本", "whimsical midnight owl line-art softly filling with luminous indigo, gold, and lilac hues", "calm glowing dusk light"),
            ],
            "value_pillars": [
                _pillar("tap_to_bloom", "一点晕开治愈彩画", "线稿半成品到绚丽满彩的反差极吸睛", "calm_ritual", "instant_thrill"),
                _pillar("fresh_art_daily", "每日上新精致图稿", "花卉、萌宠、几何多样主题常看常新", "fresh_drop", "curiosity"),
                _pillar("mindful_focus", "沉浸涂色放空大脑", "轻松无压力的慢节奏体验", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["color by number", "coloring book", "relaxing art", "paint bloom"],
            "safety_notes": ["排除自然生活摄影；保持清爽精致线稿到彩绘的渐变视觉"],
        },
        "parkour_runner": {
            "category_id": "parkour_runner",
            "display_name": "跑酷",
            "family": "game",
            "monetization_mode": "regular",
            "description": "明快节奏的滑跃闪避与加速收集跑酷动作游戏。",
            "is_game": True,
            "allow_reward_copy": False,
            "allow_cash_emoji": False,
            "default_styles": ["american_pop", "japanese_cel", "miniature_3d", "neon_arcade"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#C2410C",
            "cta_palette": ["#C2410C", "#1D4ED8", "#0F766E", "#6D28D9", "#BE123C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "dash, vault, and leap playfully along a colorful three-lane stylized course dodging crisp barriers and collecting sparkling stars",
                "forbidden_visuals": ["violent injuries", "blood or harsh traffic crash", "photorealistic street clutter"],
                "ui_focus": "dynamic forward motion lines, bright obstacle silhouettes, gleaming boost pad",
            },
            "forbidden_terms": ["blood", "injury", "win real money", "cash out"],
            "scenes": [
                _scene("rooftop_sunrise_dash", "晨光屋顶疾驰", "bright stylized pastel city rooftops with vivid boost pad and curved star trail ahead", "fresh crisp sunrise rim light"),
                _scene("neon_metro_track", "霓虹轨道冲刺", "sleek electric cyan and magenta elevated track framing crisp floating jump gates", "vibrant synthwave glow"),
                _scene("beach_boardwalk_sprint", "海岸木栈冲刺", "sunny coastal wooden pier dotted with colorful beach hoops and sparkling golden rings", "bright vivid ocean daylight"),
                _scene("canyon_rail_glide", "赤峡滑轨飞跃", "stylized warm canyon bridge track bursting with motion arcs across sunlit mesas", "golden late-afternoon sun"),
                _scene("cherry_bridge_leap", "樱桥轻功跃动", "vibrant vermilion footbridge showered in pink petals over bright turquoise stream", "luminous airy spring light"),
                _scene("candy_coaster_lane", "糖果云轨飞奔", "glossy pastel curved sky track lined with cheerful jelly arches and speed chevrons", "joyful bright studio sky"),
                _scene("desert_dune_boost", "沙丘滑板加速", "smooth sculpted golden dune ramp launching dynamic glowing speed ribbons", "warm bright sunlit haze"),
                _scene("forest_log_vault", "林间木桩跳跃", "clean sunlit mossy log track framed by glowing emerald firefly boost rings", "golden dappled canopy beams"),
                _scene("sky_arena_platforms", "浮空赛道闪跃", "crisp white-and-cobalt floating geometric platforms lined with punchy orange jump pads", "bright high-altitude daylight"),
            ],
            "value_pillars": [
                _pillar("speed_rush", "加速闪避超带感", "动感透视线条与起跳弧线引爆肾上腺素", "instant_thrill", "light_challenge"),
                _pillar("vibrant_tracks", "多元赛道常跑常新", "屋顶、海岸、霓虹轨道切换鲜明", "fresh_drop", "curiosity"),
                _pillar("one_hand_flow", "单手滑屏轻松上手", "干净轨道层次一眼读懂玩法", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_GAME_CTA),
            "reference_keywords": ["endless runner", "parkour dash", "speed boost", "lane dodge"],
            "safety_notes": ["避免危险摔伤或写实冲突画面；排除自然生活摄影"],
        },
        # -------------------- 游戏（网赚 / 奖励） --------------------
        "match3_reward": {
            "category_id": "match3_reward",
            "display_name": "消除（网赚）",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "融合经典三消爽感与金币、礼盒、任务奖励进度反馈的激励向消除游戏。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "clay_paper", "american_pop", "japanese_cel"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#B45309",
            "cta_palette": ["#B45309", "#BE123C", "#0F766E", "#6D28D9", "#9A3412"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "match glossy faceted tiles on one crisp board while triggering a golden reward chest, bonus star wheel, or coin burst cue",
                "forbidden_visuals": ["guaranteed cash payout amounts", "fake bank app screenshots", "natural lifestyle photo clutter"],
                "ui_focus": "vivid matched trio + unmistakable golden reward prop without fabricated payout promises",
            },
            "forbidden_terms": _reward_forbidden_terms(),
            "scenes": [
                _scene("golden_chest_match", "宝箱连消舞台", "bright jewel match-3 board unlocking a gleaming golden treasure chest overflowing with sparkles", "warm celebratory sunlit gold light"),
                _scene("clover_wheel_board", "幸运转盘消消", "crisp emerald puzzle frame beside a spinning glossy bonus wheel and glowing matched gems", "bright cheerful daylight"),
                _scene("gift_ribbon_cascade", "礼盒彩带爆破", "festive rounded tile board popping bright berry tiles toward a shimmering red gift box", "luminous crisp studio lighting"),
                _scene("piggy_bonus_tray", "金猪存钱消盘", "tactile pastel tile tray linking a sparkling combo match to a glossy golden piggy icon", "warm joyful tabletop light"),
                _scene("amber_vault_glow", "琥珀奖励阵", "sleek deep indigo frame where radiant amber tiles burst into celebratory star coins", "vivid gold and cyan rim light"),
                _scene("scratch_spark_grid", "刮彩星辉消局", "bold pop-art match board pairing glossy matched trio with shiny golden ticket emblem", "punchy bright commercial light"),
                _scene("pet_sort_bonus", "萌宠整理礼盘", "charming pastel sculpted board grouping matching cute emblems beside glowing bonus stars", "soft airy sunlit glow"),
                _scene("orchard_prize_board", "果园丰收礼台", "bright sunlit orchard board bursting juicy fruit tiles toward a radiant gold prize ribbon", "warm golden afternoon light"),
                _scene("neon_jackpot_arc", "霓虹能量连爆", "sleek arcade frame bursting electric magenta matched tiles into bright golden bonus arcs", "vivid neon rim lighting"),
            ],
            "value_pillars": [
                _pillar("combo_with_reward", "消除连击解锁礼盒", "将真实三消操作与奖励道具反馈紧密结合", "reward_hook", "instant_thrill"),
                _pillar("honest_incentive", "任务进度清晰可见", "合法使用金币/礼盒 Emoji 与奖励语义，不虚构金额", "curiosity", "fresh_drop"),
                _pillar("fun_first_loop", "既好玩又有惊喜", "先保住高辨识度棋盘爽感再呈现激励", "light_challenge", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["match 3 rewards", "tile bonus", "treasure chest", "lucky spin"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，保持游戏化奖励质感"]),
        },
        "block_puzzle_reward": {
            "category_id": "block_puzzle_reward",
            "display_name": "方块拼图（网赚）",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "木质与宝石积木填行消除游戏，叠加宝箱、幸运转盘与金币任务激励反馈。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "clay_paper", "american_pop", "modern_flat"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#9A3412",
            "cta_palette": ["#9A3412", "#B45309", "#166534", "#1E40AF", "#BE123C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "snap geometric blocks to clear a glowing full line and charge a golden treasure chest or reward meter cue",
                "forbidden_visuals": ["guaranteed cash payout amounts", "fake bank screenshots", "natural lifestyle photo clutter"],
                "ui_focus": "single crisp block grid + golden row-clear streak feeding a reward prop",
            },
            "forbidden_terms": _reward_forbidden_terms(),
            "scenes": [
                _scene("walnut_chest_clear", "木盘清行开箱", "warm sculpted oak block board bursting a glowing full row beside a gleaming treasure chest", "warm crisp studio key light"),
                _scene("gold_block_cascade", "流金方块连消", "deep teal mat illuminating chunky amber and emerald blocks unlocking floating gold sparkles", "vivid gold-teal rim glow"),
                _scene("lucky_wheel_workshop", "幸运转盘积木台", "cheerful miniature workshop pairing crisp wooden puzzle grid with glossy bonus prize wheel", "bright warm daylight"),
                _scene("piggy_snap_table", "金猪礼赏棋盘", "clean pastel tray snapping beveled cubes into a full glowing bar beside a cute golden piggy", "soft even tabletop light"),
                _scene("gift_row_sweep", "礼盒扫光满行", "vivid pop-art square grid sweeping a radiant horizontal beam toward a satin gift box", "punchy vibrant commercial light"),
                _scene("emerald_vault_grid", "翡翠礼库拼盘", "refined matte jade board featuring crisp ruby and gold geometric tiles glowing brightly", "crisp angled warm key light"),
                _scene("arcade_bonus_streak", "霓虹街机积木奖", "sleek midnight grid pulsing electric gold line-clear waves into a glowing reward emblem", "electric neon rim glow"),
                _scene("honey_wood_scratch", "蜜木刮卡惊喜", "warm honey-grain board holding smooth block shapes beside a shiny golden scratch card prop", "gentle sunny studio light"),
                _scene("clay_trophy_plinth", "黏土奖杯积木台", "tactile rounded clay square board crowning a cleared row with sparkling golden stars", "cheerful bright softbox light"),
            ],
            "value_pillars": [
                _pillar("clear_row_bonus", "整行清除触发奖励", "木块卡位清行直接连接礼盒/转盘反馈", "reward_hook", "instant_thrill"),
                _pillar("tactile_craft", "精致木质宝石质感", "清晰棋盘网格与高对比配色", "fresh_drop", "curiosity"),
                _pillar("steady_challenge", "轻松烧脑每日惊喜", "不夸大收益，强调任务进度", "light_challenge", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["block puzzle rewards", "wood block bonus", "prize chest", "line clear reward"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，严守单盘面与奖励真实性边界"]),
        },
        "water_sort_reward": {
            "category_id": "water_sort_reward",
            "display_name": "水排序（网赚）",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "彩色液体试管归类益智游戏，融合任务进度礼盒、金币与抽奖激励反馈。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "japanese_cel", "clay_paper", "american_pop"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#0F766E",
            "cta_palette": ["#0F766E", "#B45309", "#1D4ED8", "#BE123C", "#6D28D9"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "pour luminous colored liquids into matching crisp glass tubes to sparkle-fill a golden bonus chest or spinning prize wheel",
                "forbidden_visuals": ["guaranteed cash amounts", "fake bank payout screens", "natural photo clutter"],
                "ui_focus": "single tilted tube stream, completed solid-color glow, golden reward prop",
            },
            "forbidden_terms": _reward_forbidden_terms(),
            "scenes": [
                _scene("elixir_chest_pour", "满管亮光开宝箱", "sleek glass tube pouring radiant turquoise liquid as a golden bonus chest pops with sparkles", "crisp sunlit studio rim light"),
                _scene("lucky_wheel_vials", "彩液转盘工坊", "bright clean rack holding jewel-toned layered tubes beside a cheerful glossy prize wheel", "airy balanced daylight"),
                _scene("golden_cork_reward", "金塞满管庆典", "glossy pastel vials sealing cleanly with golden corks amid shimmering coin bursts", "warm joyful tabletop glow"),
                _scene("piggy_potion_tray", "金猪彩液托盘", "tactile sculpted ceramic tray linking crisp matched tubes to a gleaming golden piggy icon", "bright even softbox light"),
                _scene("midnight_neon_flasks", "星夜霓虹液瓶", "deep navy plinth lighting up glowing cyan and amber pouring streams beside a reward badge", "vivid neon rim lighting"),
                _scene("gift_ribbon_rack", "礼盒彩管展架", "clean sculpted white rack with pouring berry stream next to an opening golden gift box", "bright joyful commercial light"),
                _scene("jade_courtyard_bonus", "玉庭花露礼盘", "serene bright stone stand featuring crisp pouring jade liquid and subtle golden star sparkles", "warm golden morning light"),
                _scene("arcade_pop_tubes", "波普弹跳液管", "bold solid-color backdrop amplifying crisp pouring arcs and shiny prize ribbon accents", "punchy vivid studio light"),
                _scene("crystal_scratch_bar", "水晶刮卡液台", "frosted glass counter holding gleaming filled tubes paired with a sparkling golden ticket", "crisp cool-warm key light"),
            ],
            "value_pillars": [
                _pillar("fill_and_unlock", "归满一管解锁礼盒", "用满管金塞闪光衔接奖励激励", "reward_hook", "instant_thrill"),
                _pillar("soothing_pour", "丝滑倾倒轻松解压", "治愈液流与明亮配色保留核心乐趣", "calm_ritual", "fresh_drop"),
                _pillar("clear_progress", "关卡进度直观透明", "呈现真实奖励道具，不虚构金额", "curiosity", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["water sort rewards", "color tubes bonus", "prize wheel", "liquid puzzle"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，保持玻璃液体高通透与明确奖励道具"]),
        },
        "mahjong_reward": {
            "category_id": "mahjong_reward",
            "display_name": "麻将（网赚）",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "经典大字麻将配对消除游戏，结合礼盒、转盘与金币任务激励体验。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "japanese_cel", "clay_paper", "watercolor_storybook"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#166534",
            "cta_palette": ["#166534", "#B45309", "#9A3412", "#0F766E", "#BE123C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "pair bold engraved ivory-and-jade mahjong tiles cleanly to reveal sparkling golden reward chests or bonus coins",
                "forbidden_visuals": ["guaranteed cash amounts", "fake bank transfer screenshots", "natural photo clutter"],
                "ui_focus": "large legible matching tile pair + crisp celebratory golden reward cue",
            },
            "forbidden_terms": _reward_forbidden_terms(["guaranteed jackpot"]),
            "scenes": [
                _scene("jade_chest_pair", "翡翠牌对开宝箱", "emerald felt board highlighting matched ivory tiles unlocking a radiant gilded chest", "warm crisp studio lighting"),
                _scene("golden_fan_wheel", "金扇转盘牌桌", "stylish teal tabletop framed by golden folding-fan wheel and glowing matched tile pairs", "warm celebratory daylight"),
                _scene("lantern_gift_parlor", "灯笼茶室礼盒", "cozy glowing pavilion table displaying crisp jade tile rows beside an opening red-gold gift", "rich amber evening lantern light"),
                _scene("bamboo_piggy_match", "竹案金猪好礼", "calm carved bamboo mat pairing chunky crisp tiles with a gleaming golden piggy emblem", "fresh morning sunlit glow"),
                _scene("blossom_bonus_tray", "春樱锦盒配对", "bright cherry-blossom edged tray sparkling as twin tiles burst toward a shiny star ribbon", "gentle warm spring daylight"),
                _scene("celadon_prize_board", "青瓷釉盘连对", "refined celadon board featuring crisp engraved pairs feeding glowing golden coin arcs", "even bright studio light"),
                _scene("clay_fortune_table", "黏土招福茶桌", "tactile handcrafted miniature table pairing plump glossy mahjong tiles beside prize box", "cheerful softbox key light"),
                _scene("autumn_scroll_bonus", "秋枫卷轴奖励", "warm crimson maple border framing clean ivory tile rows and shiny golden ticket cue", "golden late-autumn sunlight"),
                _scene("minimal_slate_reward", "素雅护眼奖励盘", "calm slate-teal felt emphasizing giant legible matching pair and crisp gold reward seal", "clean bright diffused daylight"),
            ],
            "value_pillars": [
                _pillar("pair_to_unlock", "成对消除领好礼", "把清晰大字牌配对与礼盒转盘奖励直连", "reward_hook", "instant_thrill"),
                _pillar("eye_friendly_tiles", "大字清晰护眼舒心", "温润玉质牌面提升点击亲和力", "calm_ritual", "fresh_drop"),
                _pillar("transparent_rewards", "激励反馈真实克制", "允许合理金币/礼盒 Emoji，不虚构收益数字", "curiosity", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["mahjong rewards", "tile match bonus", "gift chest", "jade tiles"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，保持大字可读性与正向奖励表达"]),
        },
        "solitaire_reward": {
            "category_id": "solitaire_reward",
            "display_name": "纸牌（网赚）",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "经典克朗代克接龙游戏，叠加礼盒、转盘与任务金币激励回馈。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "modern_flat", "japanese_cel", "american_pop"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#166534",
            "cta_palette": ["#166534", "#B45309", "#1E40AF", "#991B1B", "#0F766E"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "cascade crisp classic playing cards cleanly onto ace stacks to pop open golden reward chests or bonus wheels",
                "forbidden_visuals": ["guaranteed cash payout amounts", "fake bank screenshots", "natural photo clutter"],
                "ui_focus": "crisp fanned playing cards, dynamic golden flip arc, clear reward prop",
            },
            "forbidden_terms": _reward_forbidden_terms(["guaranteed win payout"]),
            "scenes": [
                _scene("emerald_chest_deal", "祖母绿开箱接龙", "crisp emerald felt table launching a golden flipped card arc toward an open treasure chest", "bright balanced table lighting"),
                _scene("lucky_wheel_felt", "幸运转盘牌桌", "royal-teal felt card mat framed by crisp fanned suit stacks and a glossy reward wheel", "warm joyful spotlight"),
                _scene("gift_cascade_victory", "飞牌礼盒狂欢", "clean cobalt table bursting trailing ivory cards into golden ribbons and wrapped gift box", "luminous bright key light"),
                _scene("piggy_classic_oak", "橡木金猪局", "warm walnut card rim framing tidy classic columns beside a shiny golden piggy reward icon", "soft warm afternoon sun"),
                _scene("scratch_card_lounge", "刮卡惊喜牌列", "stylish navy felt showcasing large crisp suit glyphs next to a sparkling golden prize card", "crisp gold-cyan rim light"),
                _scene("sunset_harbor_deck", "落日海湾接龙", "warm stylized sunlit terrace felt displaying gliding aces and gentle sparkling gold dust", "golden dusk window glow"),
                _scene("pop_red_felt_bonus", "波普红金飞牌", "bold clean burgundy mat contrasting razor-sharp white cards and shining golden bonus coins", "punchy vibrant studio light"),
                _scene("paper_craft_reward", "纸艺层次礼盘", "layered sage cardstock columns casting crisp shadows beside a bright golden ticket seal", "clean diffused studio light"),
                _scene("minimal_ace_glory", "极简大字奖励局", "calm slate-green felt focusing on clean rising ace stack and gleaming ribbon star burst", "airy even daylight"),
            ],
            "value_pillars": [
                _pillar("deal_and_reward", "接龙收牌解锁礼盒", "经典飞牌快感衔接金币与转盘激励", "reward_hook", "instant_thrill"),
                _pillar("crisp_classic_feel", "大花色清晰顺手", "干净绒面桌面一眼识别规则", "calm_ritual", "fresh_drop"),
                _pillar("honest_task_loop", "任务进度透明激励", "不虚构提现到账金额", "curiosity", "light_challenge"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["solitaire rewards", "klondike bonus", "prize wheel", "card cascade"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，严守单桌清晰构图与真实激励边界"]),
        },
        "arrow_puzzle_reward": {
            "category_id": "arrow_puzzle_reward",
            "display_name": "箭头（网赚）",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "点击疏通方向箭头的爽快解谜游戏，结合礼盒、转盘与任务金币激励。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "american_pop", "modern_flat", "clay_paper"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#1D4ED8",
            "cta_palette": ["#1D4ED8", "#B45309", "#0F766E", "#6D28D9", "#BE123C"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "slide bold colorful directional arrows cleanly free along open paths to burst golden treasure chests or reward reels",
                "forbidden_visuals": ["guaranteed cash payout amounts", "fake bank screenshots", "natural photo clutter"],
                "ui_focus": "bold interlocking directional arrows + radiant exit trail feeding golden reward prop",
            },
            "forbidden_terms": _reward_forbidden_terms(),
            "scenes": [
                _scene("ivory_chest_escape", "象牙棋盘领宝箱", "clean ivory puzzle board launching a glowing teal arrow straight toward an open gold chest", "bright crisp studio key light"),
                _scene("neon_wheel_trail", "霓虹矢道幸运轮", "sleek slate frame guiding radiant golden arrow arcs around a luminous bonus wheel", "electric cyan and gold glow"),
                _scene("gift_exit_corridor", "礼盒通道清屏", "bright sculpted tray clearing bright coral arrows along crisp lanes into a sparkling gift box", "cheerful even daylight"),
                _scene("piggy_slide_grid", "金猪滑道箭阵", "playful pastel clay board shooting rounded arrows outward beside a shiny golden piggy icon", "soft joyful studio light"),
                _scene("cobalt_ticket_burst", "钴蓝金券矢局", "punchy solid cobalt platform shooting crisp speed streaks toward a gleaming golden ticket", "high-energy crisp lighting"),
                _scene("wooden_prize_maze", "原木巧解礼盘", "warm birch tray lining smooth painted arrows toward a sparkling golden star ribbon", "warm morning window light"),
                _scene("jade_courtyard_bonus", "翡翠石阵开礼", "clean cream stone matrix sliding glowing amber arrows free with subtle gold confetti", "warm angled golden sun"),
                _scene("pop_arcade_reels", "波普转轴箭道", "bold geometric pop-art board linking escaping neon arrows to glowing golden bonus reels", "vibrant crisp arcade light"),
                _scene("frosted_star_escape", "琉璃星辉破局", "translucent frosted grid releasing crisp jewel arrows with sparkling coin arc trails", "cool luminous modern daylight"),
            ],
            "value_pillars": [
                _pillar("unblock_and_claim", "清空箭阵解锁惊喜", "疏通方向箭头直接联动礼盒转盘激励", "reward_hook", "instant_thrill"),
                _pillar("crisp_direction", "方向清晰一眼上手", "鲜明彩箭与尾迹凸显爽快解谜", "curiosity", "fresh_drop"),
                _pillar("honest_incentive", "任务进度清晰呈现", "允许合法金币/礼盒 Emoji，不虚构收益", "light_challenge", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["arrow puzzle rewards", "tap away bonus", "prize trail", "direction clear"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，保持方向清晰与正向奖励反馈"]),
        },
        "reward_game_hub": {
            "category_id": "reward_game_hub",
            "display_name": "网赚游戏",
            "family": "finance_reward",
            "monetization_mode": "reward",
            "description": "多玩法休闲任务奖励合集，聚合抽奖转盘、神秘礼盒与小游戏闯关激励反馈。",
            "is_game": True,
            "allow_reward_copy": True,
            "allow_cash_emoji": True,
            "default_styles": ["miniature_3d", "american_pop", "clay_paper", "neon_arcade"],
            "excluded_styles": ["natural_lifestyle_photo"],
            "allowed_styles": list(_ILLUSTRATED_GAME_STYLES),
            "brand_cta_hex": "#B45309",
            "cta_palette": ["#B45309", "#BE123C", "#6D28D9", "#0F766E", "#1D4ED8"],
            "dual_world_mode": "unified",
            "gameplay_contract": {
                "core_action": "present an exciting stylized mini-game reward hub featuring a lucky wheel, mystery gift boxes, and glowing task progression tokens",
                "forbidden_visuals": ["guaranteed cash payout amounts", "fake bank app screenshots", "natural photo clutter"],
                "ui_focus": "crisp central reward prop (wheel, chest, reels, piggy) framed cleanly with game icons",
            },
            "forbidden_terms": _reward_forbidden_terms(),
            "scenes": [
                _scene("lucky_wheel_stage", "幸运转盘主舞台", "gleaming emerald and gold prize wheel centered on a crisp festive pedestal with confetti", "bright warm celebratory spotlight"),
                _scene("mystery_chest_plaza", "神秘宝箱广场", "bright isometric mini-game plaza spotlighting three glowing ribboned chests bursting stars", "cheerful sunlit daylight"),
                _scene("golden_reels_arcade", "黄金转轴街机", "sleek vivid reward reel cabinet pulsing crisp luminous amber and cyan icon lights", "electric arcade rim glow"),
                _scene("piggy_milestone_track", "金猪里程碑赛道", "playful curved pastel task trail winding toward a shiny glossy golden piggy milestone", "airy joyful softbox light"),
                _scene("scratch_ticket_booth", "刮卡惊喜亭", "clean stylized carnival booth showcasing glossy golden scratch-card props and star sparkles", "warm bright festival lighting"),
                _scene("gift_box_cascade", "礼盒瀑布派对", "vibrant cobalt showcase bursting floating wrapped gift boxes and gleaming gold coins", "punchy vibrant commercial light"),
                _scene("dice_adventure_board", "幸运骰子冒险盘", "tactile miniature island game board with oversized glossy dice landing on golden reward star", "bright sunny sky daylight"),
                _scene("star_jar_collection", "星光许愿瓶台", "sleek studio pedestal featuring a crystal jar filling brightly with luminous golden stars", "warm glowing ambient light"),
                _scene("trophy_ribbon_podium", "奖杯任务领奖台", "clean rounded clay podium spotlighting a cheerful glossy trophy and crisp task badge ribbon", "balanced crisp studio light"),
            ],
            "value_pillars": [
                _pillar("daily_reward_props", "转盘礼盒天天有惊喜", "聚焦真实奖励道具视觉钩子", "reward_hook", "fresh_drop"),
                _pillar("play_variety", "多种轻玩法随心挑", "呈现轻松有趣的碎片娱乐氛围", "instant_thrill", "curiosity"),
                _pillar("safe_transparent", "激励真实不夸大", "严禁承诺保底金额或虚构到账截图", "light_challenge", "calm_ritual"),
            ],
            "default_cta_labels": dict(_DEFAULT_REWARD_CTA),
            "reference_keywords": ["reward games", "lucky wheel", "mystery gifts", "daily bonus"],
            "safety_notes": _reward_safety_notes(["排除自然生活摄影，仅使用合法奖励道具视觉反馈"]),
        },
    }


CATEGORY_BLUEPRINTS: dict[str, dict[str, Any]] = _build_category_blueprints()


def wcag_contrast_ratio(hex_bg: str, hex_fg: str = "#FFFFFF") -> float:
    """计算两种 #RRGGBB 颜色之间的 WCAG 对比度。"""

    def _rel_luminance(color: str) -> float:
        cleaned = color.strip().lstrip("#")
        channels = [int(cleaned[i : i + 2], 16) / 255.0 for i in (0, 2, 4)]
        lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]

    l1 = _rel_luminance(hex_bg)
    l2 = _rel_luminance(hex_fg)
    bright, dark = (l1, l2) if l1 >= l2 else (l2, l1)
    return (bright + 0.05) / (dark + 0.05)


def resolve_category_id(raw_name: str) -> str:
    """将旧版中文品类名称或别名解析为规范英文 ``category_id``。"""
    cleaned = raw_name.strip()
    if cleaned in LEGACY_CATEGORY_ALIASES:
        return LEGACY_CATEGORY_ALIASES[cleaned]
    # 尝试去括号变体归一化
    is_reward = bool(_REWARD_SUFFIX_RE.search(cleaned))
    base = _REWARD_SUFFIX_RE.sub("", cleaned).strip()
    if base in LEGACY_CATEGORY_ALIASES:
        base_id = LEGACY_CATEGORY_ALIASES[base]
        if is_reward and not base_id.endswith("_reward"):
            candidate = f"{base_id}_reward"
            if candidate in CATEGORY_BLUEPRINTS:
                return candidate
        return base_id
    # 合成安全英文 slug
    slug = re.sub(r"[^a-z0-9]+", "_", base.lower()).strip("_")
    if not slug or not slug[0].isalpha():
        digest = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
        slug = f"cat_{digest}"
    if is_reward and not slug.endswith("_reward"):
        slug = f"{slug}_reward"
    return slug[:48]


def _build_generic_category_dict(raw_name: str, category_id: str) -> dict[str, Any]:
    """针对合成测试或未知新品类生成合规的最小配置字典（不含阳台回退词）。"""
    is_reward = bool(_REWARD_SUFFIX_RE.search(raw_name)) or category_id.endswith("_reward")
    display_name = raw_name.strip() or category_id
    slug_words = category_id.replace("_", " ")
    scenes = [
        _scene(f"{category_id}_desk_focus", "桌面主视角", f"clean modern studio desk showcasing stylized {slug_words} focal object", "soft natural daylight"),
        _scene(f"{category_id}_plinth_hero", "极简展台", f"minimal rounded stone pedestal framing crisp {slug_words} hero prop", "bright even studio key light"),
        _scene(f"{category_id}_grid_overview", "俯拍阵列", f"tidy overhead flatlay presenting balanced {slug_words} elements in neat order", "shadowless diffused daylight"),
        _scene(f"{category_id}_dusk_accent", "暮色焦点", f"calm deep-slate backdrop illuminating vibrant glowing {slug_words} focal symbol", "warm amber and cool cyan rim light"),
        _scene(f"{category_id}_lounge_corner", "室内角隅", f"tidy contemporary indoor counter featuring crisp stylized {slug_words} display", "warm gentle afternoon sun"),
        _scene(f"{category_id}_arch_window", "窗台晨光", f"clean arched indoor window ledge highlighting crisp {slug_words} key object", "airy morning daylight"),
        _scene(f"{category_id}_pastel_craft", "手作柔彩", f"tactile pastel studio shelf framing clean rounded {slug_words} icons", "cheerful diffused studio light"),
        _scene(f"{category_id}_outdoor_plaza", "明朗广场", f"bright stylized open plaza stage centering bold crisp {slug_words} focal prop", "clear sunny sky illumination"),
    ]
    return {
        "category_id": category_id,
        "display_name": display_name,
        "family": "finance_reward" if is_reward else "utility",
        "monetization_mode": "reward" if is_reward else "regular",
        "description": f"{display_name} 迁移自动生成的声明式品类配置。",
        "is_game": False,
        "allow_reward_copy": is_reward,
        "allow_cash_emoji": is_reward,
        "default_styles": ["modern_flat", "miniature_3d"],
        "excluded_styles": ["neon_arcade", "retro_pixel"],
        "allowed_styles": list(_ALL_GENERAL_STYLES),
        "brand_cta_hex": "#B45309" if is_reward else "#1D4ED8",
        "cta_palette": ["#B45309", "#1D4ED8", "#0F766E", "#6D28D9", "#BE123C"],
        "dual_world_mode": "unified",
        "gameplay_contract": {
            "core_action": f"present clear focal value of {slug_words} in one uncluttered scene",
            "forbidden_visuals": ["fake payout numbers" if is_reward else "unrelated reward cash banners"],
            "ui_focus": "single clear focal hero and high-contrast foreground CTA",
        },
        "forbidden_terms": _reward_forbidden_terms() if is_reward else ["guaranteed payout"],
        "scenes": scenes,
        "value_pillars": [
            _pillar("core_hook", "核心卖点直达", f"围绕 {display_name} 的高频真实体验展开", "curiosity", "instant_thrill"),
            _pillar("fresh_angle", "新鲜切入视角", "避免同质化构图与重复话术", "fresh_drop", "calm_ritual"),
        ],
        "default_cta_labels": dict(_DEFAULT_REWARD_CTA if is_reward else _DEFAULT_UTIL_CTA),
        "reference_keywords": [slug_words, display_name],
        "safety_notes": _reward_safety_notes() if is_reward else ["保持真实克制表达，不虚构数据承诺"],
        "cooldown_batches": 3,
        "enabled": True,
    }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _detect_image_ext(path: Path) -> str | None:
    try:
        header = path.read_bytes()[:16]
    except OSError:
        return None
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if header.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if header.startswith(b"RIFF") and len(header) >= 12 and header[8:12] == b"WEBP":
        return ".webp"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    return None


def _snapshot_files(paths: Iterable[Path]) -> dict[str, tuple[int, int]]:
    snap: dict[str, tuple[int, int]] = {}
    for p in paths:
        try:
            st = p.stat()
            snap[str(p.resolve())] = (st.st_size, st.st_mtime_ns)
        except OSError:
            continue
    return snap


def _diff_snapshots(before: dict[str, tuple[int, int]], after: dict[str, tuple[int, int]]) -> list[str]:
    changed: list[str] = []
    for k in sorted(set(before) | set(after)):
        if before.get(k) != after.get(k):
            changed.append(k)
    return changed


def _is_safe_child(candidate: Path, root: Path) -> bool:
    try:
        return candidate.resolve().is_relative_to(root.resolve())
    except (OSError, ValueError):
        return False


def _index_legacy_media_cache(cg_dir: Path) -> dict[str, tuple[Path, str]]:
    """只读建立 ``url -> (source_file_path, expected_sha256)`` 映射。"""
    refs_dir = cg_dir / "references"
    index: dict[str, tuple[Path, str]] = {}
    if not refs_dir.exists() or not refs_dir.is_dir():
        return index
    for meta_path in sorted(refs_dir.glob("*.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if not isinstance(meta, dict):
            continue
        url = str(meta.get("url") or "").strip()
        expected_sha = str(meta.get("sha256") or "").strip().lower()
        source_path = meta_path.with_suffix(".source")
        if url and source_path.exists() and source_path.is_file() and _is_safe_child(source_path, cg_dir):
            index[url] = (source_path, expected_sha)
    return index


def _copy_media_verified(
    src_path: Path,
    dest_dir: Path,
    *,
    expected_sha256: str = "",
) -> dict[str, Any] | None:
    ext = _detect_image_ext(src_path) or src_path.suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
        return None
    if ext == ".jpeg":
        ext = ".jpg"
    actual_sha = _sha256_file(src_path)
    if expected_sha256 and actual_sha.lower() != expected_sha256.lower():
        return {"status": "sha_mismatch", "source": str(src_path), "expected": expected_sha256, "actual": actual_sha}
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{actual_sha[:16]}{ext}"
    if not dest_path.exists():
        shutil.copy2(src_path, dest_path)
    copied_sha = _sha256_file(dest_path)
    if copied_sha != actual_sha:
        dest_path.unlink(missing_ok=True)
        return {"status": "copy_verify_failed", "source": str(src_path)}
    return {"status": "copied", "sha256": copied_sha, "path": str(dest_path)}


def _read_operator_sqlite_ro(db_path: Path) -> dict[str, Any]:
    """严格以 ``?mode=ro`` URI 只读查询旧版 ``operator-workflow.sqlite``。"""
    if not db_path.exists():
        return {"status": "absent", "categories": {}, "total_tasks": 0}
    uri = f"{db_path.resolve().as_uri()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "operator_tasks" not in tables:
            return {"status": "table_missing", "categories": {}, "total_tasks": 0}
        rows = conn.execute(
            "SELECT category, COUNT(*) FROM operator_tasks GROUP BY category ORDER BY category"
        ).fetchall()
        counts = {str(cat): int(cnt) for cat, cnt in rows if cat}
        return {"status": "ok", "categories": counts, "total_tasks": sum(counts.values())}
    except sqlite3.Error as exc:
        return {"status": "read_error", "error": str(exc), "categories": {}, "total_tasks": 0}
    finally:
        if conn is not None:
            conn.close()


def _redact_url_origin(raw_url: str) -> tuple[str, str]:
    cleaned = raw_url.strip()
    if not cleaned.startswith(("http://", "https://")):
        return "", cleaned
    parsed = urlparse(cleaned)
    return parsed.netloc, f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _derive_profile_alias(profile: dict[str, Any], index: int) -> str:
    settings = profile.get("settings") if isinstance(profile.get("settings"), dict) else {}
    model = str(settings.get("model") or "").lower()
    kind = str(profile.get("kind") or "").lower()
    if "gpt-image" in model and "grsai" in model:
        return "grsai_default"
    if "nano-banana" in model:
        return "nano_banana_3"
    if "seedream" in model:
        return "seedream55"
    pid = str(profile.get("id") or f"p{index}")[:8]
    return f"{kind or 'profile'}_{pid}"


def _migrate_dpapi_secrets(
    source_data_dir: Path,
    vault_path: Path,
    *,
    unprotector: Callable[[bytes, bytes | None], bytes] | None = None,
) -> dict[str, Any]:
    """只读解密旧版 DPAPI 凭据并重加密至 ``Vault``，仅返回脱敏摘要。"""
    keys_path = source_data_dir / "api-keys.dpapi"
    profiles_path = source_data_dir / "api-profiles.dpapi"
    summary: dict[str, Any] = {
        "status": "ok",
        "vault_path": str(vault_path),
        "keys": {},
        "profiles": [],
        "vault_entry_names": [],
        "errors": [],
    }
    if not keys_path.exists() and not profiles_path.exists():
        summary["status"] = "absent"
        return summary

    decrypt_fn = unprotector if unprotector is not None else dpapi_unprotect
    vault_writes: list[tuple[str, RedactedSecret]] = []
    shared_grsai_writes: list[tuple[str, RedactedSecret]] = []
    explicit_vault_keys: set[str] = set()

    if keys_path.exists():
        try:
            keys_map = unprotect_pushlab_dpapi_file(keys_path, unprotector=decrypt_fn)
            for slot in ("text", "image"):
                sec = keys_map.get(slot)
                has_key = bool(sec is not None and not sec.is_empty())
                summary["keys"][slot] = {"has_key": has_key}
                if has_key and sec is not None:
                    vault_writes.append((f"legacy.keys.{slot}", sec))
                    vault_writes.append((f"{slot}_key", sec))
        except VaultError as exc:
            summary["errors"].append(f"api-keys.dpapi: {exc}")

    if profiles_path.exists():
        try:
            if profiles_path.stat().st_size > LEGACY_PUSHLAB_MAX_FILE_BYTES:
                raise VaultError("旧版 api-profiles.dpapi 超出安全体积上限")
            raw = profiles_path.read_bytes()
            if not raw.startswith(LEGACY_PUSHLAB_DPAPI_MAGIC) or len(raw) <= len(LEGACY_PUSHLAB_DPAPI_MAGIC):
                raise VaultError("旧版 api-profiles.dpapi Magic 头无效")
            plaintext = decrypt_fn(raw[len(LEGACY_PUSHLAB_DPAPI_MAGIC) :], LEGACY_PUSHLAB_DPAPI_ENTROPY)
            doc = json.loads(plaintext.decode("utf-8"))
            if not isinstance(doc, dict) or doc.get("version") != 1 or not isinstance(doc.get("profiles"), list):
                raise VaultError("旧版 api-profiles.dpapi 明文结构不受支持")
            for idx, prof in enumerate(doc["profiles"]):
                if not isinstance(prof, dict):
                    continue
                pid = str(prof.get("id") or f"profile_{idx}")
                short_id = pid[:8]
                alias = _derive_profile_alias(prof, idx)
                settings = prof.get("settings") if isinstance(prof.get("settings"), dict) else {}
                raw_url = str(settings.get("base_url") or "").strip()
                host, clean_url = _redact_url_origin(raw_url)
                model = str(settings.get("model") or "").strip()
                protocol = str(settings.get("protocol") or "").strip()
                kind = str(prof.get("kind") or "").strip()
                raw_key = prof.get("key")
                has_key = isinstance(raw_key, str) and bool(raw_key.strip())
                meta = {
                    "id": pid,
                    "alias": alias,
                    "kind": kind,
                    "name": str(prof.get("name") or alias),
                    "host": host,
                    "base_url": clean_url,
                    "model": model,
                    "protocol": protocol,
                    "has_key": has_key,
                    "updated_at": str(prof.get("updatedAt") or ""),
                }
                summary["profiles"].append(meta)
                if has_key:
                    secret_obj = RedactedSecret(raw_key.strip())
                    vault_writes.append((f"legacy.profile.{short_id}.api_key", secret_obj))
                    if alias == "grsai_default":
                        vault_writes.append(("grsai_default.api_key", secret_obj))
                        vault_writes.append(("gpt_image_26.api_key", secret_obj))
                        shared_grsai_writes.append(("nano_banana_3.api_key", secret_obj))
                        shared_grsai_writes.append(("seedream55.api_key", secret_obj))
                    elif alias in {"nano_banana_3", "seedream55"}:
                        key_name = f"{alias}.api_key"
                        explicit_vault_keys.add(key_name)
                        vault_writes.append((key_name, secret_obj))
                if clean_url:
                    url_secret = RedactedSecret(clean_url)
                    vault_writes.append((f"legacy.profile.{short_id}.base_url", url_secret))
                    if alias == "grsai_default":
                        vault_writes.append(("grsai_default.base_url", url_secret))
                        vault_writes.append(("gpt_image_26.base_url", url_secret))
                        shared_grsai_writes.append(("nano_banana_3.base_url", url_secret))
                        shared_grsai_writes.append(("seedream55.base_url", url_secret))
                    elif alias in {"nano_banana_3", "seedream55"}:
                        url_key_name = f"{alias}.base_url"
                        explicit_vault_keys.add(url_key_name)
                        vault_writes.append((url_key_name, url_secret))
        except (VaultError, json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            summary["errors"].append(f"api-profiles.dpapi: {exc}")

    # 共享 grsai_default 网关仅填充未独立配置的 nano_banana_3 / seedream55（独立配置优先）
    for shared_name, shared_val in shared_grsai_writes:
        if shared_name not in explicit_vault_keys:
            vault_writes.append((shared_name, shared_val))

    if vault_writes:
        try:
            vault = Vault(vault_path)
            written_names: set[str] = set()
            for entry_name, sec_value in vault_writes:
                vault.set(entry_name, sec_value)
                written_names.add(entry_name)
            summary["vault_entry_names"] = sorted(written_names)
        except VaultError as exc:
            summary["errors"].append(f"vault_write: {exc}")
            summary["status"] = "vault_error"
            return summary

    if summary["errors"] and not vault_writes:
        summary["status"] = "skipped_unavailable"
    elif summary["errors"]:
        summary["status"] = "partial"
    return summary


def _extract_four_elements(app: dict[str, Any], cat_spec: dict[str, Any]) -> FourElementEvidence:
    short_desc = str(app.get("shortDescription") or "").strip()
    notes = str(app.get("notes") or "").strip()
    pillars = cat_spec.get("value_pillars") or []
    first_summary = str(pillars[0]["summary"]) if pillars else ""
    ctas = cat_spec.get("default_cta_labels") or {}
    return FourElementEvidence(
        hook=short_desc[:180] or first_summary,
        visual_motif=notes[:180] or str((cat_spec.get("gameplay_contract") or {}).get("ui_focus") or ""),
        proof_point=str(app.get("storeCategory") or ""),
        action_cue=str(ctas.get("EN") or "Open Now"),
    )


def _is_reward_like_title(title: str) -> bool:
    low = title.lower()
    return any(tok in low for tok in ("cash", "earn money", "win money", "cashwheel", "real money", "rewards"))


def _write_category_yaml(path: Path, raw_spec: dict[str, Any]) -> CategorySpec:
    # 先校验全部 CTA 色值对比度与 Pydantic 契约
    if _HEX_COLOR_RE.match(raw_spec.get("brand_cta_hex", "")):
        ratio = wcag_contrast_ratio(raw_spec["brand_cta_hex"])
        if ratio < 4.5:
            raise ValueError(f"品类 {raw_spec['category_id']} brand_cta_hex {raw_spec['brand_cta_hex']} 对比度 {ratio:.2f} < 4.5")
    for hx in raw_spec.get("cta_palette", ()):
        if _HEX_COLOR_RE.match(hx):
            ratio = wcag_contrast_ratio(hx)
            if ratio < 4.5:
                raise ValueError(f"品类 {raw_spec['category_id']} cta_palette {hx} 对比度 {ratio:.2f} < 4.5")

    validated = CategorySpec.model_validate(raw_spec)
    serialized = validated.model_dump(mode="json")
    path.parent.mkdir(parents=True, exist_ok=True)
    yaml_text = yaml.safe_dump(serialized, allow_unicode=True, sort_keys=False, width=120)
    path.write_text(yaml_text, encoding="utf-8")
    return validated


def migrate_legacy(
    source_root: Path | str = Path("./legacy_pushlab"),
    target_root: Path | str = Path("."),
    *,
    copy_media: bool = True,
    migrate_secrets: bool = True,
    db_path: Path | str | None = None,
    unprotector: Callable[[bytes, bytes | None], bytes] | None = None,
) -> dict[str, Any]:
    """执行从旧版 ``PushLab`` 到新版目录的严格只读迁移。

    返回包含品类数量、参考池/应用统计、媒体复制/校验统计、脱敏 Vault 状态
    以及旧版源目录零触碰验证结果的结构化摘要字典。
    """
    src_root = Path(source_root).expanduser().resolve()
    dst_root = Path(target_root).expanduser().resolve()
    if src_root == dst_root:
        raise ValueError("source_root 与 target_root 不能指向同一目录")

    src_data = src_root / "data"
    cg_dir = src_data / "content-generation"
    pools_dir = cg_dir / "reference-pools"
    operator_db = src_data / "operator-workflow.sqlite"
    keys_dpapi = src_data / "api-keys.dpapi"
    profiles_dpapi = src_data / "api-profiles.dpapi"

    # 收集只读监控文件快照，确保迁移后 source 零变化
    watched_files: list[Path] = []
    if pools_dir.exists():
        watched_files.extend(sorted(pools_dir.glob("*.json")))
    for extra in (operator_db, keys_dpapi, profiles_dpapi):
        if extra.exists():
            watched_files.append(extra)
    before_snapshot = _snapshot_files(watched_files)

    # 1. 只读读取 operator-workflow.sqlite（允许缺失）
    operator_summary = _read_operator_sqlite_ro(operator_db)

    # 2. 只读解析 reference-pools/*.json
    pool_records: list[dict[str, Any]] = []
    discovered_categories: dict[str, str] = {}
    if pools_dir.exists() and pools_dir.is_dir():
        for pool_file in sorted(pools_dir.glob("*.json")):
            doc = json.loads(pool_file.read_text(encoding="utf-8"))
            if not isinstance(doc, dict):
                continue
            raw_cat = str(doc.get("category") or "").strip()
            if not raw_cat:
                continue
            cat_id = resolve_category_id(raw_cat)
            discovered_categories.setdefault(cat_id, raw_cat)
            pool_records.append({"file": str(pool_file), "doc": doc, "category_id": cat_id, "raw_category": raw_cat})

    for raw_op_cat in operator_summary.get("categories", {}):
        cat_id = resolve_category_id(raw_op_cat)
        discovered_categories.setdefault(cat_id, raw_op_cat)

    # 3. 生成并校验声明式 config/categories/*.yaml
    categories_dir = dst_root / "config" / "categories"
    categories_written: list[str] = []
    resolved_specs: dict[str, dict[str, Any]] = {}
    for cat_id in sorted(discovered_categories):
        raw_name = discovered_categories[cat_id]
        blueprint = CATEGORY_BLUEPRINTS.get(cat_id)
        if blueprint is None:
            spec_dict = _build_generic_category_dict(raw_name, cat_id)
        else:
            spec_dict = {**blueprint, "cooldown_batches": 3, "enabled": True}
        out_yaml = categories_dir / f"{cat_id}.yaml"
        _write_category_yaml(out_yaml, spec_dict)
        categories_written.append(cat_id)
        resolved_specs[cat_id] = spec_dict

    # 4. 建立旧版媒体缓存索引并导入 reference_pools / reference_apps 到目标 SQLite
    media_cache_index = _index_legacy_media_cache(cg_dir) if copy_media else {}
    target_db_path = Path(db_path).expanduser().resolve() if db_path else dst_root / "data" / "pushlab2.sqlite"
    media_root = dst_root / "data" / "reference_media"
    db = DatabaseManager(target_db_path)
    db.initialize()
    pool_repo = ReferencePoolRepo(db)
    app_repo = ReferenceAppRepo(db)

    imported_pools = 0
    imported_apps = 0
    archived_or_delisted: list[dict[str, Any]] = []
    potential_mode_mismatches: list[dict[str, Any]] = []
    media_stats = {"copied": 0, "reused_or_cached": 0, "sha_mismatch": 0, "copy_verify_failed": 0, "uncached_remote": 0}
    copied_seen_by_dest: set[str] = set()

    try:
        for item in pool_records:
            doc = item["doc"]
            cat_id = item["category_id"]
            raw_cat = item["raw_category"]
            cat_spec = resolved_specs[cat_id]
            pool_id = str(doc.get("id") or hashlib.sha256(item["file"].encode("utf-8")).hexdigest()[:32])
            apps_raw = doc.get("apps") if isinstance(doc.get("apps"), list) else []

            first_app = apps_raw[0] if apps_raw and isinstance(apps_raw[0], dict) else {}
            region_code = str(first_app.get("country") or "US").upper()
            language_code = str(first_app.get("language") or "EN").upper()

            reward_like_count = sum(
                1 for a in apps_raw if isinstance(a, dict) and _is_reward_like_title(str(a.get("title") or ""))
            )
            mode_mismatch = cat_spec["monetization_mode"] == "regular" and reward_like_count > 0
            if mode_mismatch:
                potential_mode_mismatches.append(
                    {
                        "pool_id": pool_id,
                        "category_id": cat_id,
                        "raw_category": raw_cat,
                        "reward_like_apps": reward_like_count,
                        "total_apps": len(apps_raw),
                    }
                )

            pool_repo.upsert(
                pool_id=pool_id,
                category_id=cat_id,
                region_code=region_code,
                language_code=language_code,
                display_name=raw_cat,
                source_kind="legacy_pushlab",
                metadata={
                    "legacy_category": raw_cat,
                    "legacy_fingerprint": str(doc.get("fingerprint") or ""),
                    "monetization_mode": cat_spec["monetization_mode"],
                    "operator_task_count": operator_summary.get("categories", {}).get(raw_cat, 0),
                    "potential_reward_title_mismatch": mode_mismatch,
                },
            )
            imported_pools += 1

            for app in apps_raw:
                if not isinstance(app, dict):
                    continue
                app_id = str(app.get("appKey") or app.get("packageName") or "").strip()
                if not app_id:
                    continue
                status = str(app.get("status") or "active").strip().lower()
                if status in {"archived", "delisted", "removed", "inactive"}:
                    archived_or_delisted.append(
                        {
                            "pool_id": pool_id,
                            "category_id": cat_id,
                            "app_id": app_id,
                            "package_name": str(app.get("packageName") or ""),
                            "status": status,
                            "alternative_mapping": str(app.get("alternativePackage") or app.get("notes") or ""),
                        }
                    )

                raw_shots = app.get("screenshots") if isinstance(app.get("screenshots"), list) else []
                local_media_paths: list[str] = []
                for shot in raw_shots:
                    if not isinstance(shot, str) or not shot.strip():
                        continue
                    shot_str = shot.strip()
                    if not copy_media:
                        continue
                    src_media: Path | None = None
                    expected_sha = ""
                    if shot_str in media_cache_index:
                        src_media, expected_sha = media_cache_index[shot_str]
                    elif not shot_str.startswith(("http://", "https://")):
                        cand = Path(shot_str)
                        if not cand.is_absolute():
                            cand = src_root / cand
                        if cand.exists() and cand.is_file() and _is_safe_child(cand, src_root):
                            src_media = cand
                    if src_media is None:
                        if shot_str.startswith(("http://", "https://")):
                            media_stats["uncached_remote"] += 1
                        continue
                    res = _copy_media_verified(src_media, media_root / cat_id, expected_sha256=expected_sha)
                    if res is None:
                        continue
                    st = res["status"]
                    if st == "copied":
                        dest_str = res["path"]
                        local_media_paths.append(dest_str)
                        if dest_str in copied_seen_by_dest:
                            media_stats["reused_or_cached"] += 1
                        else:
                            copied_seen_by_dest.add(dest_str)
                            media_stats["copied"] += 1
                    elif st in media_stats:
                        media_stats[st] += 1

                evidence = _extract_four_elements(app, cat_spec)
                app_repo.upsert(
                    pool_id,
                    ReferenceAppEvidence(
                        app_id=app_id,
                        package_name=str(app.get("packageName") or ""),
                        title=str(app.get("title") or app.get("packageName") or app_id),
                        store_url=str(app.get("playUrl") or ""),
                        region_code=str(app.get("country") or region_code).upper(),
                        rating=None,
                        installs_label="",
                        summary=str(app.get("shortDescription") or app.get("description") or "")[:600],
                        evidence=evidence,
                        metadata={
                            "legacy_status": status,
                            "store_category": str(app.get("storeCategory") or ""),
                            "language": str(app.get("language") or language_code).lower(),
                            "notes": str(app.get("notes") or ""),
                            "screenshot_count": len(raw_shots),
                            "preferred_screenshot_keys": list(app.get("preferredScreenshotKeys") or []),
                            "local_media_paths": local_media_paths,
                            "source_revision": str(app.get("sourceRevision") or ""),
                            "reward_like_title": _is_reward_like_title(str(app.get("title") or "")),
                        },
                    ),
                )
                imported_apps += 1
    finally:
        db.close_all()

    # 5. 只读迁移 DPAPI 凭据 -> data/vault.enc（永不输出明文密钥）
    vault_path = dst_root / "data" / "vault.enc"
    if migrate_secrets:
        vault_summary = _migrate_dpapi_secrets(src_data, vault_path, unprotector=unprotector)
        # 可选保存纯脱敏元信息文件供 UI/诊断查看
        if vault_summary.get("profiles"):
            meta_out = dst_root / "data" / "vault_profiles_meta.json"
            meta_out.parent.mkdir(parents=True, exist_ok=True)
            meta_out.write_text(
                json.dumps(
                    {"version": 1, "profiles": vault_summary["profiles"], "keys": vault_summary["keys"]},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
    else:
        vault_summary = {"status": "skipped_by_flag", "profiles": [], "keys": {}, "vault_entry_names": []}

    # 6. 核验旧版 PushLab 零触碰
    after_snapshot = _snapshot_files(watched_files)
    touched_files = _diff_snapshots(before_snapshot, after_snapshot)

    return {
        "source_root": str(src_root),
        "target_root": str(dst_root),
        "db_path": str(target_db_path),
        "categories_count": len(categories_written),
        "categories": categories_written,
        "regular_categories_count": sum(1 for c in categories_written if resolved_specs[c]["monetization_mode"] == "regular"),
        "reward_categories_count": sum(1 for c in categories_written if resolved_specs[c]["monetization_mode"] == "reward"),
        "pools_imported": imported_pools,
        "apps_imported": imported_apps,
        "archived_or_delisted_apps": archived_or_delisted,
        "potential_mode_mismatches": potential_mode_mismatches,
        "operator_sqlite": operator_summary,
        "media": media_stats,
        "vault": vault_summary,
        "source_integrity": {
            "files_watched": len(before_snapshot),
            "files_touched": len(touched_files),
            "touched_paths": touched_files,
        },
    }


__all__ = [
    "CATEGORY_BLUEPRINTS",
    "LEGACY_CATEGORY_ALIASES",
    "migrate_legacy",
    "resolve_category_id",
    "wcag_contrast_ratio",
]
