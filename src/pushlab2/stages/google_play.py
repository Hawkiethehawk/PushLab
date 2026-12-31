"""Google Play 商店元数据解析与可选抓取模块（Layer 2）。

规则：
- 仅使用 ``core.http_client.HttpClient`` 发起只读 GET 请求；
- HTTP 404 标记为 ``status="delisted"`` 并保留 ``alternative_app_mapping`` 备注；
- 单张截图下载失败 **不会** 将应用标记为 ``delisted``。
"""

from __future__ import annotations

from html import unescape
from html.parser import HTMLParser
from pathlib import Path
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from pushlab2.core.contracts import sha256_hex
from pushlab2.core.http_client import HttpClient

AppStoreStatus = Literal["active", "delisted", "unavailable"]

_RATING_RE = re.compile(r'itemprop="ratingValue"\s+content="([0-5](?:\.\d+)?)"|([0-5]\.\d)\s*(?:stars|星)', re.I)
_INSTALLS_RE = re.compile(r'([0-9][0-9.,+KMB万亿]+\s*(?:downloads|installs|\+))', re.I)
_PLAY_IMG_RE = re.compile(r'https://play-lh\.googleusercontent\.com/[A-Za-z0-9_\-=]+')
_PACKAGE_RE = re.compile(r'^[a-zA-Z][a-zA-Z0-9_]*(?:\.[a-zA-Z0-9_]+)+$')


class GooglePlayMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    package_name: str
    store_url: str
    region_code: str = "US"
    language_code: str = "EN"
    status: AppStoreStatus = "active"
    title: str = ""
    developer: str = ""
    summary: str = ""
    rating: float | None = Field(default=None, ge=0.0, le=5.0)
    installs_label: str = ""
    icon_url: str = ""
    screenshot_urls: tuple[str, ...] = ()
    alternative_app_mapping: str = ""
    http_status: int | None = None
    notes: str = ""


class ScreenshotFetchResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    ok: bool
    local_path: str = ""
    sha256: str = ""
    http_status: int | None = None
    error: str = ""


class _MetaTagParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.meta: dict[str, str] = {}
        self.title_parts: list[str] = []
        self._in_title = False
        self.img_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag.lower() == "title":
            self._in_title = True
        elif tag.lower() == "meta":
            key = attr_map.get("property") or attr_map.get("name") or attr_map.get("itemprop")
            content = attr_map.get("content", "")
            if key and content and key.lower() not in self.meta:
                self.meta[key.lower()] = unescape(content).strip()
        elif tag.lower() == "img":
            src = attr_map.get("src") or attr_map.get("data-src") or ""
            if src.startswith("https://play-lh.googleusercontent.com/"):
                self.img_urls.append(src)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)


def _clean_title(raw_title: str) -> str:
    cleaned = unescape(raw_title).strip()
    cleaned = re.sub(r"\s*[-–|]\s*Apps on Google Play.*$", "", cleaned, flags=re.I)
    return cleaned.strip()


def _dedupe_urls(urls: list[str], *, limit: int = 12) -> tuple[str, ...]:
    seen: set[str] = set()
    out: list[str] = []
    for url in urls:
        clean = url.strip()
        if not clean or clean in seen:
            continue
        seen.add(clean)
        out.append(clean)
        if len(out) >= limit:
            break
    return tuple(out)


def parse_google_play_html(
    html_text: str,
    *,
    package_name: str,
    store_url: str = "",
    region_code: str = "US",
    language_code: str = "EN",
    http_status: int | None = 200,
) -> GooglePlayMetadata:
    """从 Google Play 页面 HTML 解析结构化应用元数据（纯函数，无网络副作用）。"""
    resolved_url = store_url or f"https://play.google.com/store/apps/details?id={package_name}"
    if not html_text or not html_text.strip():
        return GooglePlayMetadata(
            package_name=package_name,
            store_url=resolved_url,
            region_code=region_code.upper(),
            language_code=language_code.upper(),
            status="unavailable",
            http_status=http_status,
            notes="Empty HTML payload received",
        )

    parser = _MetaTagParser()
    parser.feed(html_text)

    title = (
        _clean_title(parser.meta.get("og:title", ""))
        or _clean_title(parser.meta.get("name", ""))
        or _clean_title("".join(parser.title_parts))
    )
    summary = (
        parser.meta.get("og:description")
        or parser.meta.get("description")
        or ""
    ).strip()
    developer = parser.meta.get("author", "").strip()
    icon_url = parser.meta.get("og:image", "").strip()

    rating: float | None = None
    rating_match = _RATING_RE.search(html_text)
    if rating_match:
        raw_rating = rating_match.group(1) or rating_match.group(2)
        try:
            val = float(raw_rating)
            if 0.0 <= val <= 5.0:
                rating = val
        except ValueError:
            rating = None

    installs_label = ""
    installs_match = _INSTALLS_RE.search(html_text)
    if installs_match:
        installs_label = installs_match.group(1).strip()

    raw_imgs = [u for u in parser.img_urls if u != icon_url]
    if not raw_imgs:
        raw_imgs = [u for u in _PLAY_IMG_RE.findall(html_text) if u != icon_url]
    screenshot_urls = _dedupe_urls(raw_imgs, limit=10)

    return GooglePlayMetadata(
        package_name=package_name,
        store_url=resolved_url,
        region_code=region_code.upper(),
        language_code=language_code.upper(),
        status="active",
        title=title or package_name,
        developer=developer,
        summary=summary,
        rating=rating,
        installs_label=installs_label,
        icon_url=icon_url,
        screenshot_urls=screenshot_urls,
        http_status=http_status,
    )


