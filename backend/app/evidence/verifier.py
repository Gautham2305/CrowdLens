"""Decide whether a claimed defect is real, with a mechanism that the detector does not use.

A detector that runs twice shows that a result repeats, not that it is right. Each check here reads the browser through the
DevTools protocol, through pixels or through a counterfactual, in a fresh session. No detector module may be imported, and a
detector cannot write a verdict. The verdict names its inputs, its observations and its session, and the run manifest signs it.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from itertools import zip_longest
from typing import Any, cast
from urllib.parse import parse_qsl, urldefrag, urljoin, urlsplit

from PIL import Image, ImageChops, ImageDraw
from playwright.async_api import Error as BrowserError

from backend.app.browser.network import resource_identity
from backend.app.browser.pool import BrowserSessionSpec, get_browser_pool
from backend.app.browser.resources import BrowserCapacityError
from backend.app.security.redactor import redact_text
from backend.app.security.ssrf import destination_in_scope

KIND = "verdict_v3"
STATUSES = ("independently_verified", "contradicted", "unconfirmed", "policy_blocked", "unsupported", "budget_exhausted")
MAX_SESSIONS = 28
SECONDS = 150.0
VIEWPORTS = {"reflow_320": (320, 640, True), "mobile_390": (390, 844, True), "tablet_768": (768, 1024, True),
             "desktop_1440": (1440, 900, False)}
NAME_RULES = {"button-name", "link-name", "label", "aria-input-field-name", "aria-command-name", "aria-toggle-field-name", "select-name",
              "input-button-name", "input-image-alt", "image-alt", "role-img-alt", "svg-img-alt", "frame-title"}
TARGETS = "a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=checkbox],[role=radio],[role=switch],[role=tab],[role=menuitem]"


@dataclass(frozen=True)
class Claim:
    """One occurrence of a defect, in the terms that an oracle needs."""

    identity: str
    url: str
    kind: str
    engine: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Look:
    """What an oracle may use: a fresh page, the protocol connection and what the network did."""

    session: Any
    claim: Claim
    responses: list[dict[str, Any]]
    exceptions: list[str]

    @property
    def page(self):
        return self.session.page

    @property
    def cdp(self):
        return self.session.cdp


Verdict = tuple[str, dict[str, Any]]


def claim_kind(category: str, detail: dict[str, Any]) -> str | None:
    """Name the oracle for a candidate. Anything else stays a candidate, whatever its detector believes."""
    rule, cause = detail.get("rule_id"), detail.get("root_cause")
    if rule in NAME_RULES or cause == "unnamed_control":
        return "accessible_name"
    fixed = {"color-contrast": "contrast", "target-size": "target_size", "document-title": "document_title", "html-has-lang": "page_language",
             "meta-viewport": "zoom_disabled"}
    if rule in fixed:
        return fixed[rule]
    if cause in {"symbol_only_name", "placeholder_only_label", "keyboard_focus_trap", "keyboard_focus_dropped", "price_conflict", "cookie_flags", "public_source_map", "secret_in_address"}:
        return cause
    if cause in {"horizontal_overflow", "control_occluded", "missing_fragment_target", "unresponsive_control", "stuck_busy", "alert_after_action"}:
        return cause
    if category == "functional" and isinstance(detail.get("status"), int) and detail["status"] >= 400:
        return "failed_request"
    if category == "functional" and (detail.get("pageerror") or cause == "uncaught_exception"):
        return "uncaught_exception"
    return None


# --- Reading the page through the protocol -------------------------------------------------------------------------------------------


async def _node(cdp, selector: str | None) -> int | None:
    if not isinstance(selector, str) or not 1 <= len(selector) <= 400:
        return None
    root = (await cdp.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
    found = (await cdp.send("DOM.querySelectorAll", {"nodeId": root, "selector": selector}))["nodeIds"]
    return found[0] if len(found) == 1 else None


async def _box(cdp, node: int) -> tuple[float, float, float, float] | None:
    try:
        quad = (await cdp.send("DOM.getBoxModel", {"nodeId": node}))["model"]["border"]
    except BrowserError:
        return None
    xs, ys = quad[0::2], quad[1::2]
    return min(xs), min(ys), max(xs), max(ys)


async def _style(cdp, node: int) -> dict[str, str]:
    rows = (await cdp.send("CSS.getComputedStyleForNode", {"nodeId": node}))["computedStyle"]
    return {row["name"]: row["value"] for row in rows}


async def _attributes(cdp, node: int) -> dict[str, str]:
    flat = (await cdp.send("DOM.getAttributes", {"nodeId": node}))["attributes"]
    return dict(zip(flat[0::2], flat[1::2], strict=True))


async def _ax(cdp, node: int) -> dict[str, Any]:
    nodes = (await cdp.send("Accessibility.getPartialAXTree", {"nodeId": node, "fetchRelatives": False}))["nodes"]
    return nodes[0] if nodes else {}


async def _pixels(page, clip: tuple[float, float, float, float]) -> Image.Image | None:
    view = page.viewport_size or {"width": 1440, "height": 900}
    left, top = max(0, clip[0]), max(0, clip[1])
    right, bottom = min(view["width"], clip[2]), min(view["height"], clip[3])
    if right - left < 2 or bottom - top < 2:
        return None
    data = await page.screenshot(type="png", animations="disabled", caret="hide",
                                 clip={"x": left, "y": top, "width": right - left, "height": bottom - top})
    return Image.open(io.BytesIO(data)).convert("RGB")


# What a picture could show of a person: values in fields, embedded documents, and page text, which Python then judges.
PRIVATE_AREAS = """([left, top, right, bottom]) => {
  const inside = r => r.width > 0 && r.height > 0 && r.right > left && r.left < right && r.bottom > top && r.top < bottom;
  const box = r => [r.left, r.top, r.right, r.bottom];
  const hidden = [], words = [], roots = [document];
  for (const root of roots) {
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) roots.push(el.shadowRoot);
      const field = el.matches('input:not([type=button],[type=submit],[type=reset],[type=checkbox],[type=radio],[type=image]),textarea,[contenteditable]:not([contenteditable=false])');
      if ((field && (el.value || el.isContentEditable)) || el.matches('select,iframe,video,canvas,object,embed')) {
        const r = el.getBoundingClientRect();
        if (inside(r)) hidden.push(box(r));
      }
    }
    const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      const text = walk.currentNode.textContent;
      if (!text.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(walk.currentNode);
      const rects = [...range.getClientRects()].filter(inside).map(box);
      if (rects.length) words.push([text.slice(0, 5000), rects, walk.currentNode.parentElement?.closest('p,li,td,dd,dt,label,a,span,div')?.textContent.slice(0, 5000) || text]);
    }
  }
  return {hidden, words};
}"""


async def _cover_private(page, view: Image.Image, left: float, top: float) -> None:
    """Paint over every place where the picture could show a person's data. Text inside an image is not recognised."""
    found = await page.evaluate(PRIVATE_AREAS, [left, top, left + view.width, top + view.height])
    areas = list(found["hidden"])
    for text, rects, around in found["words"]:
        # An address that is split over several elements only shows itself in the text around them.
        if redact_text(text) != text or (len(around) < 200 and redact_text(around) != around):
            areas += rects
    draw = ImageDraw.Draw(view)
    for x0, y0, x1, y1 in areas:
        corners = [max(0, x0 - left - 1), max(0, y0 - top - 1), min(view.width, x1 - left + 1), min(view.height, y1 - top + 1)]
        if corners[2] > corners[0] and corners[3] > corners[1]:
            draw.rectangle(corners, fill="#5b6472")


