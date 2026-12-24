"""Read-only accessibility probes with stable, in-document target identity."""

from playwright.async_api import Error as BrowserError

SELECTOR_FUNCTION = r"""node => {
  const path = [];
  for (let current = node; current?.parentElement; current = current.parentElement) {
    if (current.id) {
      const id = `#${CSS.escape(current.id)}`;
      if (id.length < 120 && document.querySelectorAll(id).length === 1) return [id, ...path].join(' > ');
    }
    const tag = current.tagName.toLowerCase();
    const peers = [...current.parentElement.children].filter(item => item.tagName === current.tagName);
    path.unshift(`${tag}:nth-of-type(${peers.indexOf(current) + 1})`);
  }
  return ['html', ...path].join(' > ');
}"""

VISUAL_HEADING_JS = f"""() => {{
  const selector = ({SELECTOR_FUNCTION});
  return Array.from(document.querySelectorAll('p, div, span')).slice(0, 3000).flatMap(node => {{
    if (node.closest('h1,h2,h3,h4,h5,h6,[role=heading],[aria-hidden=true]')) return [];
    const cssStyle = getComputedStyle(node);
    const typical = parseFloat(getComputedStyle(document.body).fontSize);
    const largeTitle = parseFloat(cssStyle.fontSize) >= 1.45 * typical && Number(cssStyle.fontWeight) >= 600 &&
      node.nextElementSibling?.matches('p,ul,ol,section') && !node.closest('nav,header,footer,[role=button]');
    if (!largeTitle && !Array.from(node.classList).some(name => /(?:^|[-_])(?:headline|heading|page-title)(?:$|[-_])/i.test(name))) return [];
    if (node.closest('a, button') || !node.getClientRects().length || getComputedStyle(node).visibility !== 'visible') return [];
    const text = node.innerText.trim().replace(/\\s+/g, ' ');
    if (text.length < 4 || text.length > 120 || node.querySelector('p,div,h1,h2,h3,h4,h5,h6,[role=heading]')) return [];
    const css = selector(node);
    return css.length <= 240 ? [{{selector: css, text}}] : [];
  }}).slice(0, 24);
}}"""

FOCUS_PROBE_JS = f"""() => {{
  const selector = ({SELECTOR_FUNCTION});
  let events = [];
  const record = event => {{
    const element = event.target;
    if (events.length >= 30 || !element?.matches?.('a[href],button,input,select,textarea,[tabindex]')) return;
    const css = selector(element);
    if (css.length <= 240) events.push({{type: event.type, selector: css, tag: element.tagName.toLowerCase()}});
  }};
  document.addEventListener('focus', record, true);
  document.addEventListener('blur', record, true);
  return {{read() {{
      const prior = events;
      events = [];
      const active = document.activeElement;
      if (active && active !== document.body && active !== document.documentElement) return [];
      const entered = prior.findLast(event => event.type === 'focus');
      return entered && prior.some((event, n) => n > prior.indexOf(entered) && event.type === 'blur' && event.selector === entered.selector)
        ? [{{selector: entered.selector, tag: entered.tag, observed: 'focus_then_blur_to_document'}}] : [];
    }}, close() {{
      document.removeEventListener('focus', record, true);
      document.removeEventListener('blur', record, true);
    }}}};
}}"""


async def open_native_disclosure(page, selector: str, expected_url: str, spec) -> bool:
    """Open one locally witnessed panel with request interception and verify the resulting panel."""
    from urllib.parse import urlsplit

    from backend.app.agent.runtime import activate_observed_control
    from backend.app.perception.serializer import capture_observation
    from backend.app.security.policy_gate import PolicyContext, ProposedAction, evaluate_action

    node = page.locator(selector)
    if not spec.read_only or page.url != expected_url or await node.count() != 1 or not await node.is_visible():
        return False
    observed = await capture_observation(page, include_screenshot=False)
    candidates = [el for el in observed.elements if el.panel_control and not el.disabled and
                  (el.expanded == "false" or el.role == "tab" and el.selected == "false")]
    index = await node.evaluate("(node, selectors) => selectors.findIndex(css => document.querySelector(css) === node)",
                                [el.css for el in candidates])
    if index < 0:
        return False
    control = candidates[index]
    policy = PolicyContext("observe", {urlsplit(expected_url).netloc}, set(), False, False)
    if not evaluate_action(ProposedAction("click", expected_url, control.name, control.role,
                                          observed_panel_control=True), policy).allowed:
        return False
    spec.action_documents = set()
    try:
        await activate_observed_control(page, control, expected_url)
        return page.url == expected_url and await node.evaluate("""el => {
            if (el.matches('summary')) return el.parentElement.matches('details[open]');
            const panel = document.getElementById(el.getAttribute('aria-controls'));
            return !!panel?.getClientRects().length && getComputedStyle(panel).visibility !== 'hidden' &&
                (el.getAttribute('aria-expanded') === 'true' || el.getAttribute('aria-selected') === 'true');
        }""")
    except (BrowserError, ValueError):
        return False


DISCLOSURES_JS = f"""preferContent => {{
  const selector = ({SELECTOR_FUNCTION});
  const controls = Array.from(document.querySelectorAll('details:not([open]) > summary:first-of-type, [aria-controls][aria-expanded=false], [role=tab][aria-controls][aria-selected=false]'))
    .filter(el => el.getClientRects().length && !el.querySelector('a,button,input,select,textarea'));
  if (preferContent) {{
    const inContent = element => Boolean(element.closest('main, [role=main], article'));
    controls.sort((first, second) => Number(inContent(second)) - Number(inContent(first)));
  }}
  return controls.map(selector).filter(css => css.length <= 240).slice(0, 2);
}}"""