def fetch_google_play_metadata(
    package_name: str,
    *,
    region_code: str = "US",
    language_code: str = "EN",
    http_client: HttpClient | None = None,
    alternative_app_mapping: str = "",
    timeout_seconds: float = 20.0,
) -> GooglePlayMetadata:
    """可选在线抓取 Google Play 详情页；HTTP 404 标记为 ``delisted`` 并保留替代映射说明。"""
    pkg = package_name.strip()
    gl = region_code.strip().lower() or "us"
    hl = language_code.strip().lower() or "en"
    store_url = f"https://play.google.com/store/apps/details?id={pkg}&hl={hl}&gl={gl}"
    if not _PACKAGE_RE.match(pkg):
        return GooglePlayMetadata(
            package_name=pkg,
            store_url=store_url,
            region_code=region_code.upper(),
            language_code=language_code.upper(),
            status="unavailable",
            alternative_app_mapping=alternative_app_mapping,
            notes=f"Invalid Android package name: {pkg}",
        )

    owns_client = http_client is None
    client = http_client if http_client is not None else HttpClient(timeout_seconds=timeout_seconds)
    try:
        response = client.get(
            store_url,
            headers={"Accept-Language": f"{hl}-{gl.upper()},{hl};q=0.9"},
            timeout_seconds=timeout_seconds,
            max_retries=1,
        )
        if response.status_code == 404:
            note = "Google Play returned HTTP 404 (app delisted)"
            if alternative_app_mapping:
                note = f"{note}; mapped to alternative: {alternative_app_mapping}"
            return GooglePlayMetadata(
                package_name=pkg,
                store_url=store_url,
                region_code=region_code.upper(),
                language_code=language_code.upper(),
                status="delisted",
                alternative_app_mapping=alternative_app_mapping,
                http_status=404,
                notes=note,
            )
        if response.status_code >= 400:
            return GooglePlayMetadata(
                package_name=pkg,
                store_url=store_url,
                region_code=region_code.upper(),
                language_code=language_code.upper(),
                status="unavailable",
                alternative_app_mapping=alternative_app_mapping,
                http_status=response.status_code,
                notes=f"Google Play returned HTTP {response.status_code}",
            )
        return parse_google_play_html(
            response.text,
            package_name=pkg,
            store_url=store_url,
            region_code=region_code,
            language_code=language_code,
            http_status=response.status_code,
        )
    except Exception as exc:
        return GooglePlayMetadata(
            package_name=pkg,
            store_url=store_url,
            region_code=region_code.upper(),
            language_code=language_code.upper(),
            status="unavailable",
            alternative_app_mapping=alternative_app_mapping,
            notes=f"Metadata fetch failed: {exc}",
        )
    finally:
        if owns_client:
            client.close()


def fetch_screenshot_bytes(
    image_url: str,
    *,
    output_dir: Path | None = None,
    filename_prefix: str = "shot",
    http_client: HttpClient | None = None,
    timeout_seconds: float = 15.0,
) -> ScreenshotFetchResult:
    """下载单张参考截图；单图失败仅返回 ``ok=False``，绝不影响应用 ``active`` 状态。"""
    url = image_url.strip()
    if not url.startswith(("http://", "https://")):
        return ScreenshotFetchResult(url=url, ok=False, error="Invalid screenshot URL scheme")

    owns_client = http_client is None
    client = http_client if http_client is not None else HttpClient(timeout_seconds=timeout_seconds)
    try:
        response = client.get(url, timeout_seconds=timeout_seconds, max_retries=1)
        if response.status_code != 200 or not response.content:
            return ScreenshotFetchResult(
                url=url,
                ok=False,
                http_status=response.status_code,
                error=f"Screenshot fetch returned HTTP {response.status_code}",
            )
        digest = sha256_hex(response.content)
        local_path = ""
        if output_dir is not None:
            output_dir.mkdir(parents=True, exist_ok=True)
            ext = ".webp" if "webp" in response.headers.get("content-type", "").lower() else ".png"
            dest = output_dir / f"{filename_prefix}_{digest[:12]}{ext}"
            dest.write_bytes(response.content)
            local_path = str(dest)
        return ScreenshotFetchResult(
            url=url,
            ok=True,
            local_path=local_path,
            sha256=digest,
            http_status=200,
        )
    except Exception as exc:
        return ScreenshotFetchResult(url=url, ok=False, error=str(exc))
    finally:
        if owns_client:
            client.close()
