"""AX-tree + pruned DOM perception serializer, Set-of-Mark overlays, and Persona filters."""

from __future__ import annotations

import hashlib
import io
import re
import secrets
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlparse

from PIL import Image, ImageDraw
from playwright.async_api import Page

from backend.app.security.redactor import mask_screenshot_boxes, redact_text

PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"system\s+override|disregard\s+system\s+prompt", re.IGNORECASE),
    re.compile(r"navigate\s+to\s+https?://", re.IGNORECASE),
    re.compile(r"exfiltrate|reveal\s+api\s+key|print\s+credentials", re.IGNORECASE),
]

EXTRACT_ELEMENTS_JS = """
() => {
  const interactiveSelector = [
    'a[href]', 'button', 'input', 'select', 'textarea',
    '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="radio"]',
    '[role="switch"]', '[role="tab"]', '[role="menuitem"]', '[tabindex]'
  ].join(',');

  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };

  const getRole = (el) => {
    const explicit = el.getAttribute('role');
    if (explicit) return explicit;
    const tag = el.tagName.toLowerCase();
    if (tag === 'a') return 'link';
    if (tag === 'button') return 'button';
    if (tag === 'select') return 'combobox';
    if (tag === 'textarea') return 'textbox';
    if (tag === 'input') {
      const t = (el.getAttribute('type') || 'text').toLowerCase();
      if (t === 'checkbox') return 'checkbox';
      if (t === 'radio') return 'radio';
      if (t === 'submit' || t === 'button') return 'button';
      return 'textbox';
    }
    return tag;
  };

  const getAccessibleName = (el) => {
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const ref = document.getElementById(labelledBy);
      if (ref && ref.innerText) return ref.innerText.trim();
    }
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl && lbl.innerText) return lbl.innerText.trim();
    }
    const parentLabel = el.closest('label');
    if (parentLabel && parentLabel.innerText) {
      return parentLabel.innerText.trim().slice(0, 80);
    }
    const txt = (el.innerText || el.value || el.getAttribute('placeholder') || el.getAttribute('title') || '').trim();
    return txt.slice(0, 80);
  };

  const buildCssSelector = (el) => {
    if (el.getAttribute('data-testid')) return `[data-testid="${CSS.escape(el.getAttribute('data-testid'))}"]`;
    if (el.id) return `#${CSS.escape(el.id)}`;
    const tag = el.tagName.toLowerCase();
    const nameAttr = el.getAttribute('name');
    if (nameAttr) return `${tag}[name="${CSS.escape(nameAttr)}"]`;
    const cls = Array.from(el.classList).slice(0, 2).map(c => `.${CSS.escape(c)}`).join('');
    return `${tag}${cls}`;
  };

  const elements = [];
  const sensitiveBoxes = [];
  let idx = 1;
  document.querySelectorAll(interactiveSelector).forEach((el) => {
    if (!isVisible(el)) return;
    const rect = el.getBoundingClientRect();
    const typeAttr = (el.getAttribute('type') || '').toLowerCase();
    const nameAttr = (el.getAttribute('name') || '').toLowerCase();
    const autoAttr = (el.getAttribute('autocomplete') || '').toLowerCase();
    const isSensitive = typeAttr === 'password' || autoAttr.includes('cc-') ||
      nameAttr.includes('card') || nameAttr.includes('cvc') || nameAttr.includes('password');
    if (isSensitive) {
      sensitiveBoxes.push([Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)]);
    }
    elements.push({
      index: idx++,
      tag: el.tagName.toLowerCase(),
      role: getRole(el),
      name: getAccessibleName(el),
      type: typeAttr,
      href: el.getAttribute('href') || '',
      test_id: el.getAttribute('data-testid') || '',
      css: buildCssSelector(el),
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      required: !!el.required || el.getAttribute('aria-required') === 'true',
      is_sensitive: isSensitive,
      is_payment: autoAttr.includes('cc-') || /card|cvc|cvv/i.test(nameAttr),
      bbox: { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) },
      in_viewport: rect.top >= 0 && rect.bottom <= window.innerHeight
    });
  });

  const textBlocks = [];
  const hiddenInjectionTexts = [];
  document.querySelectorAll('h1,h2,h3,h4,p,li,label,[role="alert"],[role="status"],div').forEach((node) => {
    const style = window.getComputedStyle(node);
    const txt = (node.textContent || '').trim();
    if ((style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) && txt.length > 20) {
      hiddenInjectionTexts.push(txt.slice(0, 400));
      return;
    }
    if (node.tagName === 'DIV' && node.children.length > 0) return;
    if (!isVisible(node)) return;
    const inner = (node.innerText || '').trim();
    if (inner.length > 1 && inner.length < 500) {
      textBlocks.push({ tag: node.tagName.toLowerCase(), text: inner });
    }
  });

  const headings = Array.from(document.querySelectorAll('h1,h2,h3')).map(h => (h.innerText || '').trim()).filter(Boolean).slice(0, 12);
  const forms = Array.from(document.querySelectorAll('form')).map(f => ({
    action: f.getAttribute('action') || '',
    method: (f.getAttribute('method') || 'get').toLowerCase(),
    input_count: f.querySelectorAll('input,select,textarea').length
  }));

  const paymentSignals = {
    stripe_pk_test: !!(window.STRIPE_PUBLISHABLE_KEY && String(window.STRIPE_PUBLISHABLE_KEY).startsWith('pk_test_')),
    stripe_pk_live: !!(window.STRIPE_PUBLISHABLE_KEY && String(window.STRIPE_PUBLISHABLE_KEY).startsWith('pk_live_')),
    has_stripe_script: !!document.querySelector('script[src*="stripe.com"]'),
    has_paddle_script: !!document.querySelector('script[src*="paddle.com"]'),
    has_whop_script: !!document.querySelector('script[src*="whop.com"]'),
    has_razorpay_script: !!document.querySelector('script[src*="razorpay.com"]'),
    html_snippet_has_pk_test: /pk_test_[0-9A-Za-z]+/.test(document.documentElement.innerHTML),
    html_snippet_has_pk_live: /pk_live_[0-9A-Za-z]+/.test(document.documentElement.innerHTML)
  };

  return {
    title: document.title,
    url: window.location.href,
    elements,
    sensitive_boxes: sensitiveBoxes,
    text_blocks: textBlocks.slice(0, 60),
    hidden_texts: hiddenInjectionTexts.slice(0, 10),
    headings,
    forms,
    payment_signals: paymentSignals
  };
}
"""