async def picture_of(session, selector: str) -> bytes | None:
    """The element with a little of the page around it, outlined, taken in a signed-out browser. Personal data is painted over."""
    await session.page.locator(selector).first.scroll_into_view_if_needed(timeout=1500)
    box = await session.page.locator(selector).first.bounding_box(timeout=1500)
    if not box:
        return None
    left, top = max(0, box["x"] - 90), max(0, box["y"] - 70)
    view = await _pixels(session.page, (left, top, min(left + 760, box["x"] + box["width"] + 90), min(top + 460, box["y"] + box["height"] + 70)))
    if view is None:
        return None
    await _cover_private(session.page, view, left, top)
    ImageDraw.Draw(view).rectangle([max(0, box["x"] - left - 3), max(0, box["y"] - top - 3), min(view.width - 1, box["x"] - left + box["width"] + 3),
                                    min(view.height - 1, box["y"] - top + box["height"] + 3)], outline="#d11a2a", width=2)
    out = io.BytesIO()
    view.save(out, format="PNG", optimize=True)
    return out.getvalue()


async def _content_width(cdp) -> tuple[float, float]:
    metrics = await cdp.send("Page.getLayoutMetrics")
    # A phone zooms out until wide content fits, and then its layout viewport is as wide as that content. The width that the
    # page was laid out for stays with the root element.
    root = (await cdp.send("Runtime.evaluate", {"expression": "document.documentElement.clientWidth", "returnByValue": True}))["result"].get("value")
    view = metrics["cssLayoutViewport"]["clientWidth"]
    return metrics["cssContentSize"]["width"], min(view, root) if root else view


# --- Oracles -------------------------------------------------------------------------------------------------------------------------


async def accessible_name(look: Look) -> Verdict:
    """Chromium's own accessibility tree, which assistive technology reads."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    box = await _box(look.cdp, node)
    if box is None or box[2] - box[0] <= 0 or box[3] - box[1] <= 0:
        return "unconfirmed", {"reason": "not_rendered"}
    ax = await _ax(look.cdp, node)
    role, name = (ax.get("role") or {}).get("value"), (ax.get("name") or {}).get("value")
    seen = {"role": role, "ignored": ax.get("ignored"), "name_present": bool(isinstance(name, str) and name.strip())}
    if ax.get("ignored") is not False or role in {None, "none", "presentation", "generic"}:
        return "unconfirmed", seen
    if isinstance(name, str) and name.strip():
        return "contradicted", seen
    properties = {item["name"]: item["value"].get("value") for item in ax.get("properties", [])}
    return ("unconfirmed", {**seen, "disabled": True}) if properties.get("disabled") else ("independently_verified", seen)


async def symbol_only_name(look: Look) -> Verdict:
    """The name that assistive technology receives has no letter and no digit in it."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None or await _box(look.cdp, node) is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    ax = await _ax(look.cdp, node)
    name = str((ax.get("name") or {}).get("value") or "").strip()
    if ax.get("ignored") is not False or not name:
        return "unconfirmed", {"ignored": ax.get("ignored")}
    readable = any(character.isalnum() for character in name + str((ax.get("description") or {}).get("value") or ""))
    return ("contradicted" if readable else "independently_verified"), {"name": name[:20]}


