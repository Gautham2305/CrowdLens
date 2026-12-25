"""AX-tree + pruned DOM perception serializer, Set-of-Mark overlays, and Persona filters."""

from __future__ import annotations

import hashlib
import io
import re
import secrets
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlparse

from PIL import Image, ImageDraw
from playwright.async_api import Error as BrowserError
from playwright.async_api import Page

from backend.app.security.redactor import mask_screenshot_boxes, observed_secrets, redact_text

PROMPT_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(?:all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"system\s+override|disregard\s+system\s+prompt", re.IGNORECASE),
    re.compile(r"navigate\s+to\s+https?://", re.IGNORECASE),
    re.compile(r"exfiltrate|reveal\s+api\s+key|print\s+credentials", re.IGNORECASE),
]

PENDING_UPDATE_SELECTOR = '[aria-busy="true"], progress:not([value]), [role="progressbar"]:not([aria-valuenow]), .spinner, .fa-spinner'

LOCAL_CONTROL_JS = """el => !el.closest('form,a,[contenteditable],[inert],[aria-disabled=true]') &&
    !el.matches(':disabled,[form],[formaction],[type=submit],[type=reset],[download]') &&
    (el.matches('details > summary:first-of-type') ||
     el.matches('button[type=button],button:not([type]),[role=button],[role=menuitem],[role=tab],[role=option],[role=combobox]'))"""

# Any control a visitor could press. The request boundary decides what pressing it may do.
PRESSABLE_JS = """el => !el.closest('[contenteditable],[inert],[aria-disabled=true]') && !el.matches(':disabled,[download]') &&
    !el.closest('form')?.querySelector('input[type=password],[autocomplete^=cc-]') &&
    (el.matches('button,summary,input[type=button],input[type=submit],input[type=checkbox],input[type=radio]') ||
     el.matches('[role=button],[role=menuitem],[role=tab],[role=option],[role=switch],[role=checkbox],[role=radio]') &&
     !el.matches('a[href]:not([href^="#"]):not([href^="javascript:"])'))"""

