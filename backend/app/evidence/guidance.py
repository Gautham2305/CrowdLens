"""Say what is wrong, how to fix it and how to tell that it is fixed. One entry per cause, not per category."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

Severity = Literal["critical", "high", "medium", "low", "info"]
_ORDER: tuple[Severity, ...] = ("info", "low", "medium", "high", "critical")

# What the defect does to a visitor. The browser tool's own impact label is not a business severity.
BLOCKS, DEGRADES, COSMETIC = 3, 2, 1
_IMPACT = {
    "button-name": BLOCKS, "link-name": BLOCKS, "label": BLOCKS, "select-name": BLOCKS, "aria-input-field-name": BLOCKS,
    "aria-command-name": BLOCKS, "input-button-name": BLOCKS, "aria-toggle-field-name": BLOCKS, "unnamed_control": BLOCKS,
    "control_occluded": BLOCKS, "unresponsive_control": BLOCKS, "stuck_busy": BLOCKS, "keyboard_focus_dropped": BLOCKS,
    "keyboard_focus_trap": BLOCKS, "price_conflict": BLOCKS, "entitlement_not_granted": BLOCKS, "silent_decline": BLOCKS,
    "document-title": COSMETIC, "html-has-lang": COSMETIC, "target-size": COSMETIC, "focus_style_observation": COSMETIC,
}


def cause_of(category: str, detail: dict[str, Any]) -> str:
    cause = detail.get("rule_id") or detail.get("root_cause")
    if cause:
        return str(cause)
    if detail.get("pageerror") or detail.get("error"):
        return "uncaught_exception"
    if isinstance(detail.get("status"), int):
        return "failed_request"
    return category


def severity_of(category: str, detail: dict[str, Any], *, confirmed: bool, spread: int, routes: int, on_journey: bool) -> tuple[Severity, dict[str, Any]]:
    """Impact on the visitor, plus how widely it appears, plus whether it sits on a journey that a persona was given."""
    cause = cause_of(category, detail)
    impact = _IMPACT.get(cause, DEGRADES)
    if cause == "failed_request":
        impact = BLOCKS if int(detail.get("status") or 0) >= 500 or detail.get("resource_type") == "document" else DEGRADES
    if category == "security_hygiene":
        impact = DEGRADES if cause in {"prompt_injection", "secret_in_address"} or cause == "cookie_flags" else COSMETIC
    wide = spread >= 3 and spread >= 0.3 * max(1, routes)
    score = impact + (0.5 if wide else 0) + (1 if on_journey else 0)
    level = "critical" if score >= 4.5 else "high" if score >= 3.5 else "medium" if score >= 2 else "low"
    cap = "low" if detail.get("advisory") else "info" if detail.get("testing_limitation") else "critical" if confirmed else "medium"
    final = _ORDER[min(_ORDER.index(level), _ORDER.index(cap))]
    return final, {"rubric_version": "3", "cause": cause, "impact": {3: "blocks the task", 2: "degrades the task", 1: "cosmetic or minor"}[impact],
                   "affected_routes": spread, "routes_inspected": routes, "on_assigned_journey": on_journey, "uncapped": level,
                   "capped_by": None if final == level else "best practice" if detail.get("advisory") else "testing limitation" if detail.get("testing_limitation") else "not independently confirmed"}


def _at(detail: dict[str, Any]) -> str:
    return f"`{detail['selector']}`" if detail.get("selector") else "the cited element"


def _place(detail: dict[str, Any]) -> str:
    return {"reflow_320": "at 320px wide", "mobile_390": "at 390px wide", "tablet_768": "at 768px wide"}.get(str(detail.get("viewport")), "on desktop")


def _path(value: Any) -> str:
    return urlsplit(str(value or "")).path or "the request"


def recommendation(category: str, detail: dict[str, Any], standards: list[str]) -> dict[str, Any]:
    cause, at, place = cause_of(category, detail), _at(detail), _place(detail)
    in_engines = " and ".join({"webkit": "WebKit (Safari)"}.get(str(name), str(name).title()) for name in detail.get("engines") or [detail.get("engine")])
    culprit = detail.get("culprit") or {}
    error = str(detail.get("pageerror") or detail.get("error") or "")[:160]
    alert = str(detail.get("alert") or "")[:120]
    entries = {
        "button-name": (f"Give {at} a name that says what it does: visible text, or an aria-label when it shows only an icon.",
                        f"{at} has a non-empty name in the browser's accessibility tree."),
        "unnamed_control": (f"Give {at} a name that says what it does: visible text, or an aria-label when it shows only an icon.",
                            f"{at} has a non-empty name in the browser's accessibility tree."),
        "link-name": (f"Give the link {at} text that says where it goes. For an image link, set the image's alt text.",
                      f"{at} has a non-empty name in the browser's accessibility tree."),
        "label": (f"Connect a visible label to {at} with `for` and `id`, or wrap the field in its label. A placeholder is not a label.",
                  f"Clicking the label focuses {at}, and the field has a name in the accessibility tree."),
        "select-name": (f"Connect a visible label to the menu {at}.", f"{at} has a non-empty name in the accessibility tree."),
        "image-alt": (f"Describe the image {at} in its alt text, or set alt=\"\" if it is decoration.",
                      f"{at} has alt text, or is absent from the accessibility tree."),
        "color-contrast": (f"Raise the contrast of the text in {at}. {(detail.get('failure_summary') or '').split('Fix any of the following:')[-1].strip()}".strip(),
                           "Normal text reaches 4.5:1 against its background, and large text reaches 3:1."),
        "target-size": (f"Make {at} at least 24 by 24 CSS pixels {place}, or add space so that a 24px circle around it touches no other target.",
                        f"{at} measures 24 by 24 CSS pixels or passes the spacing rule {place}."),
        "document-title": ("Add a <title> that names this page and the site.", "The browser tab shows a title that is unique to the page."),
        "html-has-lang": ("Set the lang attribute on <html> to the page's language, for example lang=\"en\".", "<html> has a valid lang attribute."),
        "meta-viewport": ("Remove user-scalable=no and any maximum-scale below 2 from the viewport meta tag.", "The page can be zoomed to 200% on a phone."),
        "horizontal_overflow": (f"Let {at} shrink with its container {place}. It is {culprit.get('width', 'wider than the viewport')}px wide: replace a fixed width "
                                "with max-width: 100%, allow wrapping, or give wide tables and code their own scroll area.",
                                f"The {'dialog' if detail.get('container') else 'page'} does not scroll sideways {place}."),
        "control_occluded": (f"Keep `{detail.get('occluder')}` off {at} {place}. Reserve space for the {detail.get('occluder_kind', 'covering')} layer, "
                             "for example with padding equal to its height, or place it elsewhere on small screens.",
                             f"Every part of {at} can be seen and pressed {place}."),
        "failed_request": (f"Find out why {_path(detail.get('url') or detail.get('image_src'))} returns {detail.get('status')}. Fix the handler or the address, "
                           "and show the visitor a useful message if it can still fail.",
                           f"{_path(detail.get('url') or detail.get('image_src'))} no longer returns {detail.get('status')} when the page loads."),
        "broken_image_http_response": (f"Upload the image {_path(detail.get('image_src'))} again, or correct its address at {at}. The server answers with HTTP {detail.get('status')}.",
                                       f"{_path(detail.get('image_src'))} returns an image, and {at} shows it."),
        "focus_style_observation": (f"Tab to {at} and look for a clear focus mark. If you see none, add an outline of at least 2px for `:focus-visible`.",
                                    f"{at} shows a visible mark when the keyboard reaches it."),
        "uncaught_exception": (f"Handle the case that throws \"{error}\". Check the values that this code expects before it uses them.",
                               "The same steps finish without an uncaught error in the console."),
        "missing_fragment_target": (f"Add an element with id=\"{detail.get('target')}\", or point the link to a section that exists.",
                                    f"Following #{detail.get('target')} moves the page to that section."),
        "unresponsive_control": (f"Attach the missing behavior to {at}, or remove the control. If it is unavailable, disable it and say why.",
                                 f"Pressing {at} changes the page, opens something or explains why it cannot."),
        "stuck_busy": (f"Clear the loading state {at} when the request finishes, fails or times out, and offer a retry.",
                       f"{at} disappears within a few seconds, or is replaced by an error with a retry."),
        "alert_after_action": (f"The action shows \"{alert}\". Fix its cause, or tell the visitor what to do next.", "The action succeeds, or its message says how to recover."),
        "slow_largest_paint": ("Make the largest visible element available earlier: preload its image or font, send it in the first HTML and defer scripts that block rendering.",
                               f"The median of three loads is under {detail.get('threshold')} ms with the {str(detail.get('profile')).replace('_', ' ')} profile."),
        "layout_shift": ("Reserve space for images, embeds and late content by setting their width and height, and do not insert content above what is already shown.",
                         "The median layout shift is under 0.1."),
        "main_thread_blocked": ("Find the long script tasks in a performance trace of this page. Split them, or load that code only when it is needed.",
                                "The median blocking time is under 200 ms."),
        "slow_interaction": ("Show feedback first, then do the heavy work after the next paint, or move it to a worker.",
                             "The median time from the press to the next paint is under 200 ms."),
        "keyboard_focus_dropped": (f"Find the script that blurs {at} on focus and remove it. If the element is replaced, move focus to its replacement.",
                                   f"After Tab reaches {at}, focus stays there until the next Tab press."),
        "symbol_only_name": (f"Add an aria-label to {at} that says what it does, for example \"Settings\" or \"Close\".", f"{at} has a name made of words in the accessibility tree."),
        "placeholder_only_label": (f"Give {at} a visible label and connect it with `for` and `id`. Keep the placeholder for an example only.",
                                   f"The label stays visible while someone types in {at}, and clicking it focuses the field."),
        "keyboard_focus_trap": (f"Let Tab and Shift+Tab leave the group that holds {at}. If it is a dialog, close it with Escape and return focus to the control that opened it.",
                                "Pressing Tab repeatedly reaches every control on the page, and Escape closes an open dialog."),
        "price_conflict": (f"Decide which price of \"{detail.get('plan')}\" is right, and read it from one source on every page.",
                           f"Every page that shows \"{detail.get('plan')}\" states the same price for the same period."),
        "silent_decline": ("Show why the card was declined next to the card field, keep what the buyer typed and let them try another card.",
                           "A declined test card produces a message that screen readers announce."),
        "entitlement_not_granted": ("Trace the payment event from the provider to the account's plan. Grant the plan from the signed event, not from the return page.",
                                    f"After a successful test payment the page shows \"{detail.get('expected_text')}\"."),
        "cancellation_friction": ("Let people cancel in as few steps as it took to subscribe. One confirmation is enough.", "Cancelling takes at most two steps."),
        "missing_security_headers": (f"Send these headers on every page: {', '.join(detail.get('missing_headers') or [])}. Set them once at the proxy or framework level.",
                                     "Every listed address returns them."),
        "weak_content_security_policy": ("Replace inline scripts with files or nonces, then remove 'unsafe-inline', 'unsafe-eval' and wildcard hosts from script-src.",
                                         "The policy allows no inline script without a nonce or a hash."),
        "cookie_flags": (f"Set {', '.join(detail.get('missing') or [])} on the cookie \"{detail.get('cookie_name')}\".", "A fresh visit stores the cookie with these attributes."),
        "secret_in_address": (f"Move \"{detail.get('param')}\" out of the address: use a cookie, a header or a one-time code. Replace every value that was already exposed.",
                              f"No link or address carries \"{detail.get('param')}\"."),
        "public_source_map": ("Stop publishing source maps, or upload them only to your error tracker. This matters most if comments or paths reveal internals.",
                              f"{_path(detail.get('map_url'))} returns 404."),
        "prompt_injection": ("Find out who put this hidden instruction on the page and remove it. If users can submit content, strip hidden text from it.",
                             "The page holds no hidden text that addresses automated readers."),
        "friction_dead_click": (f"Make \"{detail.get('element')}\" respond, or stop it from looking like a control.{' ' + detail['suggestion'] if detail.get('suggestion') else ''}",
                                f"Pressing \"{detail.get('element')}\" gives visible feedback."),
        "friction_backtrack": (f"Check what people expect to find on {_path(detail.get('visited'))} and rename the link or add the missing information."
                               f"{' ' + detail['suggestion'] if detail.get('suggestion') else ''}", "Fewer visitors return at once from that page."),
        "engine_specific_error": (f"Reproduce the error in {in_engines} and replace the feature that this browser does not support.",
                                  "The page loads there without the error."),
        "engine_specific_layout": (f"Compare the element in {in_engines} with the other browsers and fix the rule that they read differently.",
                                   "The element has the same place and a similar size in every browser."),
        "degrades_under_smoke_load": ("Profile the slowest route in the results and add caching or a query index there first.", "The same smoke load stays within its thresholds."),
        "rating_missing_alternative": (f"Give {at} a text equivalent such as \"Rated 4 out of 5\".", f"{at} exposes its value in the accessibility tree."),
        "visual_heading_no_role": (f"If {at} introduces a section, use the matching heading element.", f"{at} appears in the page's heading outline."),
    }
    fix, done = entries.get(cause, (None, None))
    if fix is None and detail.get("help"):
        extra = " ".join(str(detail.get("failure_summary") or "").split())
        fix, done = f"{detail['help']} at {at}. {extra}".strip(), f"The {cause} check passes for {at}."
    if fix is None:
        general = {
            "performance": ("Load the largest visible element first, defer scripts that block rendering, and set image dimensions.",
                            "The median of three lab runs is within the threshold cited in the finding."),
            "security_hygiene": (f"Set the missing protections: {', '.join(detail.get('missing_headers') or detail.get('missing') or ['see the evidence'])}.",
                                 "A fresh response includes them."),
            "payments": ("Read the plan's price from one source on every page that shows it.", "Each page shows the same price for the same plan and period."),
            "cross_browser": ("Reproduce the difference in the named browser and replace the feature that it does not support.",
                              "The same steps give the same result in each browser."),
            "load": ("Profile the slowest endpoint in the results and add caching or a query index there first.", "The same load profile stays within its thresholds."),
        }.get(category, ("Open the cited page, repeat the recorded steps and compare the result with the evidence.", "The recorded symptom no longer appears."))
        fix, done = general
    return {"summary": fix, "acceptance": done, "standards": standards, "reference": detail.get("help_url"), "cause": cause}


def reproduction_steps(url: str, detail: dict[str, Any], recorded: list[dict[str, Any]] | None = None) -> list[str]:
    steps = [f"Open {url}" + (f" {_place(detail)}." if detail.get("viewport") else ".")]
    for step in (detail.get("recipe") or {}).get("steps", []):
        steps.append(f"Press the {step['role']} named \"{step['name']}\".")
    if detail.get("disclosure"):
        steps.append(f"Open the panel at `{detail['disclosure']}`.")
    for action in recorded or []:
        name = (action.get("locator_bundle") or {}).get("name") or (action.get("locator_bundle") or {}).get("css")
        steps.append(f"{str(action['action_type']).replace('_', ' ').capitalize()}{f' `{name}`' if name else ''}.")
    if detail.get("selector"):
        steps.append(f"Inspect `{detail['selector']}`.")
    return steps
