"""Stage 3B：901–903 同步推送文案与 906 主视觉文案生成 + D8 自动修复（Layer 2）。

规则对齐：
- **D9 Emoji 规则**：
  - 906 文案允许合理、合法的 Unicode Emoji；
  - 901–903 奖励品类允许现金/金币（``💰``, ``💵``, ``🪙`` 等）及任意合法标准 Unicode Emoji；
  - 仅剔除损坏/非 Emoji 装饰符号（``\\ufffd``, ``□``, ``◆``, ``※`` 等），绝不封禁合法 Emoji。
- **D8 预检自动修复（最多 3 轮，0 成本）**：
  自动修复机翻黑名单词（如 ``消去キャッシュ``, ``snag``, ``がるろーえ``）、非英语语种中 3+ 字符英文泄露、
  普通/奖励跨模式泄露、非法符号、超长 CTA、批次内重复开头，并记录 ``AutoRepairRecord``。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
import re
import threading
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
import yaml

from pushlab2.core.contracts import (
    AutoRepairRecord,
    CategorySpec,
    Copy906Spec,
    CopyPushItem,
)
from pushlab2.core.emoji_utils import count_graphemes, extract_emojis
from pushlab2.core.errors import ConfigError
from pushlab2.stages.category import MonetizationMode, get_monetization_mode

REWARD_PROP_KEYS: tuple[str, ...] = (
    "lucky_wheel",
    "reward_reels",
    "treasure_chest",
    "mystery_gifts",
    "scratch_card",
    "golden_piggy",
)

_ASCII_WORD_RE = re.compile(r"[A-Za-z]{3,}")
_MULTI_SPACE_RE = re.compile(r"\s{2,}")

# 各语言在自动修复 3+ 字符英文泄露时的自然替换词
_NATIVE_ACTION_FALLBACK: dict[str, str] = {
    "JA": "今すぐ",
    "KO": "지금",
    "PT": "agora",
    "ES": "ahora",
    "ID": "sekarang",
    "EN": "now",
}

# 普通品类若混入奖励专属词/现金词时的自然替换词
_REGULAR_SAFE_REPLACEMENT: dict[str, str] = {
    "JA": "注目ポイント",
    "KO": "추천 포인트",
    "PT": "destaque",
    "ES": "destacado",
    "ID": "sorotan",
    "EN": "highlight",
}


# 拉丁语种（PT/ES/ID）中明显不应混入的英文泄露词及其原生替换
_LATIN_ENGLISH_LEAKS: dict[str, dict[str, str]] = {
    "PT": {
        "click": "clique",
        "here": "aqui",
        "download": "baixar",
        "install": "instalar",
        "unlock": "liberar",
        "reward": "bônus",
        "claim": "resgatar",
        "today": "hoje",
        "start": "começar",
        "free": "grátis",
        "cashout": "resgate",
        "money": "moedas",
    },
    "ES": {
        "click": "haz clic",
        "here": "aquí",
        "download": "descargar",
        "install": "instalar",
        "unlock": "activar",
        "reward": "bono",
        "claim": "reclamar",
        "today": "hoy",
        "start": "empezar",
        "free": "gratis",
        "cashout": "retiro",
        "money": "monedas",
    },
    "ID": {
        "click": "klik",
        "here": "di sini",
        "download": "unduh",
        "install": "pasang",
        "unlock": "buka",
        "reward": "hadiah",
        "claim": "klaim",
        "today": "hari ini",
        "start": "mulai",
        "free": "gratis",
        "cashout": "tarik",
        "money": "koin",
    },
}


class BannedMtTerm(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    bad: str
    replacement: str
    reason: str = ""


class PushTemplatePair(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    title: str
    body: str


class CopyPoolEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    headline: str
    cta: str
    push_901: PushTemplatePair
    push_902: PushTemplatePair
    push_903: PushTemplatePair


class RewardPropHook(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    label: str
    headline: str
    push_hint: str


class CopyPool(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    language_code: str
    locale: str
    max_cta_chars: int = Field(ge=4, le=40)
    require_non_latin: bool = False
    banned_english_leak_min_len: int = Field(default=0, ge=0)
    english_leak_allowlist: tuple[str, ...] = ()
    banned_mt_terms: tuple[BannedMtTerm, ...] = ()
    reward_only_terms: tuple[str, ...] = ()
    invalid_symbols: tuple[str, ...] = ()
    copy_angles: dict[str, dict[MonetizationMode, tuple[CopyPoolEntry, ...]]]
    reward_prop_hooks: dict[str, RewardPropHook] = Field(default_factory=dict)
    fallback_ctas: dict[MonetizationMode, tuple[str, ...]]
    fallback_openers: dict[MonetizationMode, tuple[str, ...]]


class LocalizedCategoryPackEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    localized_name: str = ""
    headlines_906: tuple[str, ...] = ()
    ctas: tuple[str, ...] = ()
    scene_phrases: tuple[str, ...] = ()
    pushes: dict[Literal["901", "902", "903"], PushTemplatePair] = Field(default_factory=dict)


class CategoryCopyPacksConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    localized_names: dict[str, dict[str, str]] = Field(default_factory=dict)
    family_packs: dict[str, dict[str, LocalizedCategoryPackEntry]] = Field(default_factory=dict)
    category_packs: dict[str, dict[str, LocalizedCategoryPackEntry]] = Field(default_factory=dict)


class CopyGenerationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    copy_906: Copy906Spec
    copy_pushes: tuple[CopyPushItem, ...]
    copy_angle: str
    monetization_mode: MonetizationMode
    reward_prop_used: str | None = None
    repairs: tuple[AutoRepairRecord, ...] = ()
    rounds_used: int = Field(default=0, ge=0, le=3)


class CopyPoolLoader:
    """线程安全的原生文案池 YAML 加载器（支持热重载）。"""

    def __init__(self, config_dir: Path | str = Path("config")) -> None:
        self.pools_dir = Path(config_dir).expanduser().resolve() / "copy_pools"
        self._lock = threading.RLock()
        self._cache: dict[str, CopyPool] = {}
        self._packs_cache: CategoryCopyPacksConfig | None = None
        self._packs_loaded: bool = False

    @staticmethod
    def _normalize_lang(language_code: str) -> str:
        raw = language_code.strip().lower()
        return raw.split("-")[0].split("_")[0] or "en"

    def load(self, language_code: str, *, reload: bool = False) -> CopyPool:
        key = self._normalize_lang(language_code)
        with self._lock:
            if not reload and key in self._cache:
                return self._cache[key]
            path = self.pools_dir / f"{key}.yaml"
            if not path.exists():
                fallback = self.pools_dir / "en.yaml"
                if not fallback.exists():
                    raise ConfigError(f"未找到文案池配置文件: {path}")
                path = fallback
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                pool = CopyPool.model_validate(data)
            except Exception as exc:
                raise ConfigError(f"加载文案池失败 ({path}): {exc}") from exc
            self._cache[key] = pool
            return pool

    def load_category_packs(self, *, reload: bool = False) -> CategoryCopyPacksConfig | None:
        with self._lock:
            if not reload and self._packs_loaded:
                return self._packs_cache
            path = self.pools_dir / "category_copy_packs.yaml"
            if not path.exists():
                self._packs_cache = None
                self._packs_loaded = True
                return None
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
                packs = CategoryCopyPacksConfig.model_validate(data)
            except Exception as exc:
                raise ConfigError(f"加载品类文案包失败 ({path}): {exc}") from exc
            self._packs_cache = packs
            self._packs_loaded = True
            return packs

    def reload_all(self) -> None:
        with self._lock:
            self._cache.clear()
            self._packs_cache = None
            self._packs_loaded = False


def _extract_opener_token(text: str) -> str:
    """提取文案开头词元（兼容 CJK 与空格分词语言）用于重复开头检测。"""
    stripped = text.strip()
    if not stripped:
        return ""
    if " " in stripped:
        return stripped.split()[0].lower().strip(".,!?¡¿'\"✨🎉🔥⚡💰💵🪙🎁")
    return stripped[:2].lower()


def _clean_spacing(text: str) -> str:
    return _MULTI_SPACE_RE.sub(" ", text).strip()


def _safe_excerpt(text: str, limit: int = 80) -> str:
    return text[:limit]


def _strip_invalid_symbols(text: str, invalid_symbols: frozenset[str]) -> str:
    """剔除非 Emoji 非法符号与控制字符，但完整保留全部合法 Unicode Emoji（D9）。"""
    if not text:
        return text
    valid_emojis = extract_emojis(text)
    placeholders: dict[str, str] = {}
    masked = text
    for idx, emo in enumerate(valid_emojis):
        token = f"\x00EMO{idx}\x00"
        placeholders[token] = emo
        masked = masked.replace(emo, token, 1)

    cleaned_chars: list[str] = []
    for ch in masked:
        if ch in invalid_symbols:
            continue
        if ord(ch) < 32 and ch not in ("\n", "\t", "\x00"):
            continue
        cleaned_chars.append(ch)
    result = "".join(cleaned_chars)
    for token, emo in placeholders.items():
        result = result.replace(token, emo)
    return _clean_spacing(result)


_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_BROKEN_EMPTY_SLOT_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(Open|Launch|Try|Explore)\s+(for|to|and|with)\b", re.IGNORECASE), r"\1 {label} \2"),
    (re.compile(r"\b(A|Your)\s+fresh\s+(moment|pick|round|drop|setup|level|check-in)\b", re.IGNORECASE), r"\1 fresh {label} \2"),
    (re.compile(r"\b(with|in|into|for)\s*([.,!?])", re.IGNORECASE), r"\1 {label}\2"),
)


def _trim_headline_for_906(text: str, *, max_graphemes: int) -> str:
    """在词/分句边界优雅缩短 906 主标题，完整保留尾部合法 Unicode Emoji。"""
    cleaned = _clean_spacing(text)
    if count_graphemes(cleaned) <= max_graphemes:
        return cleaned
    trailing_emojis = extract_emojis(cleaned)
    suffix = ""
    core = cleaned
    if trailing_emojis and cleaned.rstrip().endswith(trailing_emojis[-1]):
        suffix = f" {trailing_emojis[-1]}"
        core = cleaned.rstrip()[: -len(trailing_emojis[-1])].rstrip(" ,;:-—–")
    avail = max(4, max_graphemes - count_graphemes(suffix))
    # 优先按分句标点切分
    for sep in (" — ", " - ", ": ", ", ", " · ", "・"):
        if sep in core:
            head = core.split(sep, 1)[0].strip()
            if 4 <= count_graphemes(head) <= avail:
                return f"{head}{suffix}".strip()
    if " " in core:
        words = core.split()
        acc: list[str] = []
        for w in words:
            cand = " ".join([*acc, w])
            if count_graphemes(cand) <= avail:
                acc.append(w)
            else:
                break
        if acc:
            trimmed = " ".join(acc).rstrip(" ,;:-—–")
            # 去掉末尾悬垂介词/冠词
            while True:
                m = re.search(r"\s+(?:the|a|an|of|to|in|on|with|and|or|for|by|at|is|are)$", trimmed, re.IGNORECASE)
                if not m or len(trimmed[: m.start()].strip()) < 4:
                    break
                trimmed = trimmed[: m.start()].strip()
            return f"{trimmed}{suffix}".strip()
    return f"{core[:avail].rstrip(' ,;:-—–')}{suffix}".strip()


def _resolve_localized_category_label(
    category: CategorySpec,
    lang: str,
    packs: CategoryCopyPacksConfig | None,
) -> str:
    if packs is not None:
        cat_pack = (packs.category_packs.get(category.category_id) or {}).get(lang)
        if cat_pack and cat_pack.localized_name.strip():
            return cat_pack.localized_name.strip()
        loc_map = packs.localized_names.get(category.category_id) or {}
        if loc_map.get(lang, "").strip():
            return loc_map[lang].strip()
    if lang in {"JA", "ZH"} and category.display_name.strip():
        return category.display_name.strip()
    if _CJK_RE.search(category.display_name):
        return category.category_id.replace("_", " ").title()
    return category.display_name.strip() or category.category_id.replace("_", " ").title()


def _resolve_localized_scene_hint(
    raw_scene_hint: str,
    lang: str,
    *,
    localized_label: str,
    pack_entry: LocalizedCategoryPackEntry | None,
    set_index: int,
) -> str:
    if pack_entry and pack_entry.scene_phrases:
        if not raw_scene_hint or (lang not in {"JA", "ZH"} and _CJK_RE.search(raw_scene_hint)):
            return pack_entry.scene_phrases[(max(1, set_index) - 1) % len(pack_entry.scene_phrases)]
    if raw_scene_hint:
        if lang in {"JA", "ZH"}:
            return raw_scene_hint.strip()
        if not _CJK_RE.search(raw_scene_hint):
            return raw_scene_hint.strip()
    return localized_label


class CopyAutoRepair:
    """D8 确定性文案自动修复器（最多 3 轮，0 成本）。"""

    def __init__(
        self,
        pool: CopyPool,
        *,
        monetization_mode: MonetizationMode,
        category_forbidden_terms: Iterable[str] = (),
        used_openers: set[str] | None = None,
        used_ctas: set[str] | None = None,
        localized_category_label: str = "",
        headline_fallback: str = "",
    ) -> None:
        self.pool = pool
        self.mode = monetization_mode
        self.category_forbidden_terms = tuple(t.strip() for t in category_forbidden_terms if t.strip())
        self.used_openers = used_openers if used_openers is not None else set()
        self.used_ctas = used_ctas if used_ctas is not None else set()
        self.localized_category_label = localized_category_label.strip() or "this app"
        self.headline_fallback = headline_fallback.strip()
        self._invalid_set = frozenset(pool.invalid_symbols)
        self._allowlist = frozenset(w.upper() for w in pool.english_leak_allowlist)

    def _fix_text_field(
        self,
        text: str,
        *,
        spec_key: str,
        round_index: int,
        records: list[AutoRepairRecord],
        is_cta: bool = False,
        is_headline: bool = False,
        allow_template_tokens: bool = False,
    ) -> str:
        current = text
        lang = self.pool.language_code.upper()

        # 1. 机翻黑名单词替换
        for rule in self.pool.banned_mt_terms:
            bad = rule.bad
            if not bad:
                continue
            pattern = re.compile(re.escape(bad), re.IGNORECASE if bad.isascii() else 0)
            if pattern.search(current):
                updated = _clean_spacing(pattern.sub(rule.replacement, current))
                if updated != current:
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=spec_key,
                            rule_id="banned_mt_term",
                            before_excerpt=_safe_excerpt(current),
                            after_excerpt=_safe_excerpt(updated),
                            reason=rule.reason or f"替换机翻黑名单词: {bad}",
                        )
                    )
                    current = updated

        # 2. 品类禁用词替换
        for bad in self.category_forbidden_terms:
            pattern = re.compile(re.escape(bad), re.IGNORECASE if bad.isascii() else 0)
            if pattern.search(current):
                rep = _REGULAR_SAFE_REPLACEMENT.get(lang, "")
                updated = _clean_spacing(pattern.sub(rep, current))
                if updated != current:
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=spec_key,
                            rule_id="category_forbidden_term",
                            before_excerpt=_safe_excerpt(current),
                            after_excerpt=_safe_excerpt(updated),
                            reason=f"移除品类禁用词: {bad}",
                        )
                    )
                    current = updated

        # 3. 普通/奖励跨模式泄露（仅当模式为 regular 时拦截奖励专属词/现金符号；reward 模式依据 D9 全额放行）
        if self.mode == "regular":
            safe_rep = _REGULAR_SAFE_REPLACEMENT.get(lang, "highlight")
            for term in self.pool.reward_only_terms:
                if not term:
                    continue
                if term.isascii():
                    pattern = re.compile(rf"\b{re.escape(term)}\b", re.IGNORECASE)
                    hit = bool(pattern.search(current))
                    updated = _clean_spacing(pattern.sub(safe_rep, current)) if hit else current
                else:
                    hit = term in current
                    # 若为纯 Emoji，则直接移除；文本词则替换为中性表达
                    rep = "" if extract_emojis(term) == [term] else safe_rep
                    updated = _clean_spacing(current.replace(term, rep)) if hit else current
                if hit and updated != current:
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=spec_key,
                            rule_id="monetization_cross_leak",
                            before_excerpt=_safe_excerpt(current),
                            after_excerpt=_safe_excerpt(updated),
                            reason=f"普通品类剔除奖励词/符号: {term}",
                        )
                    )
                    current = updated

        # 4. 非英语语种 3+ 字符英文泄露修复（跳过允许缩写与模板变量）
        if self.pool.banned_english_leak_min_len >= 3 and lang != "EN":
            if self.pool.require_non_latin:
                native_fb = _NATIVE_ACTION_FALLBACK.get(lang, "")

                def _replace_latin(match: re.Match[str]) -> str:
                    word = match.group(0)
                    if word.upper() in self._allowlist:
                        return word
                    if allow_template_tokens and word in {"category", "label", "scene", "hint"}:
                        return word
                    return native_fb

                updated = _clean_spacing(_ASCII_WORD_RE.sub(_replace_latin, current))
                if updated != current:
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=spec_key,
                            rule_id="english_leak_non_latin",
                            before_excerpt=_safe_excerpt(current),
                            after_excerpt=_safe_excerpt(updated),
                            reason="非拉丁语种修复 3+ 字符英文混入",
                        )
                    )
                    current = updated
            else:
                leak_map = _LATIN_ENGLISH_LEAKS.get(lang, {})
                for en_word, native_word in leak_map.items():
                    pattern = re.compile(rf"\b{re.escape(en_word)}\b", re.IGNORECASE)
                    if pattern.search(current):
                        updated = _clean_spacing(pattern.sub(native_word, current))
                        if updated != current:
                            records.append(
                                AutoRepairRecord(
                                    round_index=round_index,
                                    spec_key=spec_key,
                                    rule_id="english_leak_latin",
                                    before_excerpt=_safe_excerpt(current),
                                    after_excerpt=_safe_excerpt(updated),
                                    reason=f"修复非英语文案中的英文泄露词: {en_word}",
                                )
                            )
                            current = updated

        # 5. 非中文/非日文语种 CJK 汉字泄露清洗（避免中文品类标签混入外语文案）
        if lang not in {"JA", "ZH"} and re.search(r"[\u4e00-\u9fff]", current):
            cleaned_cjk = _clean_spacing(re.sub(r"[\u4e00-\u9fff]+", "", current))
            cleaned_cjk = _clean_spacing(re.sub(r"^[·•:\-\s]+|[·•:\-\s]+$", "", cleaned_cjk))
            if cleaned_cjk != current:
                records.append(
                    AutoRepairRecord(
                        round_index=round_index,
                        spec_key=spec_key,
                        rule_id="cjk_leak_non_cjk_lang",
                        before_excerpt=_safe_excerpt(current),
                        after_excerpt=_safe_excerpt(cleaned_cjk or "<removed>"),
                        reason="移除非中文/非日文语种中的 CJK 字符泄露",
                    )
                )
                current = cleaned_cjk

        # 6. 非法非 Emoji 符号清洗（保留所有合法 Unicode Emoji）
        stripped = _strip_invalid_symbols(current, self._invalid_set)
        if stripped != current:
            records.append(
                AutoRepairRecord(
                    round_index=round_index,
                    spec_key=spec_key,
                    rule_id="invalid_non_emoji_symbol",
                    before_excerpt=_safe_excerpt(current),
                    after_excerpt=_safe_excerpt(stripped),
                    reason="清理非法/损坏非 Emoji 符号，保留合法 Unicode Emoji",
                )
            )
            current = stripped

        # 6b. 空槽位残缺语法修复（如 CJK 清洗后产生的 "Open  for a" / "in ."）
        if lang not in {"JA", "ZH"} and not is_cta:
            label = self.localized_category_label
            for pat, repl in _BROKEN_EMPTY_SLOT_PATTERNS:
                if pat.search(current):
                    repaired = _clean_spacing(pat.sub(repl.replace("{label}", label), current))
                    if repaired != current:
                        records.append(
                            AutoRepairRecord(
                                round_index=round_index,
                                spec_key=spec_key,
                                rule_id="broken_template_grammar",
                                before_excerpt=_safe_excerpt(current),
                                after_excerpt=_safe_excerpt(repaired),
                                reason="修复槽位清洗导致的残缺语法并补齐本地化品类名",
                            )
                        )
                        current = repaired

        # 6c. 906 主标题视觉排版甜点长度保护（避免生图模型漏词）
        if is_headline:
            max_hl = 18 if lang in {"JA", "KO", "ZH"} else 38
            if count_graphemes(current) > max_hl:
                shortened = _trim_headline_for_906(current, max_graphemes=max_hl)
                if self.headline_fallback and count_graphemes(shortened) < 4:
                    shortened = self.headline_fallback
                if shortened != current:
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=spec_key,
                            rule_id="headline_too_long_for_906",
                            before_excerpt=_safe_excerpt(current),
                            after_excerpt=_safe_excerpt(shortened),
                            reason=f"906 主标题超出排版甜点上限 {max_hl} 字素，已安全缩短",
                        )
                    )
                    current = shortened

        # 6. CTA 长度上限修复
        if is_cta and count_graphemes(current) > self.pool.max_cta_chars:
            fallbacks = self.pool.fallback_ctas.get(self.mode, ())
            replacement = next(
                (c for c in fallbacks if c not in self.used_ctas and count_graphemes(c) <= self.pool.max_cta_chars),
                None,
            )
            if replacement is None:
                replacement = current[: max(1, self.pool.max_cta_chars)].strip()
            records.append(
                AutoRepairRecord(
                    round_index=round_index,
                    spec_key=spec_key,
                    rule_id="overlong_cta",
                    before_excerpt=_safe_excerpt(current),
                    after_excerpt=_safe_excerpt(replacement),
                    reason=f"CTA 超出最大字素长度 {self.pool.max_cta_chars}",
                )
            )
            current = replacement

        # 7. 批次内重复开头修复（仅第 1 轮执行一次，防止多轮重复叠加前缀）
        if is_headline and round_index == 1:
            opener = _extract_opener_token(current)
            if opener and opener in self.used_openers:
                alt_openers = self.pool.fallback_openers.get(self.mode, ())
                chosen = next(
                    (
                        op
                        for op in alt_openers
                        if _extract_opener_token(op) not in self.used_openers
                        and _extract_opener_token(op) != opener
                    ),
                    None,
                )
                if chosen:
                    sep = " " if lang in {"EN", "PT", "ES", "ID"} else "・"
                    updated = f"{chosen}{sep}{current}".strip()
                    records.append(
                        AutoRepairRecord(
                            round_index=round_index,
                            spec_key=spec_key,
                            rule_id="repeated_opener",
                            before_excerpt=_safe_excerpt(current),
                            after_excerpt=_safe_excerpt(updated),
                            reason=f"主标题开头词 '{opener}' 在批次内重复",
                        )
                    )
                    current = updated
                    self.used_openers.add(_extract_opener_token(chosen))

        return current.strip() or text.strip()

    def repair_all(
        self,
        *,
        headline: str,
        cta: str,
        pushes: dict[Literal["901", "902", "903"], tuple[str, str]],
    ) -> tuple[str, str, dict[Literal["901", "902", "903"], tuple[str, str]], list[AutoRepairRecord], int]:
        records: list[AutoRepairRecord] = []
        cur_headline = headline
        cur_cta = cta
        cur_pushes = dict(pushes)
        rounds_used = 0

        for round_index in range(1, 4):
            round_start = len(records)
            cur_headline = self._fix_text_field(
                cur_headline,
                spec_key="906.headline",
                round_index=round_index,
                records=records,
                is_headline=True,
            )
            cur_cta = self._fix_text_field(
                cur_cta,
                spec_key="906.cta",
                round_index=round_index,
                records=records,
                is_cta=True,
            )
            for channel in ("901", "902", "903"):
                title, body = cur_pushes[channel]
                new_title = self._fix_text_field(
                    title,
                    spec_key=f"{channel}.title",
                    round_index=round_index,
                    records=records,
                )
                new_body = self._fix_text_field(
                    body,
                    spec_key=f"{channel}.body",
                    round_index=round_index,
                    records=records,
                )
                cur_pushes[channel] = (new_title, new_body)

            if len(records) == round_start:
                break
            rounds_used = round_index

        return cur_headline, cur_cta, cur_pushes, records, rounds_used


def _format_template(text: str, *, category_label: str, scene_hint: str) -> str:
    return (
        text.replace("{category_label}", category_label)
        .replace("{scene_hint}", scene_hint)
        .strip()
    )


def generate_set_copy(
    category: CategorySpec,
    language_code: str,
    *,
    copy_angle: str,
    set_index: int = 1,
    scene_hint: str = "",
    pool_loader: CopyPoolLoader | None = None,
    used_openers: set[str] | None = None,
    used_ctas: set[str] | None = None,
    reward_prop: str | None = None,
    seed_overrides: Mapping[str, Any] | None = None,
) -> CopyGenerationResult:
    """为单套素材生成同步的 901–903 推送文案与 906 主视觉文案并执行 D8 自动修复。"""
    loader = pool_loader or CopyPoolLoader()
    pool = loader.load(language_code)
    packs = loader.load_category_packs()
    mode = get_monetization_mode(category)
    lang = pool.language_code.upper()

    cat_pack_entry: LocalizedCategoryPackEntry | None = None
    fam_pack_entry: LocalizedCategoryPackEntry | None = None
    if packs is not None:
        cat_pack_entry = (packs.category_packs.get(category.category_id) or {}).get(lang)
        fam_key = "finance_reward" if (mode == "reward" and category.family not in packs.family_packs) else category.family
        fam_pack_entry = (packs.family_packs.get(fam_key) or {}).get(lang) or (
            (packs.family_packs.get("default") or {}).get(lang)
        )
    active_pack = cat_pack_entry or fam_pack_entry

    angle_map = pool.copy_angles.get(copy_angle) or pool.copy_angles.get("curiosity")
    if not angle_map:
        raise ConfigError(f"文案池缺少角度 '{copy_angle}' ({lang})")
    entries = angle_map.get(mode) or angle_map.get("regular") or ()
    if not entries:
        raise ConfigError(f"文案池角度 '{copy_angle}' 缺少模式 '{mode}' ({lang})")

    entry = entries[(max(1, set_index) - 1) % len(entries)]
    cat_label = _resolve_localized_category_label(category, lang, packs)
    resolved_scene = _resolve_localized_scene_hint(
        scene_hint,
        lang,
        localized_label=cat_label,
        pack_entry=active_pack,
        set_index=set_index,
    )

    headline = entry.headline
    cta = entry.cta
    # 品类专属高转化短标题优先（按 set_index + angle 偏移轮换，确保同批多样）
    pack_headlines = (
        cat_pack_entry.headlines_906
        if cat_pack_entry and cat_pack_entry.headlines_906
        else (fam_pack_entry.headlines_906 if fam_pack_entry and fam_pack_entry.headlines_906 else ())
    )
    angle_offset = sum(ord(ch) for ch in copy_angle) % max(1, len(pack_headlines)) if pack_headlines else 0
    if pack_headlines:
        headline = pack_headlines[(max(1, set_index) - 1 + angle_offset) % len(pack_headlines)]

    # 奖励模式可选叠加道具钩子，增加 10–20 套间的差异化
    prop_used: str | None = None
    if mode == "reward" and (reward_prop or copy_angle == "reward_hook"):
        chosen_prop = reward_prop or REWARD_PROP_KEYS[(set_index - 1) % len(REWARD_PROP_KEYS)]
        hook = pool.reward_prop_hooks.get(chosen_prop)
        if hook is not None:
            prop_used = chosen_prop
            headline = hook.headline

    # 品类专属 CTA / 默认 CTA（保持同批去重）
    active_used_ctas = used_ctas if used_ctas is not None else set()
    active_used_openers = used_openers if used_openers is not None else set()
    pack_ctas = (
        cat_pack_entry.ctas
        if cat_pack_entry and cat_pack_entry.ctas
        else (fam_pack_entry.ctas if fam_pack_entry and fam_pack_entry.ctas else ())
    )
    cat_default_cta = category.default_cta_labels.get(lang) or category.default_cta_labels.get(lang.lower())
    if pack_ctas:
        pick_idx = (max(1, set_index) - 1) % len(pack_ctas)
        ordered_ctas = (*pack_ctas[pick_idx:], *pack_ctas[:pick_idx])
        chosen_cta = next((c for c in ordered_ctas if c not in active_used_ctas), None)
        if chosen_cta:
            cta = chosen_cta
        elif cat_default_cta and cat_default_cta not in active_used_ctas:
            cta = cat_default_cta
    elif cat_default_cta and cat_default_cta not in active_used_ctas and set_index == 1:
        cta = cat_default_cta
    elif cta in active_used_ctas:
        alt_ctas = pool.fallback_ctas.get(mode, ())
        cta = next((c for c in alt_ctas if c not in active_used_ctas), cta)

    def _pick_push(ch: Literal["901", "902", "903"], fallback: PushTemplatePair) -> tuple[str, str]:
        src = (
            cat_pack_entry.pushes[ch]
            if (cat_pack_entry and ch in cat_pack_entry.pushes)
            else fallback
        )
        return (
            _format_template(src.title, category_label=cat_label, scene_hint=resolved_scene),
            _format_template(src.body, category_label=cat_label, scene_hint=resolved_scene),
        )

    pushes: dict[Literal["901", "902", "903"], tuple[str, str]] = {
        "901": _pick_push("901", entry.push_901),
        "902": _pick_push("902", entry.push_902),
        "903": _pick_push("903", entry.push_903),
    }

    if prop_used and prop_used in pool.reward_prop_hooks:
        prop_hint = pool.reward_prop_hooks[prop_used].push_hint
        pushes["901"] = (pushes["901"][0], prop_hint)

    # 支持测试或上游显式注入覆盖文案（会经过 D8 CopyAutoRepair 清洗）
    if seed_overrides:
        if "headline" in seed_overrides:
            headline = str(seed_overrides["headline"])
        if "cta" in seed_overrides:
            cta = str(seed_overrides["cta"])
        for ch in ("901", "902", "903"):
            ov = seed_overrides.get(ch) or seed_overrides.get(f"push_{ch}")
            if isinstance(ov, Mapping):
                cur_t, cur_b = pushes[ch]
                pushes[ch] = (str(ov.get("title", cur_t)), str(ov.get("body", cur_b)))

    repairer = CopyAutoRepair(
        pool,
        monetization_mode=mode,
        category_forbidden_terms=category.forbidden_terms,
        used_openers=active_used_openers,
        used_ctas=active_used_ctas,
        localized_category_label=cat_label,
        headline_fallback=pack_headlines[0] if pack_headlines else entry.headline,
    )
    fixed_headline, fixed_cta, fixed_pushes, repairs, rounds_used = repairer.repair_all(
        headline=headline,
        cta=cta,
        pushes=pushes,
    )

    opener = _extract_opener_token(fixed_headline)
    if opener:
        active_used_openers.add(opener)
    active_used_ctas.add(fixed_cta)

    copy_906 = Copy906Spec(
        headline=fixed_headline,
        subheadline="",
        cta_label=fixed_cta,
        language_code=lang,
        notes=f"angle={copy_angle};mode={mode};prop={prop_used or 'none'}",
    )
    copy_items = tuple(
        CopyPushItem(
            channel=ch,
            title=fixed_pushes[ch][0],
            body=fixed_pushes[ch][1],
            language_code=lang,
            pillar_id=copy_angle,
            cta_hint=fixed_cta,
        )
        for ch in ("901", "902", "903")
    )
    return CopyGenerationResult(
        copy_906=copy_906,
        copy_pushes=copy_items,
        copy_angle=copy_angle,
        monetization_mode=mode,
        reward_prop_used=prop_used,
        repairs=tuple(repairs),
        rounds_used=rounds_used,
    )