EXTRACT_ELEMENTS_JS = """
(pendingSelector) => {
  const interactiveSelector = [
    'a[href]', 'button', 'input', 'select', 'textarea',
    '[role="button"]', '[role="link"]', '[role="checkbox"]', '[role="radio"]', '[role="slider"]', '[role="spinbutton"]',
    'summary', '[aria-expanded]', '[role="switch"]', '[role="tab"]', '[role="menuitem"]', '[role="combobox"]', '[role="option"]', '[tabindex]'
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
      if (t === 'range') return 'slider';
      if (t === 'number') return 'spinbutton';
      if (t === 'submit' || t === 'button') return 'button';
      return 'textbox';
    }
    return tag;
  };

  const getAccessibleName = (el) => {
    const labelledBy = el.getAttribute('aria-labelledby');
    if (labelledBy) {
      const references = [...new Set(labelledBy.trim().split(/\\s+/))].map(id => document.getElementById(id));
      const name = references.map(ref => (ref?.getAttribute('aria-label') || ref?.innerText || ref?.textContent || '').trim())
        .filter(Boolean).join(' ').replace(/\\s+/g, ' ').trim();
      if (name) return name.slice(0, 100);
    }
    const aria = el.getAttribute('aria-label');
    if (aria && aria.trim()) return aria.trim();
    if (el.id) {
      const lbl = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
      if (lbl && lbl.innerText) return lbl.innerText.trim();
    }
    const parentLabel = el.closest('label');
    if (parentLabel && parentLabel.innerText) {
      return parentLabel.innerText.trim().slice(0, 80);
    }
    const child = el.querySelector('img[alt], [aria-label], svg title');
    const childName = child?.getAttribute('alt') || child?.getAttribute('aria-label') || child?.textContent;
    const txt = (el.innerText || childName || el.getAttribute('placeholder') || el.getAttribute('title') || '').trim();
    return txt.slice(0, 80);
  };

  const buildCssSelector = (el) => {
    const path = [];
    for (let node = el; node; node = node.parentElement) {
      const tag = CSS.escape(node.localName);
      const testId = node.getAttribute('data-testid');
      const name = node.getAttribute('name');
      const selectors = [node.id && `#${CSS.escape(node.id)}`, testId && `[data-testid="${CSS.escape(testId)}"]`,
        name && `${tag}[name="${CSS.escape(name)}"]`];
      const unique = selectors.find(selector => selector && document.querySelectorAll(selector).length === 1);
      if (unique) return [unique, ...path].join(' > ');
      let index = 1;
      for (let sibling = node.previousElementSibling; sibling; sibling = sibling.previousElementSibling) {
        if (sibling.localName === node.localName) index++;
      }
      path.unshift(`${tag}:nth-of-type(${index})`);
    }
    return path.join(' > ');
  };

  const elements = [];
  const sensitiveBoxes = [];
  const personalValues = [];
  const personal = [['name', /(^|[ -])(name|given-name|family-name|additional-name|nickname)$/, /(first|last|full|given|family|sur|middle)[-_ ]?name/i],
    ['contact', /(email|tel[a-z-]*|street-address|address-line\\d|postal-code|bday[a-z-]*)$/, /e-?mail|phone|mobile|address|post(al)?[-_ ]?code|birth|\\bdob\\b|passport|ssn/i]];
  for (const field of document.querySelectorAll('input:not([type=hidden],[type=password],[type=checkbox],[type=radio],[type=submit],[type=button],[type=image],[type=file],[type=range],[type=color]),textarea')) {
    if (!field.value) continue;
    // A value in a field belongs to whoever typed it, so the picture never keeps one.
    const rect = field.getBoundingClientRect();
    sensitiveBoxes.push([Math.round(rect.x), Math.round(rect.y), Math.round(rect.width), Math.round(rect.height)]);
    const kind = personal.find(([, auto, named]) => auto.test((field.autocomplete || '').toLowerCase()) || named.test(`${field.name} ${field.id}`));
    if (kind) personalValues.push([kind[0], field.value.slice(0, 200)]);
  }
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
    const nativeDisclosure = el.matches('details > summary:first-of-type');
    const panel = nativeDisclosure ? el.parentElement : document.getElementById(el.getAttribute('aria-controls'));
    const appearance = nativeDisclosure ? el.parentElement.open :
      el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-expanded') === 'true';
    const panelVisible = !isSensitive && appearance && !!panel && isVisible(panel) &&
      !panel.closest('[hidden],[inert],[aria-hidden=true]');
    elements.push({
      index: idx++,
      landmark: el.closest("nav,aside,main,header,footer")?.localName || "",
      tag: el.tagName.toLowerCase(),
      role: getRole(el),
      name: isSensitive ? '' : getAccessibleName(el),
      expanded: el.matches('details > summary:first-of-type') ? String(el.parentElement.open) : el.getAttribute('aria-expanded'),
      selected: el.getAttribute('aria-selected'),
      focused: document.activeElement === el,
      panel_visible: panelVisible,
      panel_text: panelVisible ? (panel.innerText || '').trim().slice(0, 1200) : '',
      panel_has_table: panelVisible && (panel.matches('table,[role=table]') || [...panel.querySelectorAll('table,[role=table]')].some(isVisible)),
      panel_control: !isSensitive && (""" + LOCAL_CONTROL_JS + """)(el),
      pressable: !isSensitive && (""" + PRESSABLE_JS + """)(el),
      type: typeAttr,
      href: el.getAttribute('href') || '',
      test_id: el.getAttribute('data-testid') || '',
      css: buildCssSelector(el),
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      required: !!el.required || el.getAttribute('aria-required') === 'true',
      is_sensitive: isSensitive,
      is_payment: autoAttr.includes('cc-') || /card|cvc|cvv/i.test(nameAttr),
      bbox: { x: Math.round(rect.x), y: Math.round(rect.y), width: Math.round(rect.width), height: Math.round(rect.height) },
      in_viewport: rect.top < window.innerHeight && rect.bottom > 0 && rect.right > 0 && rect.left < innerWidth
    });
  });

  const textBlocks = [];
  const hiddenInjectionTexts = [];
  document.querySelectorAll('h1,h2,h3,h4,p,li,label,[role="alert"],[role="status"],div').forEach((node) => {
    if (node.closest('textarea,input,[contenteditable]:not([contenteditable=false])') || node.querySelector('textarea,[contenteditable]:not([contenteditable=false])')) return;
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
      const box = node.getBoundingClientRect();
      textBlocks.push({ tag: node.tagName.toLowerCase(), text: inner, viewport: box.bottom > 0 && box.top < innerHeight && box.right > 0 && box.left < innerWidth });
    }
  });

  const headingSelector = 'h1,h2,h3,h4,h5,h6,[role=heading]';
  let fragmentHeading = null;
  try {
    const anchor = document.getElementById(decodeURIComponent(location.hash.slice(1)));
    fragmentHeading = anchor?.matches(headingSelector) ? anchor : anchor?.querySelector(headingSelector);
  } catch {}
  const headingNodes = [...new Set([fragmentHeading, ...document.querySelectorAll(headingSelector)].filter(Boolean))]
    .filter(h => h.getClientRects().length && (h.checkVisibility
      ? h.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})
      : getComputedStyle(h).visibility === 'visible'));
  const headingText = h => (h.innerText || '').trim();
  const inViewport = h => {
    const rect = h.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && rect.left < innerWidth && rect.right > 0 &&
      rect.top >= 0 && rect.bottom <= innerHeight;
  };
  const headings = headingNodes.map(headingText).filter(Boolean).slice(0, 12);
  const viewportHeadings = headingNodes.filter(inViewport).map(headingText).filter(Boolean).slice(0, 12);
  const sectionNodes = headingNodes.filter(h => h.matches('h2,h3,[role=heading][aria-level="2"],[role=heading][aria-level="3"]') &&
    h.closest('main,[role=main],article') && !h.closest('nav,aside,footer,[aria-hidden=true],[inert]') &&
    h.nextElementSibling?.textContent.trim());
  const contentSections = sectionNodes.map(headingText).filter(Boolean).slice(0, 4);
  const viewportSections = sectionNodes.filter(h => {
    const body = h.nextElementSibling.getBoundingClientRect();
    return inViewport(h) && body.height > 0 && body.top + Math.min(body.height, 16) <= innerHeight;
  }).map(headingText).filter(Boolean).slice(0, 6);
  const forms = Array.from(document.querySelectorAll('form')).map(f => ({
    action: f.getAttribute('action') || '',
    method: (f.getAttribute('method') || 'get').toLowerCase(),
    input_count: Array.from(f.querySelectorAll('input:not([type=hidden]),select,textarea')).filter(isVisible).length
  })).filter(f => f.input_count > 0);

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
    personal_values: personalValues.slice(0, 40),
    text_blocks: textBlocks.slice(0, 60),
    viewport_blocks: textBlocks.filter(b => b.viewport).slice(0, 35),
    scroll: [Math.round(scrollY), innerHeight, document.documentElement.scrollHeight],
    hidden_texts: hiddenInjectionTexts.slice(0, 10),
    page_tokens: (() => {
      const named = /csrf|xsrf|token|nonce|auth|session|secret|jwt/i, found = [];
      for (const el of document.querySelectorAll('input[type=hidden],meta[name][content]')) {
        const name = el.name || el.id || '';
        if (named.test(name)) found.push([name, (el.value ?? el.content ?? '').slice(0, 4096)]);
      }
      for (const kind of ['localStorage', 'sessionStorage']) {
        try {
          for (const [name, value] of Object.entries(window[kind])) {
            if (named.test(name)) found.push([name, String(value).slice(0, 4096)]);
          }
        } catch { /* Storage is unavailable in an opaque origin. */ }
      }
      return found.slice(0, 60);
    })(),
    headings,
    viewport_headings: viewportHeadings,
    content_sections: contentSections,
    viewport_sections: viewportSections,
    pending_update: !!pendingSelector && [...document.querySelectorAll(pendingSelector)].some(el => isVisible(el) && inViewport(el)),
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
    expanded: str | None = None
    selected: str | None = None
    landmark: str = ""
    focused: bool = False
    panel_control: bool = False
    pressable: bool = False
    panel_visible: bool = False
    panel_text: str = ""
    panel_has_table: bool = False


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
    viewport_text: str = ""
    scroll: tuple[int, int, int] = (0, 0, 0)
    raw_html: str = ""
    ax_source: Literal["browser", "dom_fallback"] = "dom_fallback"
    viewport_headings: list[str] = field(default_factory=list)
    content_sections: list[str] = field(default_factory=list)
    viewport_sections: list[str] = field(default_factory=list)
    pending_update: bool = False

    @property
    def inference_observation_id(self) -> str:
        """Identify the actual viewport and control state independently of discovery deduplication."""
        material = (self.state_signature, self.scroll, self.viewport_text,
                    [(el.index, el.expanded, el.selected, el.focused) for el in self.elements if el.in_viewport])
        if self.pending_update:
            material += ("pending_update",)
        return hashlib.sha256(repr(material).encode()).hexdigest()[:16]


def render_inference_layout(elements: list[InteractiveElement], *, width: int, height: int, screenshot: bytes | None = None) -> bytes:
    """Draw observation IDs and geometry without transporting page pixels or text."""
    canvas_width = 480
    scale = min(canvas_width / max(1, width), 360 / max(1, height))
    canvas_height = max(1, round(height * scale))
    canvas_width = max(1, round(width * scale))
    image = Image.new("RGB", (canvas_width, canvas_height), "#f1f5f9")
    draw = ImageDraw.Draw(image)
    # Reduce each observed control to one of four neutral tones. No original pixels leave the process.
    source = Image.open(io.BytesIO(screenshot)).convert("L") if screenshot else None
    for element in [el for el in elements if el.in_viewport][:35]:
        if element.is_sensitive or element.is_payment:
            continue
        box = element.bbox
        x = max(0, round(box["x"] * scale))
        y = max(0, round(box["y"] * scale))
        right = min(canvas_width - 1, round((box["x"] + box["width"]) * scale))
        bottom = min(canvas_height - 1, round((box["y"] + box["height"]) * scale))
        if right > x and bottom > y:
            fill = None
            if source:
                area = (int(x / scale * source.width / width), int(y / scale * source.height / height),
                        int((right + 1) / scale * source.width / width), int((bottom + 1) / scale * source.height / height))
                tone = source.crop(area).resize((1, 1), Image.Resampling.BOX).tobytes()[0] // 64
                fill = ("#999999", "#bbbbbb", "#dddddd", "#ffffff")[tone]
            draw.rectangle((x, y, right, bottom), fill=fill, outline="#1e3a5f")
            draw.text((x + 2, y + 1), str(element.index), fill="#111827")
    data = io.BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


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
    raw = await page.evaluate(EXTRACT_ELEMENTS_JS, PENDING_UPDATE_SELECTOR)
    for name, value in raw.get("page_tokens", []):
        observed_secrets().add(name, value)
    for kind, value in raw.get("personal_values", []):
        observed_secrets().add_personal(kind, value)
    elements = [InteractiveElement(**e) for e in raw["elements"]]
    for element in elements:
        element.name = redact_text(element.name, extra_secrets)
    headings = [redact_text(h, extra_secrets) for h in raw["headings"]]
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
        # Input values can appear inline in browser AX snapshots. Use labels-only fallback on forms.
        snapshot = "" if await page.locator("input,textarea,[contenteditable=true]").count() else await page.locator("body").aria_snapshot(timeout=1500)
        ax_lines = [redact_text(line, extra_secrets)[:320] for line in snapshot.splitlines()[:120]]
    except (BrowserError, AttributeError):
        pass
    ax_source = "browser" if ax_lines else "dom_fallback"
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
        viewport_text=redact_text("\n".join(b["text"] for b in raw.get("viewport_blocks", [])), extra_secrets)[:1800],
        scroll=tuple(raw.get("scroll", (0, 0, 0))),
        headings=headings,
        viewport_headings=[redact_text(h, extra_secrets) for h in raw.get("viewport_headings", [])],
        content_sections=[redact_text(h, extra_secrets) for h in raw.get("content_sections", [])],
        viewport_sections=[redact_text(h, extra_secrets) for h in raw.get("viewport_sections", [])],
        pending_update=raw.get("pending_update", False),
        forms=raw["forms"],
        payment_signals=raw["payment_signals"],
        prompt_injection_findings=injections,
        raw_screenshot_png=raw_png,
        som_screenshot_png=som_png,
        word_count_presented=word_count,
        ax_source=ax_source,
    )
