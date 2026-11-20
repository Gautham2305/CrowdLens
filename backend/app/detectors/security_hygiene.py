"""Engine 9: Passive Security & Privacy Hygiene Engine (no active exploits)."""

from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qs, urljoin, urlparse

import httpx

from backend.app.agent.runtime import AgentSessionOutcome, CandidateFinding
from backend.app.security.ssrf import SSRFBlockedError, validate_and_pin_url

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

    async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
        for url in urls_to_check:
            if url in checked_urls:
                continue
            checked_urls.add(url)
            try:
                validate_and_pin_url(url)
            except SSRFBlockedError:
                continue

            # Check query strings for leaked tokens/secrets
            parsed = urlparse(url)
            qs = parse_qs(parsed.query)
            for qk in qs:
                if qk.lower() in SENSITIVE_QUERY_KEYS:
                    k = f"qleak|{parsed.path}|{qk.lower()}"
                    if k not in seen_keys:
                        seen_keys.add(k)
                        summary["query_leaks"].append({"url": url, "param": qk})
                        findings.append(
                            CandidateFinding(
                                category="security_hygiene",
                                engine="security_hygiene",
                                title=f"Sensitive parameter '{qk}' exposed in URL query string",
                                summary=f"URL {url} exposes sensitive credential/token parameter '{qk}' in browser history & Referer logs.",
                                provenance="measured",
                                severity_hint="medium",
                                confidence=0.96,
                                url=url,
                                step_index=None,
                                persona_id="detector:security_hygiene",
                                persona_name="Passive Security Hygiene Engine",
                                device_name="http",
                                modality="passive",
                                evidence_detail={"param": qk, "url": url},
                            )
                        )

            try:
                resp = await client.get(url)
            except Exception:
                continue

            lower_headers = {k.lower(): v for k, v in resp.headers.items()}
            if not summary["headers_checked"]:
                summary["headers_checked"] = True
                missing = [h for h in REQUIRED_SECURITY_HEADERS if h not in lower_headers]
                summary["missing_headers"] = missing
                if missing:
                    findings.append(
                        CandidateFinding(
                            category="security_hygiene",
                            engine="security_hygiene",
                            title=f"Missing passive security headers ({', '.join(missing[:3])})",
                            summary=f"HTTP response for {url} omitted recommended defensive headers: {', '.join(missing)}.",
                            provenance="measured",
                            severity_hint="medium",
                            confidence=0.99,
                            url=url,
                            step_index=None,
                            persona_id="detector:security_hygiene",
                            persona_name="Passive Security Hygiene Engine",
                            device_name="http",
                            modality="passive",
                            evidence_detail={"missing_headers": missing},
                        )
                    )

            # Cookie flags check
            for sc in resp.headers.get_list("set-cookie"):
                sc_l = sc.lower()
                missing_flags = []
                if "httponly" not in sc_l:
                    missing_flags.append("HttpOnly")
                if "samesite" not in sc_l:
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
                            summary["query_leaks"].append({"url": abs_link, "param": qk})
                            findings.append(
                                CandidateFinding(
                                    category="security_hygiene",
                                    engine="security_hygiene",
                                    title=f"Sensitive parameter '{qk}' exposed in link query string",
                                    summary=f"Link on {url} exposes sensitive '{qk}' parameter in URL: {abs_link}",
                                    provenance="measured",
                                    severity_hint="medium",
                                    confidence=0.96,
                                    url=abs_link,
                                    step_index=None,
                                    persona_id="detector:security_hygiene",
                                    persona_name="Passive Security Hygiene Engine",
                                    device_name="http",
                                    modality="passive",
                                    evidence_detail={"param": qk, "url": abs_link},
                                )
                            )

            for js_src in re.findall(r'<script[^>]+src=["\']([^"\']+)["\']', body_text):
                js_url = urljoin(url, js_src)
                try:
                    validate_and_pin_url(js_url)
                    js_resp = await client.get(js_url)
                except Exception:
                    continue
                m = re.search(r"//[#@]\s*sourceMappingURL=([^\s]+)", js_resp.text)
                if m:
                    map_url = urljoin(js_url, m.group(1).strip())
                    try:
                        validate_and_pin_url(map_url)
                        map_resp = await client.get(map_url)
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
