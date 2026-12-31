"""Unicode Emoji 检测、字素簇计数与幂等单次 HTML 实体编码工具。

依据 D9 决策：
- 不内置任何现金/金币/游戏类 Emoji 黑名单；
- 906 与 901–903 奖励文案均允许合法的标准 Unicode Emoji；
- 导出 HTML/Excel 时使用 ``encode_emojis_to_html_entities_once`` 幂等编码，杜绝 ``&amp;#...`` 双重转义。
"""

from __future__ import annotations

import re
import unicodedata

# 匹配已经编码好的数字 HTML 实体（十进制或十六进制）
_HTML_NUMERIC_ENTITY_RE = re.compile(r"&#(?:[0-9]+|[xX][0-9a-fA-F]+);")

# 常见单独具有 Emoji 展示属性或通过 VS16 触发 Emoji 展示的 BMP 符号集合
_BMP_DEFAULT_EMOJI: frozenset[int] = frozenset(
    {
        0x00A9,  # ©
        0x00AE,  # ®
        0x203C,  # ‼
        0x2049,  # ⁉
        0x2122,  # ™
        0x2139,  # ℹ
        0x2194,
        0x2195,
        0x2196,
        0x2197,
        0x2198,
        0x2199,
        0x21A9,
        0x21AA,
        0x231A,  # ⌚
        0x231B,  # ⌛
        0x2328,
        0x23CF,
        0x23E9,
        0x23EA,
        0x23EB,
        0x23EC,
        0x23ED,
        0x23EE,
        0x23EF,
        0x23F0,  # ⏰
        0x23F1,
        0x23F2,
        0x23F3,  # ⏳
        0x23F8,
        0x23F9,
        0x23FA,
        0x24C2,
        0x25AA,
        0x25AB,
        0x25B6,
        0x25C0,
        0x25FB,
        0x25FC,
        0x25FD,
        0x25FE,
        0x2934,
        0x2935,
        0x2B05,
        0x2B06,
        0x2B07,
        0x2B1B,
        0x2B1C,
        0x2B50,  # ⭐
        0x2B55,  # ⭕
        0x3030,
        0x303D,
        0x3297,
        0x3299,
    }
)

_KEYCAP_BASES = frozenset("0123456789#*")
_VS16 = 0xFE0F
_VS15 = 0xFE0E
_ZWJ = 0x200D
_KEYCAP_COMBINING = 0x20E3


def _is_regional_indicator(cp: int) -> bool:
    return 0x1F1E6 <= cp <= 0x1F1FF


def _is_skin_tone_modifier(cp: int) -> bool:
    return 0x1F3FB <= cp <= 0x1F3FF


def _is_tag_char(cp: int) -> bool:
    return 0xE0020 <= cp <= 0xE007F


def _is_emoji_base_codepoint(cp: int) -> bool:
    """判断单个码位是否属于标准 Unicode Emoji 区间或默认符号。"""
    if cp in _BMP_DEFAULT_EMOJI:
        return True
    if (
        0x2600 <= cp <= 0x26FF  # Misc Symbols
        or 0x2700 <= cp <= 0x27BF  # Dingbats (含 ✨ ✅ ❤️ 等)
        or 0x1F000 <= cp <= 0x1F02F  # Mahjong Tiles
        or 0x1F0A0 <= cp <= 0x1F0FF  # Playing Cards
        or 0x1F170 <= cp <= 0x1F251  # Enclosed Alphanumeric/Ideographic Supplement
        or 0x1F300 <= cp <= 0x1F5FF  # Misc Symbols and Pictographs (含 💰 💵 🎉 🔥 🎮 📄)
        or 0x1F600 <= cp <= 0x1F64F  # Emoticons
        or 0x1F680 <= cp <= 0x1F6FF  # Transport and Map
        or 0x1F7E0 <= cp <= 0x1F7FF  # Colored circles/squares
        or 0x1F900 <= cp <= 0x1F9FF  # Supplemental Symbols and Pictographs
        or 0x1FA00 <= cp <= 0x1FA6F  # Chess Symbols
        or 0x1FA70 <= cp <= 0x1FAFF  # Symbols and Pictographs Extended-A (含 🪙)
    ):
        return True
    return False


def _is_assigned_unicode(cp: int) -> bool:
    return unicodedata.category(chr(cp)) not in {"Cn", "Cs", "Co"}