async def placeholder_only_label(look: Look) -> Verdict:
    """Chromium says where the field's name came from."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None or await _box(look.cdp, node) is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    name = (await _ax(look.cdp, node)).get("name") or {}
    used = [source["type"] for source in name.get("sources", []) if (source.get("value") or {}).get("value") and not source.get("superseded")]
    if not used:
        return "unconfirmed", {"reason": "no_name_source"}
    return ("independently_verified" if used == ["placeholder"] else "contradicted"), {"named_by": used}


def _luminance(color: tuple[int, ...]) -> float:
    parts = [value / 255 for value in color[:3]]
    red, green, blue = (value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4 for value in parts)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast_ratio(first: tuple[int, ...], second: tuple[int, ...]) -> float:
    light, dark = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


async def contrast(look: Look) -> Verdict:
    """The painted background from a screenshot, against the color that the style engine resolved for the text."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    with contextlib.suppress(BrowserError):
        await look.cdp.send("DOM.scrollIntoViewIfNeeded", {"nodeId": node})
    box, style = await _box(look.cdp, node), await _style(look.cdp, node)
    parsed = re.fullmatch(r"rgba?\((\d+), (\d+), (\d+)(?:, ([\d.]+))?\)", style.get("color", ""))
    image = await _pixels(look.page, box) if box else None
    if image is None or not parsed or style.get("opacity") != "1" or style.get("text-shadow", "none") != "none":
        return "unconfirmed", {"reason": "unreadable_text_paint"}
    counts: Counter[tuple[int, int, int]] = Counter(cast(Any, image).get_flattened_data())
    background, area = counts.most_common(1)[0]
    share, alpha = area / (image.width * image.height), float(parsed[4] or 1)
    text = tuple(round(int(parsed[i + 1]) * alpha + background[i] * (1 - alpha)) for i in range(3))
    if share < 0.35 or background == text:
        return "unconfirmed", {"reason": "uneven_background", "background_share": round(share, 2)}
    size, weight = float(style["font-size"].removesuffix("px")), int(float(style.get("font-weight", "400")))
    needed = 3.0 if size >= 24 or size >= 18.66 and weight >= 700 else 4.5
    ratio = contrast_ratio(text, background)
    seen = {"text": text, "background": background, "ratio": round(ratio, 2), "required": needed}
    # Leave a margin for rounding, so that a borderline pair is neither confirmed nor rejected.
    return ("independently_verified" if ratio < needed - 0.05 else "contradicted" if ratio > needed + 0.05 else "unconfirmed"), seen


async def target_size(look: Look) -> Verdict:
    """WCAG 2.5.8 measured from layout boxes: under 24 by 24 CSS pixels and without the spacing exception."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    box = await _box(look.cdp, node) if node else None
    if node is None or box is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    width, height = box[2] - box[0], box[3] - box[1]
    if width >= 24 and height >= 24:
        return "contradicted", {"width": round(width, 1), "height": round(height, 1)}
    style = await _style(look.cdp, node)
    if style.get("display") == "inline":
        # A link inside a sentence is exempt. Deciding whether this is a sentence needs a person.
        return "unconfirmed", {"reason": "possible_inline_exception", "width": round(width, 1), "height": round(height, 1)}
    root = (await look.cdp.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
    peers = (await look.cdp.send("DOM.querySelectorAll", {"nodeId": root, "selector": TARGETS}))["nodeIds"][:300]
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    for peer in peers:
        if peer == node or (other := await _box(look.cdp, peer)) is None:
            continue
        if other[0] <= box[0] and other[1] <= box[1] and other[2] >= box[2] and other[3] >= box[3]:
            continue
        near = (max(other[0], min(x, other[2])) - x) ** 2 + (max(other[1], min(y, other[3])) - y) ** 2 < 12 ** 2
        small = other[2] - other[0] < 24 or other[3] - other[1] < 24
        circles = small and ((other[0] + other[2]) / 2 - x) ** 2 + ((other[1] + other[3]) / 2 - y) ** 2 < 24 ** 2
        if near or circles:
            return "independently_verified", {"width": round(width, 1), "height": round(height, 1), "crowded": True}
    return "contradicted", {"width": round(width, 1), "height": round(height, 1), "crowded": False}


async def document_title(look: Look) -> Verdict:
    entry = (await look.cdp.send("Page.getNavigationHistory"))
    title = entry["entries"][entry["currentIndex"]]["title"].strip()
    # The browser shows the address when a page supplies no title.
    bare = not title or title.rstrip("/") in {look.page.url.rstrip("/"), look.page.url.split("://", 1)[-1].rstrip("/")}
    return ("independently_verified" if bare else "contradicted"), {"browser_title_supplied": not bare}


async def page_language(look: Look) -> Verdict:
    node = await _node(look.cdp, "html")
    attributes = await _attributes(look.cdp, node) if node else {}
    given = (attributes.get("lang") or attributes.get("xml:lang") or "").strip()
    return ("contradicted" if given else "independently_verified"), {"lang": given[:20]}


async def zoom_disabled(look: Look) -> Verdict:
    node = await _node(look.cdp, "meta[name=viewport]")
    content = (await _attributes(look.cdp, node)).get("content", "") if node else ""
    pairs = dict(re.findall(r"(?<![\w-])([\w-]+)\s*=\s*([\w.]+)", content.lower()))
    with contextlib.suppress(ValueError):
        if pairs.get("user-scalable") in {"no", "0"} or float(pairs.get("maximum-scale", 10)) < 2:
            return "independently_verified", {"content": content[:160]}
    return "contradicted" if node else "unconfirmed", {"content": content[:160]}


async def horizontal_overflow(look: Look) -> Verdict:
    """The compositor's content size, then a counterfactual: the page fits once the named element is gone."""
    if look.claim.detail.get("container"):
        return await _overflowing_container(look)
    content, view = await _content_width(look.cdp)
    if content <= view + 2:
        return "contradicted", {"content_width": round(content), "viewport_width": round(view)}
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    box = await _box(look.cdp, node) if node else None
    seen = {"content_width": round(content), "viewport_width": round(view)}
    if box is None or box[2] <= view + 2:
        return "unconfirmed", {**seen, "reason": "named_element_fits"}
    await look.cdp.send("DOM.setAttributeValue", {"nodeId": node, "name": "style", "value": "display:none !important"})
    without, _ = await _content_width(look.cdp)
    seen["content_width_without_element"] = round(without)
    return ("independently_verified" if without < content - 2 else "unconfirmed"), seen


