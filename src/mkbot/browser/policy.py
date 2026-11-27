"""浏览器安全策略与搜索入口配置。"""

from __future__ import annotations

from typing import Literal
from urllib.parse import quote_plus, urlsplit

from pydantic import Field, field_validator

from mkbot.domain.models import StrictModel

SEARCH_TEMPLATES = {
    "bing": "https://www.bing.com/search?q={q}",
    "duckduckgo": "https://html.duckduckgo.com/html/?q={q}",
    "google": "https://www.google.com/search?q={q}",
}


class BrowserSettings(StrictModel):
    allow_autonomous_navigation: bool = True
    allowed_domains: list[str] = Field(default_factory=list, max_length=100)
    blocked_domains: list[str] = Field(default_factory=list, max_length=100)
    default_search_engine: Literal["bing", "duckduckgo", "google"] = "bing"
    headless: bool = True

    @field_validator("allowed_domains", "blocked_domains")
    @classmethod
    def normalize_domains(cls, value: list[str]) -> list[str]:
        cleaned = []
        for item in value:
            host = item.strip().lower().lstrip(".")
            if host and host not in cleaned:
                cleaned.append(host)
        return cleaned


def _host_matches(host: str, pattern: str) -> bool:
    return host == pattern or host.endswith("." + pattern)


def validate_url(url: str, settings: BrowserSettings) -> str:
    raw = url.strip()
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("浏览器只允许访问 http:// 或 https:// 网页地址")
    if parsed.username or parsed.password:
        raise ValueError("请使用不含账号密码的网站地址")
    host = (parsed.hostname or "").lower()
    if not host:
        raise ValueError("网页地址缺少有效域名")
    if any(_host_matches(host, blocked) for blocked in settings.blocked_domains):
        raise ValueError(f"域名 {host} 已被浏览器安全策略禁止访问")
    if settings.allowed_domains and not any(
        _host_matches(host, allowed) for allowed in settings.allowed_domains
    ):
        raise ValueError(f"域名 {host} 不在浏览器允许访问列表内")
    return raw


def search_url(query: str, engine: Literal["bing", "duckduckgo", "google"]) -> str:
    text = query.strip()
    if not text:
        raise ValueError("搜索关键词不能为空")
    return SEARCH_TEMPLATES[engine].format(q=quote_plus(text))