def _consume_emoji_sequence(text: str, start: int) -> int:
    """从 start 位置尝试匹配一个完整 Emoji 序列，返回结束下标；未匹配返回 start。"""
    n = len(text)
    if start >= n:
        return start
    cp = ord(text[start])

    # 1. Keycap 序列：[0-9#*] + optional VS16 + U+20E3
    if text[start] in _KEYCAP_BASES:
        idx = start + 1
        if idx < n and ord(text[idx]) == _VS16:
            idx += 1
        if idx < n and ord(text[idx]) == _KEYCAP_COMBINING:
            return idx + 1
        return start

    # 2. 旗帜 Regional Indicator 双码位序列
    if _is_regional_indicator(cp):
        if start + 1 < n and _is_regional_indicator(ord(text[start + 1])):
            return start + 2
        return start

    # 3. 常规 Emoji 序列（支持 VS16、肤色修饰符、Tag 序列、ZWJ 连接）
    if not _is_emoji_base_codepoint(cp) or not _is_assigned_unicode(cp):
        return start

    idx = start + 1
    # 如果显式带 VS15（文本展示），不视为 Emoji 展示序列
    if idx < n and ord(text[idx]) == _VS15:
        return start

    while idx < n:
        next_cp = ord(text[idx])
        if next_cp == _VS16 or _is_skin_tone_modifier(next_cp) or _is_tag_char(next_cp):
            idx += 1
            continue
        if next_cp == _ZWJ and idx + 1 < n:
            after_zwj = ord(text[idx + 1])
            if _is_emoji_base_codepoint(after_zwj) and _is_assigned_unicode(after_zwj):
                idx += 2
                continue
        break
    return idx


def extract_emojis(text: str) -> list[str]:
    """按出现顺序提取文本中的所有合法 Unicode Emoji 序列。"""
    if not text:
        return []
    found: list[str] = []
    idx = 0
    n = len(text)
    while idx < n:
        end = _consume_emoji_sequence(text, idx)
        if end > idx:
            found.append(text[idx:end])
            idx = end
        else:
            idx += 1
    return found


def contains_emoji(text: str) -> bool:
    """判断文本是否包含至少一个合法 Unicode Emoji 序列。"""
    return bool(extract_emojis(text))


def is_valid_emoji_sequence(token: str) -> bool:
    """判断字符串是否恰好为单个合法的 Unicode Emoji 序列。"""
    if not token:
        return False
    return _consume_emoji_sequence(token, 0) == len(token)


def count_graphemes(text: str) -> int:
    """统计面向用户感知的字素簇数量（兼容 Emoji 复合序列与组合音标）。"""
    if not text:
        return 0
    count = 0
    idx = 0
    n = len(text)
    while idx < n:
        # Windows 换行视为单一字素
        if text[idx] == "\r" and idx + 1 < n and text[idx + 1] == "\n":
            count += 1
            idx += 2
            continue
        end = _consume_emoji_sequence(text, idx)
        if end > idx:
            count += 1
            idx = end
            continue
        idx += 1
        while idx < n and unicodedata.category(text[idx]) in {"Mn", "Mc", "Me"}:
            idx += 1
        count += 1
    return count


def encode_emojis_to_html_entities_once(text: str) -> str:
    """将文本中的合法 Unicode Emoji 单次幂等编码为十进制 HTML 数字实体。

    - 已存在的 ``&#...;`` / ``&#x...;`` 数字实体原样保留，重复调用结果完全一致；
    - 绝不产生 ``&amp;#...`` 双重转义；
    - 非 ASCII 的 Emoji 序列码位（含 ZWJ、VS16、肤色修饰符、组合键帽符号）逐码位编码为 ``&#<dec>;``，
      确保 ``html.unescape`` 可无损还原。
    """
    if not text:
        return ""
    out: list[str] = []
    idx = 0
    n = len(text)
    while idx < n:
        # 保留已存在的数字 HTML 实体（幂等性保障）
        if text[idx] == "&":
            match = _HTML_NUMERIC_ENTITY_RE.match(text, idx)
            if match:
                out.append(match.group(0))
                idx = match.end()
                continue
        end = _consume_emoji_sequence(text, idx)
        if end > idx:
            segment = text[idx:end]
            for ch in segment:
                cp = ord(ch)
                if cp > 127:
                    out.append(f"&#{cp};")
                else:
                    out.append(ch)
            idx = end
        else:
            out.append(text[idx])
            idx += 1
    return "".join(out)