async def _overflowing_container(look: Look) -> Verdict:
    node, holder = await _node(look.cdp, look.claim.detail.get("selector")), await _node(look.cdp, look.claim.detail["container"])
    inner = await _box(look.cdp, node) if node else None
    outer = await _box(look.cdp, holder) if holder else None
    if holder is None or inner is None or outer is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    scrolls = (await _style(look.cdp, holder)).get("overflow-x")
    seen = {"content_right": round(inner[2]), "container_right": round(outer[2]), "overflow_x": scrolls}
    return ("independently_verified" if inner[2] > outer[2] + 2 and scrolls != "visible" else "contradicted"), seen


async def control_occluded(look: Look) -> Verdict:
    """Hide the covering element. If the control's pixels change, the control was painted over."""
    detail = look.claim.detail
    node, cover = await _node(look.cdp, detail.get("selector")), await _node(look.cdp, detail.get("occluder"))
    if node is None or cover is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    await look.cdp.send("DOM.scrollIntoViewIfNeeded", {"nodeId": node})
    box = await _box(look.cdp, node)
    before = await _pixels(look.page, box) if box else None
    if box is None or before is None:
        return "unconfirmed", {"reason": "outside_viewport"}
    await look.cdp.send("DOM.setAttributeValue", {"nodeId": cover, "name": "style", "value": "visibility:hidden !important"})
    after = await _pixels(look.page, await _box(look.cdp, node) or box)
    if after is None or after.size != before.size:
        return "unconfirmed", {"reason": "layout_moved"}
    difference = ImageChops.difference(before, after).convert("L").point([255 if value > 12 else 0 for value in range(256)])
    changed = difference.histogram()[255] / (before.width * before.height)
    status = "independently_verified" if changed >= 0.25 else "contradicted" if changed == 0 else "unconfirmed"
    return status, {"control_pixels_changed": round(changed, 3)}


async def failed_request(look: Look) -> Verdict:
    """The protocol's network log in a fresh session, not the detector's response listener."""
    wanted, status = look.claim.detail.get("resource_id"), look.claim.detail["status"]
    rows = [row for row in look.responses if row["identity"] == wanted] if wanted else [
        row for row in look.responses if row["path"] == urlsplit(look.claim.detail.get("url") or look.claim.detail.get("image_src") or "").path]
    if not rows:
        return "unconfirmed", {"reason": "request_not_repeated"}
    failed = [row["status"] for row in rows if row["status"] >= 400]
    seen = {"statuses": [row["status"] for row in rows][:6]}
    return ("independently_verified" if status in failed else "unconfirmed" if failed else "contradicted"), seen


def error_identity(text: str) -> str:
    """The error's class and message without the parts that change between visits."""
    first = str(text).strip().splitlines()[0] if str(text).strip() else ""
    first = re.sub(r"^Uncaught (?:\(in promise\) )?", "", first)
    return re.sub(r"https?://\S+|\b[0-9a-f]{8,}\b|\d+", "#", first)[:200]


async def uncaught_exception(look: Look) -> Verdict:
    wanted = error_identity(look.claim.detail.get("pageerror") or look.claim.detail.get("error") or "")
    seen = [error_identity(text) for text in look.exceptions]
    bare = wanted.split(": ", 1)[-1]
    hit = any(text == wanted or bare and text.split(": ", 1)[-1] == bare for text in seen)
    return ("independently_verified" if hit else "unconfirmed"), {"exceptions": len(seen), "same_error": hit}


