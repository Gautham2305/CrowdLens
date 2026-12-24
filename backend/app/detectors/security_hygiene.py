"""Engine 9: Passive Security & Privacy Hygiene Engine (no active exploits)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.security.http_client import http_origin, pinned_http_client
from backend.app.security.redactor import redact_evidence_url

REQUIRED_SECURITY_HEADERS = (
    "content-security-policy",
    "x-frame-options",
    "x-content-type-options",
    "referrer-policy",
)

SENSITIVE_QUERY_KEYS = {"token", "access_token", "api_key", "secret", "password", "auth", "jwt", "session"}


async def run_security_hygiene_engine(
    *,
    entry_url: str,
    discovered_states: list[dict[str, Any]],
    agent_outcomes: list[AgentSessionOutcome],
) -> tuple[list[CandidateFinding], dict[str, Any]]:
    """Audit passive HTTP headers, cookie flags, exposed source maps, URL secret leaks & prompt injections."""
    findings: list[CandidateFinding] = []
    seen_keys: set[str] = set()
    summary: dict[str, Any] = {
        "headers_checked": False,
        "missing_headers": [],
        "document_headers": {},
        "exposed_source_maps": [],
        "insecure_cookies": [],
        "query_leaks": [],
        "prompt_injections": 0,
    }

    # Include prompt-injection detections captured during browser agent sessions
    for o in agent_outcomes:
        for cf in o.candidate_findings:
            if cf.engine == "security_hygiene":
                k = f"inj|{cf.url}|{cf.title}"
                if k not in seen_keys:
                    seen_keys.add(k)
                    summary["prompt_injections"] += 1
                    findings.append(cf)

    urls_to_check = [entry_url] + [str(s["url"]) for s in discovered_states[:8]]
    checked_urls: set[str] = set()

    origin = http_origin(entry_url)
    async with pinned_http_client(entry_url, request_timeout=8.0) as client:
        for url in urls_to_check:
            if url in checked_urls:
                continue
            checked_urls.add(url)
            try:
                if http_origin(url) != origin:
                    continue
            except ValueError:
                continue

            # Check query strings for leaked tokens/secrets
            parsed = urlparse(url)
            display_url = redact_evidence_url(url)
            qs = parse_qs(parsed.query)
            for qk in qs:
                if qk.lower() in SENSITIVE_QUERY_KEYS:
                    k = f"qleak|{parsed.path}|{qk.lower()}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        summary["query_leaks"].append({"url": display_url, "param": qk})
                        findings.append(
                            CandidateFinding(
                                category="security_hygiene",
                                engine="security_hygiene",
                                title=f"Sensitive parameter '{qk}' exposed in URL query string",
                                summary=f"Route {display_url} exposes sensitive parameter '{qk}' in page URLs.",
                                provenance="measured",
                                severity_hint="medium",
                                confidence=0.96,
                                url=display_url,
                                step_index=None,
                                persona_id="detector:security_hygiene",
                                persona_name="Passive Security Hygiene Engine",
                                device_name="http",
                                modality="passive",
                                evidence_detail={"param": qk, "url": display_url},
                            )
                        )

            try:
                resp = await client.get(url)
            except Exception:
                continue
            if not resp.is_success:
                continue

            lower_headers = {k.lower(): v for k, v in resp.headers.items()}
            summary["document_headers"][display_url] = [h for h in REQUIRED_SECURITY_HEADERS if h not in lower_headers]
            summary["headers_checked"] = True
            missing = [h for h in REQUIRED_SECURITY_HEADERS if h not in lower_headers]
            summary["missing_headers"] = sorted(set(summary["missing_headers"]) | set(missing))
            if missing:
                findings.append(
                    CandidateFinding(
                        category="security_hygiene",
                        engine="security_hygiene",
                        title=f"Missing passive security headers ({', '.join(missing[:3])})",
                        summary=f"HTTP response for {display_url} omitted recommended defensive headers: {', '.join(missing)}.",
                        provenance="measured",
                        severity_hint="medium",
                        confidence=0.99,
                        url=display_url,
                        step_index=None,
                        persona_id="detector:security_hygiene",
                        persona_name="Passive Security Hygiene Engine",
                        device_name="http",
                        modality="passive",
                        evidence_detail={"missing_headers": missing, "advisory": True},
                    )
                )

            # Cookie flags check
            for sc in resp.headers.get_list("set-cookie"):
                sc_l = sc.lower()
                missing_flags = []
                attributes = {part.strip().split("=", 1)[0] for part in sc_l.split(";")[1:]}
                if parsed.scheme == "https" and "secure" not in attributes:
                    missing_flags.append("Secure")
                if "httponly" not in attributes:
                    missing_flags.append("HttpOnly")
                if "samesite" not in attributes:
                    missing_flags.append("SameSite")
                if missing_flags:
                    cname = sc.split("=", 1)[0].strip()
                    k = f"cookie|{cname}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        summary["insecure_cookies"].append({"cookie": cname, "missing": missing_flags})
                        findings.append(
                            CandidateFinding(
                                category="security_hygiene",
                                engine="security_hygiene",
                                title=f"Cookie '{cname}' missing {', '.join(missing_flags)} security flag(s)",
                                summary=f"Set-Cookie on {url} omitted {', '.join(missing_flags)}.",
                                provenance="measured",
                                severity_hint="medium",
                                confidence=0.98,
                                url=url,
                                step_index=None,
                                persona_id="detector:security_hygiene",
                                persona_name="Passive Security Hygiene Engine",
                                device_name="http",
                                modality="passive",
                                evidence_detail={"cookie": cname, "missing": missing_flags},
                            )
                        )

            # Check for query tokens in links on page AND exposed JS source maps
            body_text = resp.text
            for link_match in re.findall(r'href=["\']([^"\']+)["\']', body_text):
                abs_link = urljoin(url, link_match)
                lp = urlparse(abs_link)
                for qk in parse_qs(lp.query):
                    if qk.lower() in SENSITIVE_QUERY_KEYS:
                        k = f"qleak|{lp.path}|{qk.lower()}"
                        if k not in seen_keys:
                            seen_keys.add(k)
                            display_link = redact_evidence_url(abs_link)
                            summary["query_leaks"].append({"url": display_link, "param": qk})
                            findings.append(
                                CandidateFinding(
                                    category="security_hygiene",
                                    engine="security_hygiene",
                                    title=f"Sensitive parameter '{qk}' exposed in link query string",
                                    summary=f"Link on {display_url} exposes sensitive '{qk}' parameter at {display_link}.",
                                    provenance="measured",
                                    severity_hint="medium",
                                    confidence=0.96,
                                    url=display_link,
                                    step_index=None,
                                    persona_id="detector:security_hygiene",
                                    persona_name="Passive Security Hygiene Engine",
                                    device_name="http",
                                    modality="passive",
                                    evidence_detail={"param": qk, "url": display_link},
                                )
                            )

            for js_src in re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', body_text):
                js_url = urljoin(url, js_src)
                try:
                    if http_origin(js_url) != origin:
                        continue
                    js_resp = await client.get(js_url)
                except Exception:
                    continue
                m = re.search(r"//[#@]\s*sourceMappingURL=([^\s]+)", js_resp.text)
                if m:
                    map_url = urljoin(js_url, m.group(1).strip())
                    try:
                        if http_origin(map_url) != origin:
                            continue
                        map_resp = await client.get(map_url)
                        map_url = redact_evidence_url(map_url)
                        if map_resp.status_code == 200 and '"mappings"' in map_resp.text:
                            k = f"map|{map_url}"
                            if k not in seen_keys:
                                seen_keys.add(k)
                                summary["exposed_source_maps"].append(map_url)
                                findings.append(
                                    CandidateFinding(
                                        category="security_hygiene",
                                        engine="security_hygiene",
                                        title=f"Publicly exposed JavaScript source map ({urlparse(map_url).path})",
                                        summary=f"Production bundle exposed source map at {map_url}, revealing original source structure.",
                                        provenance="measured",
                                        severity_hint="high",
                                        confidence=0.99,
                                        url=map_url,
                                        step_index=None,
                                        persona_id="detector:security_hygiene",
                                        persona_name="Passive Security Hygiene Engine",
                                        device_name="http",
                                        modality="passive",
                                        evidence_detail={"map_url": map_url},
                                    )
                                )
                    except Exception:
                        continue

    return findings, summary
