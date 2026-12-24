"""Detect visually presented rating indicators without equivalent text."""


_VISUAL_RATINGS = r"""() => {
    const equivalent = /\b(?:\d(?:\.\d+)?\s*(?:stars?|\/\s*\d|out of\s*\d)|(?:one|two|three|four|five)\s+stars?|(?:rated|rating)\s*[:=-]?\s*\d)\b/i;
    const selector = node => {
        const parts = [];
        for (let el = node; el && el !== document.body && parts.length < 12; el = el.parentElement) {
            if (el.id && document.querySelectorAll(`#${CSS.escape(el.id)}`).length === 1) {
                parts.unshift(`#${CSS.escape(el.id)}`);
                return parts.join(' > ');
            }
            const tag = el.localName, siblings = [...el.parentElement.children].filter(item => item.localName === tag);
            parts.unshift(`${tag}:nth-of-type(${siblings.indexOf(el) + 1})`);
        }
        return `body > ${parts.join(' > ')}`;
    };
    const matches = [];
    for (const node of document.querySelectorAll('img, [class], [data-rating], span, output, figure, [role=img]')) {
        if (matches.length >= 12) break;
        if (!node.getClientRects().length || node.closest('[hidden],[aria-hidden="true"]') ||
            getComputedStyle(node).visibility !== 'visible') continue;
        const kind = node.tagName === 'IMG' ? 'asset' : 'stars';
        if (kind === 'asset') {
            if (!node.complete || !node.naturalWidth || !/(^|[-_.])(?:rating|stars)([-_.]|$)/i.test(
                (node.currentSrc || node.src).split('?')[0].split('/').pop())) continue;
        } else {
            const unicode = /^[★☆⭐]{3,10}$/u.test((node.textContent || '').replace(/\s/g,'')) && !node.children.length;
            const svg = node.children.length >= 3 && node.children.length <= 10 &&
                [...node.children].every(el => el.localName === 'svg' && /star/i.test(el.getAttribute('data-icon') || el.querySelector('use')?.getAttribute('href') || ''));
            if (!unicode && !svg) {
                if (!/(?:^|\s)star[-_]rating(?:\s|$)/i.test(String(node.className))) continue;
                const stars = [...node.children].filter(el => /\bstar\b/i.test(String(el.className)));
                if (stars.length < 3 || (!/\b(?:one|two|three|four|five|rating-\d)\b/i.test(String(node.className)) &&
                !node.hasAttribute('data-rating')) || !stars.some(el => el.getClientRects().length &&
                !['none', 'normal'].includes(getComputedStyle(el, '::before').content))) continue;
            }
        }
        const references = [node.getAttribute('aria-labelledby'), node.getAttribute('aria-describedby')].filter(Boolean).join(' ');
        const namedByOther = references.split(/\s+/).map(id => document.getElementById(id)?.textContent || '').join(' ');
        const namedGroup = node.closest('[role=img][aria-label],figure[aria-label]');
        const localizedMetadata = ['alt','aria-label','title'].map(key => node.getAttribute(key) || '').concat(namedGroup?.getAttribute('aria-label') || '').join(' ');
        const adjacent = [node.previousElementSibling?.innerText, node.nextElementSibling?.innerText].filter(Boolean).join(' ');
        if (equivalent.test([localizedMetadata, namedByOther, node.innerText || '', adjacent].join(' '))) continue;
        const css = selector(node);
        if (css.length <= 200 && document.querySelectorAll(css).length === 1 && document.querySelector(css) === node) {
            matches.push({selector: css, mechanism: kind});
        }
    }
    return matches;
}"""


async def unnamed_visual_ratings(page) -> list[dict[str, str]]:
    return await page.evaluate(_VISUAL_RATINGS)