async def missing_fragment_target(look: Look) -> Verdict:
    """The document tree has no such id, and following the address neither scrolls nor changes the page."""
    target = str(look.claim.detail.get("target") or "")
    if not target:
        return "unsupported", {}
    quoted = json.dumps(target)
    root = (await look.cdp.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
    present = (await look.cdp.send("DOM.querySelectorAll", {"nodeId": root, "selector": f"[id={quoted}],a[name={quoted}]"}))["nodeIds"]
    if present:
        return "contradicted", {"target_present": True}
    before = await look.page.screenshot(type="png", animations="disabled", caret="hide")
    await look.page.goto(urljoin(urldefrag(look.page.url).url, "#" + target))
    await look.page.wait_for_timeout(300)
    scrolled = (await look.cdp.send("Page.getLayoutMetrics"))["cssVisualViewport"]["pageY"]
    same = _same_picture(before, await look.page.screenshot(type="png", animations="disabled", caret="hide"))
    return ("independently_verified" if same and scrolled == 0 else "contradicted"), {"scrolled": round(scrolled), "same_pixels": same}


def _same_picture(first: bytes, second: bytes) -> bool:
    one, two = (Image.open(io.BytesIO(data)).convert("RGB") for data in (first, second))
    return one.size == two.size and ImageChops.difference(one, two).getbbox() is None


async def unresponsive_control(look: Look) -> Verdict:
    """Press the control with raw input. Compare pixels, the accessibility tree, the address and the network."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None:
        return "unconfirmed", {"reason": "element_not_unique"}
    await look.cdp.send("DOM.scrollIntoViewIfNeeded", {"nodeId": node})
    box = await _box(look.cdp, node)
    if box is None:
        return "unconfirmed", {"reason": "not_rendered"}
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    await look.page.mouse.move(x, y)
    await look.page.wait_for_timeout(200)

    async def tree() -> str:
        nodes = (await look.cdp.send("Accessibility.getFullAXTree"))["nodes"]
        rows = [((n.get("role") or {}).get("value"), (n.get("name") or {}).get("value"),
                 [(p["name"], p["value"].get("value")) for p in n.get("properties", []) if p["name"] != "focused"]) for n in nodes if not n.get("ignored")]
        return hashlib.sha256(json.dumps(rows, default=str).encode()).hexdigest()

    address, sent, before, structure = look.page.url, len(look.responses), await look.page.screenshot(type="png", caret="hide"), await tree()
    look.session.spec.action_documents = set()
    thrown, events = len(look.exceptions), len(look.session.resources.since(0))
    for event in ("mousePressed", "mouseReleased"):
        await look.cdp.send("Input.dispatchMouseEvent", {"type": event, "x": x, "y": y, "button": "left", "clickCount": 1})
    await look.page.wait_for_timeout(1500)
    # Only what follows the press counts. The page may have failed or been limited before it.
    refused = any(event.reason for event in look.session.resources.since(0)[events:])
    seen = {"address_changed": look.page.url != address, "requests": len(look.responses) - sent, "tree_changed": await tree() != structure,
            "exceptions": len(look.exceptions) - thrown, "refused_by_policy": refused}
    if refused:
        return "policy_blocked", seen
    if any(seen.values()):
        return "contradicted", seen
    # A focus ring is painted around the control. Anything outside that ring counts as a response.
    after = await look.page.screenshot(type="png", caret="hide")
    one, two = (Image.open(io.BytesIO(data)).convert("RGB") for data in (before, after))
    changed = ImageChops.difference(one, two).getbbox() if one.size == two.size else (0, 0, *two.size)
    inside = changed is None or (changed[0] >= box[0] - 8 and changed[1] >= box[1] - 8 and changed[2] <= box[2] + 8 and changed[3] <= box[3] + 8)
    if not inside:
        return "contradicted", {**seen, "pixels_changed_elsewhere": True}
    # Doing nothing can be right, for example "Clear" on an empty form. Only a control that nothing listens to is certainly dead.
    listens = await _may_respond(look.cdp, node)
    return ("unconfirmed" if listens else "independently_verified"), {**seen, "pixels_changed_elsewhere": False, "possible_handler": listens}


ACTIVATION = {"click", "mousedown", "mouseup", "pointerdown", "pointerup", "touchstart", "touchend", "submit", "change", "input"}
OWN_BEHAVIOR = """function () {
  const node = this.closest('button,a,input,summary,[role]') || this;
  if (node.matches('a[href],summary,input,select,[popovertarget],[commandfor],[formaction],[command]')) return 'native';
  if (node.matches('button') && node.type !== 'button' && node.form) return 'native';
  for (let el = this; el; el = el.parentElement) {
    if (el.getAttributeNames().some(name => /^(on(click|mouse|pointer|touch|submit)|@click|x-on:|v-on:|hx-|data-(bs-)?(toggle|action|dismiss|controller)|ng-click|wire:|jsaction)/i.test(name))) return 'attribute';
    const props = Object.keys(el).find(key => key.startsWith('__reactProps$') || key.startsWith('__reactEventHandlers$'));
    if (props && Object.entries(el[props]).some(([name, value]) => /^on(Click|Mouse|Pointer|Touch|Submit|Change)/.test(name) && value)) return 'react';
    if (Object.keys(el).some(key => /^(__click|_vei|__vnode|__listeners|jQuery)/.test(key))) return 'framework';
  }
  const root = [...document.querySelectorAll('*')].some(el => Object.keys(el).some(key => key.startsWith('__reactContainer$') || key === '_reactRootContainer'));
  return root ? 'react_root' : '';
}"""


async def _may_respond(cdp, node: int) -> str:
    """Name the thing that could react to a press, or return an empty string when Chromium knows of none."""
    found = (await cdp.send("DOM.resolveNode", {"nodeId": node}))["object"]["objectId"]
    own = (await cdp.send("Runtime.callFunctionOn", {"objectId": found, "functionDeclaration": OWN_BEHAVIOR, "returnByValue": True}))["result"].get("value")
    if own and own != "react_root":
        return own
    current: str | None = found
    while current:
        kind = (await cdp.send("Runtime.callFunctionOn", {"objectId": current, "functionDeclaration":
            "function(){return this===window?'window':this===document?'document':this.nodeType===1?'element':'other'}", "returnByValue": True}))["result"].get("value")
        listeners = (await cdp.send("DOMDebugger.getEventListeners", {"objectId": current}))["listeners"]
        # React listens at its container for every control, so its own record of handlers decides there.
        if any(row["type"] in ACTIVATION for row in listeners) and not (own == "react_root" and kind == "element"):
            return f"{kind}_listener"
        parent = (await cdp.send("Runtime.callFunctionOn", {"objectId": current, "functionDeclaration":
            "function(){return this===window?null:this===document?window:(this.parentNode||this.host||null)}"}))["result"]
        current = parent.get("objectId")
    return ""


async def stuck_busy(look: Look) -> Verdict:
    """The named region still reports that it is busy, and still looks the same, well past any reasonable wait."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None:
        return "contradicted", {"reason": "indicator_gone"}
    await look.page.wait_for_timeout(8500)
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    box = await _box(look.cdp, node) if node else None
    refused = any(event.reason for event in look.session.resources.since(0))
    if refused:
        return "policy_blocked", {"refused_by_policy": True}
    return ("independently_verified" if box else "contradicted"), {"still_shown_after_ms": 8500 if box else 0}


async def alert_after_action(look: Look) -> Verdict:
    nodes = (await look.cdp.send("Accessibility.getFullAXTree"))["nodes"]
    wanted = " ".join(str(look.claim.detail.get("alert") or "").split())
    children = {node["nodeId"]: node for node in nodes}

    def text(node: dict[str, Any]) -> str:
        own = (node.get("name") or {}).get("value") if (node.get("role") or {}).get("value") == "StaticText" else ""
        return " ".join(filter(None, [own, *(text(children[c]) for c in node.get("childIds", []) if c in children)]))

    alerts = [" ".join(text(node).split()) for node in nodes if not node.get("ignored") and (node.get("role") or {}).get("value") == "alert"]
    return ("independently_verified" if wanted and any(wanted in value for value in alerts) else "unconfirmed"), {"alerts": len(alerts)}


async def _focused(cdp) -> int | None:
    """The element that Chromium's accessibility tree calls focused, by its stable node id."""
    for node in (await cdp.send("Accessibility.getFullAXTree"))["nodes"]:
        focused = any(item["name"] == "focused" and (item["value"] or {}).get("value") for item in node.get("properties", []))
        if focused and (node.get("role") or {}).get("value") != "RootWebArea":
            return node.get("backendDOMNodeId")
    return None


async def _key(cdp, key: str, code: int, modifiers: int = 0) -> None:
    for kind in ("keyDown", "keyUp"):
        await cdp.send("Input.dispatchKeyEvent", {"type": kind, "key": key, "code": key, "windowsVirtualKeyCode": code, "modifiers": modifiers})


async def keyboard_focus_trap(look: Look) -> Verdict:
    """Put focus on the control, then try Tab, Shift+Tab and Escape. A trap is a small set of controls that none of them leaves."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None:
        return "unconfirmed", {"reason": "control_not_found"}
    reachable = {row.get("backendDOMNodeId") for row in (await look.cdp.send("Accessibility.getFullAXTree"))["nodes"]
                 if any(item["name"] == "focusable" and (item["value"] or {}).get("value") for item in row.get("properties", []))
                 and (row.get("role") or {}).get("value") != "RootWebArea"}
    await look.cdp.send("DOM.focus", {"nodeId": node})
    visited: set[int | None] = {await _focused(look.cdp)}
    for key, code, shift, times in (("Tab", 9, 0, 6), ("Tab", 9, 8, 6), ("Escape", 27, 0, 1), ("Tab", 9, 0, 4)):
        for _ in range(times):
            await _key(look.cdp, key, code, shift)
            visited.add(await _focused(look.cdp))
    seen = {"controls_reached": len(visited), "controls_on_page": len(reachable)}
    if None in visited or len(visited) > 3 or len(reachable - visited) < 2:
        return "contradicted", seen
    modal = await look.page.evaluate("s => !!document.querySelector(s)?.closest('dialog:modal,[aria-modal=true]')", look.claim.detail["selector"])
    # A modal may hold focus on purpose, when it offers a way out that this check did not press.
    return ("unconfirmed" if modal else "independently_verified"), {**seen, "inside_modal": modal}


async def keyboard_focus_dropped(look: Look) -> Verdict:
    """Focus the control through the protocol and ask the accessibility tree, a moment later, who has focus."""
    node = await _node(look.cdp, look.claim.detail.get("selector"))
    if node is None:
        return "unconfirmed", {"reason": "control_not_found"}
    wanted = (await look.cdp.send("DOM.describeNode", {"nodeId": node}))["node"]["backendNodeId"]
    await look.cdp.send("DOM.focus", {"nodeId": node})
    await look.page.wait_for_timeout(250)
    holder = await _focused(look.cdp)
    if holder == wanted:
        return "contradicted", {"kept_focus": True}
    return ("independently_verified" if holder is None else "unconfirmed"), {"kept_focus": False, "moved_elsewhere": holder is not None}


async def price_conflict(look: Look) -> Verdict:
    """Read each page through the accessibility tree and look for the plan's name and its stated price."""
    rows, shown, digits = look.claim.detail.get("prices") or [], [], ""
    plan = " ".join(str(look.claim.detail.get("plan") or "").split()).casefold()
    for row in rows[:4]:
        await look.page.goto(row["url"], wait_until="load", timeout=12_000)
        names = " | ".join(" ".join(str((node.get("name") or {}).get("value") or "").split())
                           for node in (await look.cdp.send("Accessibility.getFullAXTree"))["nodes"] if not node.get("ignored"))
        digits = re.sub(r"(?<=\d)[\s,.\u00a0](?=\d{3}(?!\d))", "", names).replace(",", ".")
        amount = f"{row['amount']:g}"
        shown.append(bool(plan and plan in names.casefold() and re.search(rf"(?<![\d.]){re.escape(amount)}(?:\.0+|0)?(?![\d]|\.\d)", digits)))
    if look.claim.detail.get("link") and len(rows) == 2 and shown[0]:
        # The page behind the link has its own wording, so ask only that it shows its amount and never the promised one.
        first, second = (re.search(rf"(?<![\d.]){re.escape(f'{row["amount"]:g}')}(?:\.0+|0)?(?![\d]|\.\d)", digits) for row in rows)
        shown[1] = bool(second and not first)
    distinct = len({row["amount"] for row in rows[:4]})
    return ("independently_verified" if distinct > 1 and len(shown) > 1 and all(shown) else "unconfirmed"), {"pages_that_show_the_price": sum(shown), "pages": len(shown)}


async def cookie_flags(look: Look) -> Verdict:
    """The browser's own cookie store, not the text of a response header."""
    stored = [row for row in (await look.cdp.send("Network.getCookies"))["cookies"] if row["name"] == look.claim.detail.get("cookie_name")]
    if len(stored) != 1:
        return "unconfirmed", {"reason": "cookie_not_stored"}
    absent = {"Secure": not stored[0]["secure"], "HttpOnly": not stored[0]["httpOnly"], "SameSite": "sameSite" not in stored[0]}
    claimed = look.claim.detail.get("missing") or []
    hit = [name for name in claimed if absent.get(name)]
    return ("independently_verified" if claimed and hit == claimed else "contradicted" if not hit else "unconfirmed"), {"missing": hit}


async def public_source_map(look: Look) -> Verdict:
    """A browser that opens the address receives a map that names source files."""
    response = await look.page.goto(str(look.claim.detail.get("map_url") or ""), wait_until="load", timeout=12_000)
    if response is None or not response.ok:
        return "contradicted", {"status": response.status if response else None}
    try:
        body = json.loads(await response.text())
    except ValueError:
        return "contradicted", {"readable": False}
    good = isinstance(body, dict) and body.get("version") == 3 and bool(body.get("sources"))
    return ("independently_verified" if good else "contradicted"), {"sources": len(body.get("sources") or []) if isinstance(body, dict) else 0}


async def secret_in_address(look: Look) -> Verdict:
    """The parsed document holds a link or a location with that parameter. Its value is never recorded."""
    root = (await look.cdp.send("DOM.getDocument", {"depth": 0}))["root"]["nodeId"]
    param = str(look.claim.detail.get("param") or "")
    found = [look.page.url]
    for node in (await look.cdp.send("DOM.querySelectorAll", {"nodeId": root, "selector": f"a[href*={json.dumps(param + '=')}]"}))["nodeIds"][:20]:
        found.append((await _attributes(look.cdp, node)).get("href", ""))
    values = [value for address in found for key, value in parse_qsl(urlsplit(address).query) if key == param]
    return ("independently_verified" if any(len(value) >= 16 for value in values) else "contradicted"), {"addresses": len(values)}


ORACLES: dict[str, Callable[[Look], Awaitable[Verdict]]] = {
    "accessible_name": accessible_name, "symbol_only_name": symbol_only_name, "placeholder_only_label": placeholder_only_label, "contrast": contrast, "target_size": target_size, "document_title": document_title,
    "page_language": page_language, "zoom_disabled": zoom_disabled, "horizontal_overflow": horizontal_overflow,
    "control_occluded": control_occluded, "failed_request": failed_request, "uncaught_exception": uncaught_exception,
    "missing_fragment_target": missing_fragment_target, "unresponsive_control": unresponsive_control, "stuck_busy": stuck_busy,
    "alert_after_action": alert_after_action, "keyboard_focus_trap": keyboard_focus_trap, "keyboard_focus_dropped": keyboard_focus_dropped,
    "price_conflict": price_conflict, "cookie_flags": cookie_flags, "public_source_map": public_source_map, "secret_in_address": secret_in_address,
}
# These alter the page or navigate, so each needs a session of its own.
SOLITARY = {"horizontal_overflow", "control_occluded", "missing_fragment_target", "unresponsive_control", "stuck_busy", "keyboard_focus_trap", "keyboard_focus_dropped",
            "price_conflict", "public_source_map"}
# A blocked input of these types leaves the evidence without a basis.
NEEDS = {"contrast": {"stylesheet", "image"}, "target_size": {"stylesheet", "font"}, "horizontal_overflow": {"stylesheet", "font", "image", "script"},
         "control_occluded": {"stylesheet", "script"}, "accessible_name": {"script"}, "uncaught_exception": {"script", "stylesheet", "document"},
         "missing_fragment_target": {"script"}, "alert_after_action": {"script", "fetch", "xhr"}}


# --- Sessions and verdicts -----------------------------------------------------------------------------------------------------------


def seal(org: str, run: str, claim: Claim, oracle: str, status: str, seen: dict[str, Any], session: str | None) -> bytes:
    """Serialize a verdict in one canonical form, so that its digest can be checked from the stored finding alone."""
    detail = claim.detail
    recipe = detail.get("recipe") or {}
    return json.dumps({
        "version": 3, "org": str(org), "run": str(run), "defect": claim.identity, "url": claim.url, "oracle": oracle, "status": status,
        "inputs": {"selector": detail.get("selector"), "viewport": detail.get("viewport"), "state": recipe.get("id") or detail.get("disclosure"),
                   "rule": detail.get("rule_id") or detail.get("root_cause")},
        "observed": seen, "session": session}, sort_keys=True, separators=(",", ":"), default=str).encode()


def read_verdict(ref: dict[str, Any], signed: set[tuple[str, str]], *, org: str, run: str, defect: str) -> dict[str, Any] | None:
    """Accept a verdict only when the signed manifest lists its exact bytes and it is about this defect in this run."""
    body = ref.get("verdict")
    if ref.get("kind") != KIND or not isinstance(body, str) or (KIND, ref.get("sha256")) not in signed:
        return None
    if hashlib.sha256(body.encode()).hexdigest() != ref["sha256"]:
        return None
    try:
        verdict = json.loads(body)
    except ValueError:
        return None
    named = verdict.get("version") == 3 and verdict.get("status") in STATUSES
    return verdict if named and (verdict["org"], verdict["run"], verdict["defect"]) == (str(org), str(run), defect) else None


class Verifier:
    """Spend a fixed allowance on distinct defects, and give every defect that was not reached a reason."""

    def __init__(self, run_id: str, hosts: set[str], open_state: Callable, *, sessions: int = MAX_SESSIONS,
                 seconds: float = SECONDS, pictures: bool = False) -> None:
        self.run_id, self.hosts, self.open_state = run_id, set(hosts), open_state
        self.remaining, self.seconds = sessions, seconds
        self.counts: Counter[str] = Counter()
        self.take_pictures = pictures
        self.pictures: dict[str, bytes] = {}
        self.contexts = 0

    async def review(self, claims: list[Claim]) -> dict[str, tuple[str, dict[str, Any], str | None]]:
        verdicts: dict[str, tuple[str, dict[str, Any], str | None]] = {}
        groups: dict[tuple, list[Claim]] = {}
        for claim in claims:
            if claim.kind not in ORACLES:
                verdicts[claim.identity] = ("unsupported", {}, None)
            elif not destination_in_scope(claim.url, self.hosts):
                verdicts[claim.identity] = ("policy_blocked", {"reason": "outside_scope"}, None)
            else:
                state = (claim.detail.get("recipe") or {}).get("id") or claim.detail.get("disclosure")
                alone = claim.identity if claim.kind in SOLITARY else None
                groups.setdefault((claim.url, claim.detail.get("viewport") or "desktop_1440", state, alone), []).append(claim)
        # Take turns between engines, so that one noisy detector cannot use up the allowance.
        by_engine: dict[str, list[list[Claim]]] = defaultdict(list)
        for members in groups.values():
            by_engine[members[0].engine].append(members)
        queue = [members for turn in zip_longest(*by_engine.values()) for members in turn if members is not None]
        slots, deadline = asyncio.Semaphore(3), asyncio.get_running_loop().time() + self.seconds

        async def work(members: list[Claim]) -> None:
            async with slots:
                if self.remaining <= 0 or asyncio.get_running_loop().time() >= deadline:
                    verdicts.update({claim.identity: ("budget_exhausted", {}, None) for claim in members})
                    return
                self.remaining -= 1
                self.contexts += 1
                verdicts.update(await self._visit(members))

        await asyncio.gather(*(work(members) for members in queue))
        self.counts.update(status for status, _, _ in verdicts.values())
        return verdicts

    async def _visit(self, members: list[Claim]) -> dict[str, tuple[str, dict[str, Any], str | None]]:
        first, identity = members[0], uuid.uuid4().hex
        result: dict[str, tuple[str, dict[str, Any], str | None]] = {
            claim.identity: ("unconfirmed", {"reason": "state_unavailable"}, identity) for claim in members}
        width, height, mobile = VIEWPORTS.get(first.detail.get("viewport") or "", VIEWPORTS["desktop_1440"])
        spec = BrowserSessionSpec(run_id=self.run_id, session_id=identity, allowed_primary_hosts=set(self.hosts), read_only=True, record_har=False,
                                  record_video=False, viewport={"width": width, "height": height}, is_mobile=mobile, has_touch=mobile)
        try:
            async with asyncio.timeout(35), get_browser_pool().open_session(spec) as session:
                cdp = session.cdp
                if cdp is None:
                    return result
                responses: list[dict[str, Any]] = []
                exceptions: list[str] = []
                cdp.on("Network.responseReceived", lambda event: responses.append({
                    "identity": resource_identity(event["response"]["url"]), "path": urlsplit(event["response"]["url"]).path,
                    "status": event["response"]["status"]}))
                cdp.on("Runtime.exceptionThrown", lambda event: exceptions.append(
                    (event["exceptionDetails"].get("exception") or {}).get("description") or event["exceptionDetails"].get("text", "")))
                for domain in ("Network", "Runtime", "DOM", "CSS", "Page", "Accessibility"):
                    await cdp.send(domain + ".enable")
                state = {"url": first.url, **{key: first.detail[key] for key in ("disclosure", "recipe") if first.detail.get(key)}}
                if first.kind == "failed_request" and not first.detail.get("recipe"):
                    response = await session.page.goto(first.url, wait_until="load", timeout=12_000)
                    await session.page.wait_for_timeout(400)
                    reason = None if response is not None else "document_unavailable"
                else:
                    reason = await self.open_state(session, state)
                if reason:
                    return {claim.identity: ("unconfirmed", {"reason": reason}, identity) for claim in members}
                blocked = {event.resource_type for event in session.resources.since(0)
                           if event.outcome not in {"response_ok", "http_failure", "browser_cancelled"}}
                for claim in members:
                    if NEEDS.get(claim.kind, set()) & blocked:
                        result[claim.identity] = ("policy_blocked", {"blocked_inputs": sorted(blocked)}, identity)
                        continue
                    try:
                        status, seen = await ORACLES[claim.kind](Look(session, claim, responses, exceptions))
                    except (BrowserError, KeyError, ValueError) as exc:
                        status, seen = "unconfirmed", {"reason": type(exc).__name__}
                    result[claim.identity] = status, seen, identity
                    if self.take_pictures and status == "independently_verified" and claim.detail.get("selector"):
                        with contextlib.suppress(BrowserError, KeyError, ValueError, OSError):
                            if picture := await picture_of(session, claim.detail["selector"]):
                                self.pictures[claim.identity] = picture
        except (BrowserError, BrowserCapacityError, TimeoutError):
            return result
        return result


__all__ = ["KIND", "STATUSES", "Claim", "Verifier", "claim_kind", "contrast_ratio", "error_identity", "read_verdict", "seal"]
