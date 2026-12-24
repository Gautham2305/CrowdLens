"""Read-only target scopes for the publicly hosted and offline validation profiles."""

import re
from urllib.parse import urlsplit

from backend.app.config import get_settings
from backend.app.security.apg_diagnostic import (
    APG_DISCOVERY,
    APG_LAYOUT_FILES,
    APG_LAYOUT_PREFIX,
    APG_PLAYGROUND_FILES,
    APG_SWITCH_FILES,
    APG_SWITCH_PREFIX,
    APG_WIKI_ENTRY,
    apg_request_allowed,
    configured_apg_stages,
)

VALIDATION_ENTRIES = frozenset({"https://books.toscrape.com/", "https://automationexercise.com/products"})
VALIDATION_ENGINES = frozenset({"functional", "usability", "accessibility", "responsive", "performance"})
HELDOUT_HOST = "citylights.crowdlens.invalid"
HELDOUT_ORIGIN = f"https://{HELDOUT_HOST}"
HELDOUT_ENTRY = f"{HELDOUT_ORIGIN}/after/home.html"
_DOCUMENT_SCOPE = re.compile(r"/(?:before|after)/(?:home|news|tickets|survey)\.html")
HELDOUT_BUNDLE_SHA256 = "fd538ed4a594eb397fd99e75ab25744d1419fceece961bbfe0bcee9785123216"
_BOOKS = re.compile(r"/(?:catalogue/(?:[a-z0-9-]+_\d+/index\.html|page-\d+\.html|category/books/[a-z0-9-]+_\d+/(?:index|page-\d+)\.html))?")
_EXERCISE = re.compile(r"/(?:products|test_cases|(?:product_details|category_products)/\d+|brand_products/[A-Za-z0-9%_-]+)?")
_HELDOUT_ASSET = re.compile(r"/(?:after/|before/)?(?:img|css|js)/[A-Za-z0-9][A-Za-z0-9_.-]*\.(?:css|js|gif|png|jpe?g)", re.I)
_HELDOUT_ASSET_TYPES = {"stylesheet", "script", "image"}


def validation_entries() -> frozenset[str]:
    if get_settings().validation_apg_profile:
        settings = get_settings()
        entries = frozenset(url for url, _ in configured_apg_stages(settings))
        return entries | {APG_DISCOVERY} if (settings.validation_apg_switch_holdout or settings.validation_apg_layout_holdout
                                              or getattr(settings, "validation_apg_wiki_workload",False)
                                              or getattr(settings, "validation_apg_playground_workload",False)) else entries
    return frozenset({HELDOUT_ENTRY}) if get_settings().validation_heldout_profile else VALIDATION_ENTRIES


def heldout_document_path(path: str) -> bool:
    return bool(_DOCUMENT_SCOPE.fullmatch(path))


def heldout_asset_path(path: str) -> bool:
    return bool(_HELDOUT_ASSET.fullmatch(path) and not path.lower().endswith("/annotations.js"))


def validation_request_allowed(url: str, method: str, resource_type: str) -> bool:
    if get_settings().validation_apg_profile:
        if getattr(get_settings(), "validation_apg_playground_workload", False):
            pinned = APG_PLAYGROUND_FILES.get(url)
            return bool(method in {"GET", "HEAD"} and pinned and pinned[1] == resource_type)
        path = urlsplit(url).path
        if getattr(get_settings(), "validation_apg_wiki_workload", False):
            return (resource_type == "document" and path == urlsplit(APG_WIKI_ENTRY).path
                    and apg_request_allowed(url, method, resource_type))
        if path.startswith("/patterns/wiki/"):
            return False
        if get_settings().validation_apg_layout_holdout:
            return (resource_type == "document" and path.startswith(APG_LAYOUT_PREFIX)
                    and path.removeprefix(APG_LAYOUT_PREFIX) in APG_LAYOUT_FILES
                    and apg_request_allowed(url, method, resource_type))
        if path.startswith(APG_LAYOUT_PREFIX):
            return False
        if get_settings().validation_apg_switch_holdout:
            if path.startswith(APG_SWITCH_PREFIX):
                if path.removeprefix(APG_SWITCH_PREFIX) not in APG_SWITCH_FILES:
                    return False
            elif resource_type == "document" and not path.startswith("/patterns/switch/"):
                return False
            return apg_request_allowed(url, method, resource_type)
        if urlsplit(url).path.startswith(APG_SWITCH_PREFIX):
            return False
        if get_settings().validation_apg_heldout_documents and resource_type == "document":
            if not urlsplit(url).path.startswith("/patterns/slider/"):
                return False
        return apg_request_allowed(url, method, resource_type)
    parts = urlsplit(url)
    if get_settings().validation_heldout_profile:
        if method not in {"GET", "HEAD"} or parts.scheme != "https" or parts.netloc != HELDOUT_HOST or parts.query:
            return False
        if resource_type == "document":
            return bool(_DOCUMENT_SCOPE.fullmatch(parts.path))
        return resource_type in _HELDOUT_ASSET_TYPES and heldout_asset_path(parts.path)
    if method not in {"GET", "HEAD"} or parts.scheme != "https" or parts.netloc not in {
        "books.toscrape.com", "automationexercise.com",
    }:
        return False
    path = parts.path or "/"
    if resource_type in {"stylesheet", "script", "image", "font"}:
        return path.startswith(("/static/", "/media/")) and not any(char in path for char in ("..", "%", "\\"))
    allowed_paths = _BOOKS if parts.netloc == "books.toscrape.com" else _EXERCISE
    return resource_type == "document" and not parts.query and bool(allowed_paths.fullmatch(path))
