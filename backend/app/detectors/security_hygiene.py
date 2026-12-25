"""Read what a site sends to every visitor and report weak browser protections. Nothing here attempts an attack."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from typing import Any, Literal
from urllib.parse import parse_qsl, urljoin, urlsplit

import httpx

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.security.http_client import http_origin, pinned_http_client, read_limited
from backend.app.security.redactor import redact_evidence_url

REQUIRED_SECURITY_HEADERS = ("content-security-policy", "x-frame-options", "x-content-type-options", "referrer-policy")
SENSITIVE_QUERY_KEYS = {"token", "access_token", "api_key", "apikey", "secret", "password", "auth", "jwt", "session", "sessionid", "id_token", "refresh_token"}
MAX_DOCUMENTS = 12


def parse_policy(value: str) -> dict[str, list[str]]:
    policy: dict[str, list[str]] = {}
    for part in value.split(";"):
        words = part.split()
        if words:
            policy.setdefault(words[0].lower(), [word.lower() for word in words[1:]])
    return policy


def policy_weaknesses(value: str) -> list[str]:
    """Name the parts of a content security policy that leave injected scripts able to run."""
    policy = parse_policy(value)
    scripts = policy.get("script-src-elem", policy.get("script-src", policy.get("default-src")))
    if scripts is None:
        return ["no script-src or default-src"]
    # A nonce or a hash makes browsers ignore 'unsafe-inline', and 'strict-dynamic' makes them ignore host lists.
    pinned = any(word.startswith(("'nonce-", "'sha256-", "'sha384-", "'sha512-")) for word in scripts)
    weak = []
    if "'unsafe-inline'" in scripts and not pinned:
        weak.append("'unsafe-inline' scripts")
    if "'unsafe-eval'" in scripts:
        weak.append("'unsafe-eval'")
    if {"*", "http:", "https:", "data:"} & set(scripts) and not ("'strict-dynamic'" in scripts and pinned):
        weak.append("scripts from any host")
    if "base-uri" not in policy and pinned:
        weak.append("no base-uri")
    return weak


def missing_protections(headers: httpx.Headers, body: str, https: bool) -> list[str]:
    enforced = "; ".join(headers.get_list("content-security-policy"))
    in_page = re.findall(r"<meta[^<>]+http-equiv=[\"']content-security-policy[\"'][^<>]*content=\"([^\"]+)\"", body, re.IGNORECASE)
    policy = parse_policy(enforced)
    missing = []
    if not enforced and not in_page:
        missing.append("content-security-policy")
    # The newer directive replaces the older header. A policy in a meta tag cannot set it.
    if "x-frame-options" not in headers and "frame-ancestors" not in policy:
        missing.append("x-frame-options")
    if headers.get("x-content-type-options", "").strip().lower() != "nosniff":
        missing.append("x-content-type-options")
    if "referrer-policy" not in headers and not re.search(r"<meta[^<>]+name=[\"']referrer[\"']", body, re.IGNORECASE):
        missing.append("referrer-policy")
    if https and "strict-transport-security" not in headers:
        missing.append("strict-transport-security")
    return missing


def _looks_secret(value: str) -> bool:
    """Long and unpredictable, unlike `session=morning` or `token=1`."""
    if len(value) < 16 or re.fullmatch(r"[A-Za-z]+", value):
        return False
    counts = Counter(value)
    return -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values()) >= 2.8


async def run_security_hygiene_engine(
    *, entry_url: str, discovered_states: list[dict[str, Any]], agent_outcomes: list[AgentSessionOutcome],
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Fetch each document once and report each weakness once, with every address that has it."""
    findings: list[CandidateFinding] = []
    origin = http_origin(entry_url)
    headers_by_page: dict[str, list[str]] = {}
    weak_by_page: dict[str, list[str]] = {}
    cookies: dict[str, dict[str, Any]] = {}
    leaks: dict[tuple[str, str], str] = {}
    scripts: dict[str, None] = {}
    maps: list[str] = []
    unread: list[str] = []

    def report(title: str, summary: str, cause: str, url: str, *, hint: Literal["critical", "high", "medium", "low", "info"] = "medium", **detail: Any) -> None:
        findings.append(CandidateFinding(
            category="security_hygiene", engine="security_hygiene", title=title, summary=summary, provenance="measured", severity_hint=hint, confidence=0.95,
            url=url, step_index=None, persona_id="detector:security_hygiene", persona_name="Passive Security Hygiene", device_name="http", modality="passive",
            evidence_detail={"root_cause": cause, **detail}))

    injections = {(row.url, row.title): row for outcome in agent_outcomes for row in outcome.candidate_findings if row.engine == "security_hygiene"}
    findings.extend(injections.values())

    def look_for_secrets(address: str, seen_on: str) -> None:
        parts = urlsplit(address)
        for key, value in parse_qsl(parts.query):
            if key.lower() in SENSITIVE_QUERY_KEYS and _looks_secret(value):
                leaks.setdefault((parts.path, key), seen_on)

    async with pinned_http_client(entry_url, request_timeout=8.0) as client:
        for url in list(dict.fromkeys([entry_url, *(str(state["url"]) for state in discovered_states)]))[:MAX_DOCUMENTS]:
            shown = redact_evidence_url(url)
            try:
                if http_origin(url) != origin:
                    continue
                look_for_secrets(url, shown)
                response = await read_limited(client, url)
            except (ValueError, httpx.HTTPError):
                unread.append(shown)
                continue
            if not response.is_success:
                unread.append(shown)
                continue
            https = urlsplit(url).scheme == "https"
            headers_by_page[shown] = missing_protections(response.headers, response.text, https)
            weak_by_page[shown] = policy_weaknesses("; ".join(response.headers.get_list("content-security-policy"))) if "content-security-policy" in response.headers else []
            for line in response.headers.get_list("set-cookie"):
                name = line.split("=", 1)[0].strip()
                value = line.split("=", 1)[-1].split(";", 1)[0]
                flags = {part.strip().split("=", 1)[0].lower() for part in line.split(";")[1:]}
                # Scripts have to read a request-forgery token, so HttpOnly would break it.
                readable = bool(re.search(r"csrf|xsrf", name, re.IGNORECASE))
                absent = [flag for flag, needed in (("Secure", https), ("HttpOnly", not readable), ("SameSite", True)) if needed and flag.lower() not in flags]
                if absent:
                    cookies.setdefault(name, {"missing": absent, "url": shown, "session": bool(re.search(r"sess|sid\b|auth|token|jwt|login", name, re.IGNORECASE)) and not readable
                                              and len(value) >= 8})
            for link in re.findall(r"href=[\"']([^\"']+)[\"']", response.text):
                look_for_secrets(urljoin(url, link.replace("&amp;", "&")), shown)
            for source in re.findall(r"<script[^<>]+src=[\"']([^\"']+)[\"']", response.text):
                scripts.setdefault(urljoin(url, source))

        for script in list(scripts)[:20]:
            try:
                if http_origin(script) != origin:
                    continue
                found = re.findall(r"//[#@]\s*sourceMappingURL=(\S+)", (await read_limited(client, script)).text)
                if not found or found[-1].startswith("data:"):
                    continue
                address = urljoin(script, found[-1])
                if http_origin(address) == origin:
                    response = await read_limited(client, address)
                    if response.status_code == 200 and re.search(r'"(?:mappings|sources)"', response.text):
                        maps.append(redact_evidence_url(address))
            except (ValueError, httpx.HTTPError):
                continue

    absent_on: dict[str, list[str]] = defaultdict(list)
    for page, names in headers_by_page.items():
        for name in names:
            absent_on[name].append(page)
    if absent_on:
        everywhere = [name for name, pages in absent_on.items() if len(pages) == len(headers_by_page)]
        partial = {name: pages for name, pages in absent_on.items() if len(pages) < len(headers_by_page)}
        parts = [f"Every page lacks {', '.join(everywhere)}."] if everywhere else []
        parts += [f"{name} is absent on {len(pages)} of {len(headers_by_page)} pages: {', '.join(urlsplit(page).path or '/' for page in pages[:4])}." for name, pages in partial.items()]
        affected = sorted({page for pages in absent_on.values() for page in pages})
        report("Browser protection headers are missing", " ".join(parts), "missing_security_headers", affected[0], advisory=True,
               missing_headers=sorted(absent_on), affected_urls=affected[:20], pages_by_header={name: pages[:20] for name, pages in absent_on.items()})
    weak = {page: names for page, names in weak_by_page.items() if names}
    if weak:
        reasons = sorted({name for names in weak.values() for name in names})
        report("The content security policy does not stop injected scripts", f"The policy allows {', '.join(reasons)} on {len(weak)} of {len(headers_by_page)} pages.",
               "weak_content_security_policy", next(iter(weak)), advisory=True, weaknesses=reasons, affected_urls=sorted(weak)[:20])
    for name, row in cookies.items():
        report(f"Cookie '{name}' lacks {', '.join(row['missing'])}", f"The response for {row['url']} sets this cookie without {', '.join(row['missing'])}.",
               "cookie_flags", row["url"], hint="medium" if row["session"] else "low", cookie_name=name, missing=row["missing"], **({} if row["session"] else {"advisory": True}))
    for (path, key), page in leaks.items():
        report(f"A link carries the secret '{key}' in its address", f"An address under {path} contains '{key}'. Addresses end up in logs, history and referrer headers.",
               "secret_in_address", page, param=key, path=path)
    for address in maps:
        report("A source map is public", f"{address} lets anyone read the original source of this script.", "public_source_map", address, hint="low", map_url=address)
    return findings, {
        "headers_checked": bool(headers_by_page), "missing_headers": sorted(absent_on), "document_headers": headers_by_page, "weak_policies": weak,
        "insecure_cookies": [{"cookie_name": name, "missing": row["missing"]} for name, row in cookies.items()],
        "query_leaks": [{"url": page, "param": key} for (_, key), page in leaks.items()], "exposed_source_maps": maps, "pages_unread": unread,
        "prompt_injections": len(injections),
    }