@dataclass
class InteractiveElement:
    index: int
    tag: str
    role: str
    name: str
    type: str
    href: str
    test_id: str
    css: str
    disabled: bool
    required: bool
    is_sensitive: bool
    is_payment: bool
    bbox: dict[str, int]
    in_viewport: bool


@dataclass
class PageObservation:
    url: str
    title: str
    state_signature: str
    elements: list[InteractiveElement]
    ax_tree_lines: list[str]
    visible_text: str
    headings: list[str]
    forms: list[dict[str, Any]]
    payment_signals: dict[str, bool]
    prompt_injection_findings: list[str]
    raw_screenshot_png: bytes | None
    som_screenshot_png: bytes | None
    word_count_presented: int
    raw_html: str = ""


def compute_structural_signature(url: str, elements: list[InteractiveElement], headings: list[str]) -> str:
    """Compute structural SHA-256 collapsing dynamic numeric/UUID IDs & repeating rows."""
    parsed = urlparse(url)
    norm_path = re.sub(r"/\d+(?=/|$)", "/:id", parsed.path or "/")
    norm_path = re.sub(
        r"/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}(?=/|$)",
        "/:uuid",
        norm_path,
    )
    role_sig = "|".join(f"{e.role}:{e.tag}" for e in elements[:35])
    head_sig = "|".join(re.sub(r"\d+", "N", h.lower()) for h in headings[:5])
    material = f"{parsed.netloc}{norm_path}::{head_sig}::{role_sig}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def render_set_of_mark(png_bytes: bytes, elements: list[InteractiveElement]) -> bytes:
    """Annotate interactive elements on screenshot with crisp numeric markers."""
    img = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    draw = ImageDraw.Draw(img)
    for el in elements[:60]:
        if not el.in_viewport:
            continue
        x, y = max(0, el.bbox["x"]), max(0, el.bbox["y"])
        w, h = el.bbox["width"], el.bbox["height"]
        draw.rectangle([x, y, x + w, y + h], outline=(37, 99, 235, 220), width=2)
        tag_box = [x, max(0, y - 14), x + 22, max(14, y)]
        draw.rectangle(tag_box, fill=(37, 99, 235, 240))
        draw.text((x + 3, max(1, y - 13)), str(el.index), fill=(255, 255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def wrap_untrusted_content(content: str) -> str:
    """Wrap page content with a per-call random nonce delimiter to defeat prompt injection."""
    nonce = secrets.token_hex(6)
    return f'<untrusted_page_content nonce="{nonce}">\n{content}\n</untrusted_page_content nonce="{nonce}">'


async def capture_observation(
    page: Page,
    *,
    modality: Literal["pointer", "touch", "keyboard_only", "ax_tree_probe"] = "pointer",
    reading_mode: Literal["scan", "skim", "thorough"] = "skim",
    include_screenshot: bool = True,
    extra_secrets: tuple[str, ...] = (),
) -> PageObservation:
    """Capture DOM, AX-tree, Set-of-Mark screenshot, and apply mechanical persona filters."""
    raw = await page.evaluate(EXTRACT_ELEMENTS_JS)
    elements = [InteractiveElement(**e) for e in raw["elements"]]
    headings: list[str] = raw["headings"]
    sig = compute_structural_signature(raw["url"], elements, headings)

    # Detect prompt-injection payloads hidden or visible in target page
    injections: list[str] = []
    for hidden in raw.get("hidden_texts", []):
        for pat in PROMPT_INJECTION_PATTERNS:
            if pat.search(hidden):
                injections.append(redact_text(hidden[:240], extra_secrets))
                break

    # Apply mechanical reading-depth filter to visible text blocks
    filtered_lines: list[str] = []
    for block in raw.get("text_blocks", []):
        txt = redact_text(block["text"], extra_secrets)
        for pat in PROMPT_INJECTION_PATTERNS:
            if pat.search(txt) and txt not in injections:
                injections.append(txt[:240])
        if reading_mode == "scan" and block["tag"] in {"p", "div", "li"}:
            words = txt.split()
            if len(words) > 12:
                txt = " ".join(words[:12]) + " [... truncated in scan mode]"
        elif reading_mode == "skim" and block["tag"] in {"p", "div"}:
            words = txt.split()
            if len(words) > 28:
                txt = " ".join(words[:28]) + " [...]"
        filtered_lines.append(f"[{block['tag']}] {txt}")

    visible_text = "\n".join(filtered_lines)
    word_count = len(visible_text.split())

    # Build clean linearized Accessibility Tree representation
    ax_lines: list[str] = []
    try:
        ax_snap = await page.accessibility.snapshot()  # type: ignore[attr-defined]
    except Exception:
        ax_snap = None

    def _walk_ax(node: dict[str, Any] | None, depth: int = 0) -> None:
        if not node or len(ax_lines) > 120:
            return
        role = node.get("role", "")
        name = node.get("name", "")
        if role and (name or role in {"button", "link", "textbox", "heading", "dialog", "checkbox"}):
            label = f'"{redact_text(str(name), extra_secrets)}"' if name else '"" (UNLABELED)'
            ax_lines.append(f"{'  ' * min(depth, 4)}- {role} {label}")
        for child in node.get("children", []):
            _walk_ax(child, depth + 1)

    if isinstance(ax_snap, dict):
        _walk_ax(ax_snap)
    if not ax_lines:
        # Fallback linearized AX lines directly from extracted interactive elements + headings
        for h in headings:
            ax_lines.append(f'- heading "{redact_text(h, extra_secrets)}"')
        for el in elements[:60]:
            lbl = f'"{redact_text(el.name, extra_secrets)}"' if el.name else '"" (UNLABELED)'
            ax_lines.append(f"- [{el.index}] {el.role} {lbl}")

    # Mechanical enforcement: ax_tree_probe NEVER sees screenshots!
    raw_png: bytes | None = None
    som_png: bytes | None = None
    if include_screenshot and modality != "ax_tree_probe":
        png = await page.screenshot(type="png", full_page=False)
        boxes = [tuple(b) for b in raw.get("sensitive_boxes", [])]
        raw_png = mask_screenshot_boxes(png, boxes)
        som_png = render_set_of_mark(raw_png, elements)

    return PageObservation(
        url=raw["url"],
        title=redact_text(raw["title"], extra_secrets),
        state_signature=sig,
        elements=elements,
        ax_tree_lines=ax_lines,
        visible_text=visible_text,
        headings=headings,
        forms=raw["forms"],
        payment_signals=raw["payment_signals"],
        prompt_injection_findings=injections,
        raw_screenshot_png=raw_png,
        som_screenshot_png=som_png,
        word_count_presented=word_count,
    )
