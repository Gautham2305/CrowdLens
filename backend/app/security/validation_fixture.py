"""Serve the sealed validation archive inside trusted Playwright interception."""

import hashlib
import mimetypes
from functools import lru_cache
from io import BytesIO
from pathlib import Path
from types import MappingProxyType
from zipfile import ZipFile

from backend.app.config import get_settings
from backend.app.security.apg_diagnostic import (
    APG_ARCHIVE_SHA256,
    APG_LAYOUT_FILES,
    APG_LAYOUT_PREFIX,
    APG_PLAYGROUND_FILES,
    APG_REVISION,
    APG_STAGES,
    APG_SWITCH_FILES,
    APG_SWITCH_PREFIX,
    APG_WIKI_ENTRY,
    APG_WIKI_SOURCE_SHA,
    apg_asset_path,
)
from backend.app.security.validation_scope import (
    HELDOUT_BUNDLE_SHA256,
    HELDOUT_ENTRY,
    heldout_asset_path,
    heldout_document_path,
)

_FIXTURE_FILE = Path("/validation-fixture/citylights.zip")
_APG_FILE = Path("/validation-fixture/apg.zip")
_SWITCH_SUBJECT = Path("/validation-fixture/switch")
_LAYOUT_SUBJECT = Path("/validation-fixture/layout")
_WIKI_SUBJECT = Path("/validation-fixture/tiddlywiki.html")
_PLAYGROUND_SUBJECT = Path("/validation-fixture/playground")


@lru_cache(maxsize=1)
def apg_resources() -> MappingProxyType:
    """Expose only public content from the pinned archive, never any evaluator input."""
    from urllib.parse import urlsplit

    if get_settings().validation_apg_playground_workload:
        files = {}
        for url, (name, _, expected) in APG_PLAYGROUND_FILES.items():
            member = _PLAYGROUND_SUBJECT / name
            if member.resolve() != member or not member.is_file() or member.stat().st_size > 256 * 1024:
                raise RuntimeError("A pinned Playground asset is unavailable.")
            contents = member.read_bytes()
            if hashlib.sha256(contents).hexdigest() != expected:
                raise RuntimeError("A pinned Playground asset changed.")
            files[url] = (mimetypes.guess_type(name)[0] or "application/octet-stream", contents)
        return MappingProxyType(files)

    if not _APG_FILE.is_file() or _APG_FILE.stat().st_size > 6 * 1024 * 1024:
        raise RuntimeError("The private APG archive is missing or exceeds its sealed size bound.")
    data = _APG_FILE.read_bytes()
    if hashlib.sha256(data).hexdigest() != APG_ARCHIVE_SHA256:
        raise RuntimeError("The private APG archive failed its SHA-256 check.")
    prefix = f"aria-practices-{APG_REVISION}/content/"
    files = {}
    with ZipFile(BytesIO(data)) as archive:
        members = [(f"/{item.filename.removeprefix(prefix)}", item) for item in archive.infolist()
                   if item.filename.startswith(prefix) and not item.is_dir()]
        eligible = [(path, item) for path, item in members if apg_asset_path(path)]
        if sum(item.file_size for _, item in eligible) > 20 * 1024 * 1024:
            raise RuntimeError("The APG archive exceeded its expanded size bound.")
        for path, item in eligible:
            if path in files or item.file_size > 2_000_000:
                raise RuntimeError("Unexpected member in the APG archive.")
            mime = mimetypes.guess_type(path)[0] or "application/octet-stream"
            files[path] = (mime + "; charset=utf-8" if mime == "text/html" else mime, archive.read(item))
    if not {urlsplit(url).path for url, _ in APG_STAGES} <= files.keys():
        raise RuntimeError("The APG archive is missing a sealed entry.")
    settings = get_settings()
    if settings.validation_apg_wiki_workload:
        if not _WIKI_SUBJECT.is_file() or _WIKI_SUBJECT.is_symlink() or _WIKI_SUBJECT.stat().st_size > 3 * 1024 * 1024:
            raise RuntimeError("The sealed TiddlyWiki source is unavailable.")
        data = _WIKI_SUBJECT.read_bytes()
        if hashlib.sha256(data).hexdigest() != APG_WIKI_SOURCE_SHA:
            raise RuntimeError("The sealed TiddlyWiki source changed.")
        files[urlsplit(APG_WIKI_ENTRY).path] = ("text/html; charset=utf-8", data)
    for enabled, subject, prefix, hashes in (
        (settings.validation_apg_switch_holdout, _SWITCH_SUBJECT, APG_SWITCH_PREFIX, APG_SWITCH_FILES),
        (settings.validation_apg_layout_holdout, _LAYOUT_SUBJECT, APG_LAYOUT_PREFIX, APG_LAYOUT_FILES),
    ):
        if not enabled:
            continue
        for name, expected in hashes.items():
            member = subject / name
            if not member.is_file() or member.is_symlink() or member.stat().st_size > 32_768:
                raise RuntimeError("The sealed holdout subject is unavailable.")
            contents = member.read_bytes()
            if hashlib.sha256(contents).hexdigest() != expected:
                raise RuntimeError("The sealed holdout subject digest differs.")
            mime = "image/png" if name.endswith(".png") else "text/html; charset=utf-8"
            files[prefix + name] = (mime, contents)
    return MappingProxyType(files)


@lru_cache(maxsize=1)
def heldout_resources() -> MappingProxyType:
    if not _FIXTURE_FILE.is_file() or _FIXTURE_FILE.stat().st_size > 1024 * 1024:
        raise RuntimeError("The held-out fixture is missing or outside the sealed size bound.")
    data = _FIXTURE_FILE.read_bytes()
    if hashlib.sha256(data).hexdigest() != HELDOUT_BUNDLE_SHA256:
        raise RuntimeError("The held-out fixture failed its SHA-256 check.")
    files = {}
    with ZipFile(BytesIO(data)) as archive:
        for member in archive.infolist():
            route = f"/{member.filename}"
            if not heldout_document_path(route) and not heldout_asset_path(route):
                continue
            if route in files or member.file_size > 512 * 1024:
                raise RuntimeError("Unexpected archive member in the held-out fixture.")
            files[route] = (mimetypes.guess_type(route)[0] or "application/octet-stream", archive.read(member))
    if not any(heldout_document_path(route) and HELDOUT_ENTRY.endswith(route) for route in files):
        raise RuntimeError("The held-out archive is missing a required page.")
    return MappingProxyType(files)
