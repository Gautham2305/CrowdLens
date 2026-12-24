"""Find rows of equal icons that look like a rating and state no value in text.

This is a visual guess. It can be wrong about what the icons mean, so nothing here is reported as confirmed.
"""


_VISUAL_RATINGS = r"""() => {
    // A visitor who cannot see the icons needs the value: "4.5", "4 out of 5" or "Rated four".
    const words = /\b(?:one|two|three|four|five|half)\b/i;
    const states = text => /\b(?:10|\d)(?:[.,]\d+)?\b(?!\s*(?:reviews?|ratings?|votes?|customers?|opinions?|[.,]?\d))/i.test(text) || words.test(text);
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
    const shown = el => { const box = el.getBoundingClientRect(); return box.width >= 6 && box.height >= 6
        && el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true}); };
    const hint = /(?:^|[^a-z])(?:stars?|ratings?)(?:[^a-z]|$)/i;
    // What an icon looks like, without its state. Two filled and one empty star have the same shape.
    const shape = el => {
        const svg = el.localName === 'svg' ? el : el.querySelector('svg'), image = el.localName === 'img' ? el : el.querySelector('img');
        const style = getComputedStyle(el), before = getComputedStyle(el, '::before').content, text = (el.textContent || '').trim();
        if (svg) return 'svg:' + (svg.querySelector('use')?.getAttribute('href') || svg.querySelector('path,polygon')?.getAttribute('d') || svg.querySelector('polygon')?.getAttribute('points') || '').replace(/[-_](?:full|half|empty|filled|outline|o)$/i, '');
        if (image) return 'img:' + (image.currentSrc || image.src).split('/').pop().split('?')[0].replace(/[-_]?(?:full|half|empty|filled|outline|on|off|\d)(?=\.)/i, '');
        if (/^\p{Extended_Pictographic}\uFE0F?$/u.test(text) || /^[★☆✩✪✭✮✯]$/u.test(text)) return 'glyph:' + text.replace(/[☆✩]/u, '★');
        if (text) return '';
        const mask = [style.maskImage, style.webkitMaskImage, style.backgroundImage].find(value => value && value !== 'none');
        if (mask) return 'mask:' + mask.slice(0, 200);
        return before && !['none', 'normal', '""'].includes(before) ? 'font:' + style.fontFamily : '';
    };
    const row = node => {
        const icons = [...node.children].filter(shown);
        if (icons.length < 3 || icons.length > 10 || icons.some(el => el.matches('a,button,input,label,[role=button],[tabindex]') || el.querySelector('a,button,input'))) return false;
        const boxes = icons.map(el => el.getBoundingClientRect()), shapes = new Set(icons.map(shape));
        const level = boxes.every(box => Math.abs(box.top - boxes[0].top) < 3 && Math.abs(box.width - boxes[0].width) < 3);
        // Five or ten equal icons in a row are a scale. Other lengths need the page to call them stars.
        return level && shapes.size === 1 && ![...shapes][0].startsWith('svg:M0 0h24v24') && [...shapes][0] !== '' && (icons.length === 5 || icons.length === 10
            || hint.test(node.outerHTML.slice(0, 2000)));
    };
    const strip = node => {
        const style = getComputedStyle(node), box = node.getBoundingClientRect(), text = (node.textContent || '').replace(/\s/g, '');
        if (/^[★☆⭐✩✪✭✮✯\uFE0F]{3,11}$/u.test(text) && !node.children.length) return true;
        if (text || node.children.length > 1 || box.width < 2.5 * box.height) return false;
        const repeat = style.maskImage && style.maskImage !== 'none' ? style.maskRepeat : style.backgroundImage !== 'none' ? style.backgroundRepeat : '';
        return /repeat-x|^repeat$|^repeat no-repeat$/.test(repeat) && box.height <= 64 && !/gradient/.test(style.backgroundImage);
    };
    const matches = [], taken = [];
    for (const node of [...document.querySelectorAll('body *')].slice(0, 8000)) {
        if (matches.length >= 12) break;
        if (['SCRIPT', 'STYLE', 'svg', 'path', 'OPTION'].includes(node.localName) || node.closest('svg') || taken.some(other => other.contains(node)) || !shown(node)
            || node.closest('[hidden],[aria-hidden="true"],button,a[aria-label]')) continue;
        const asset = node.localName === 'img';
        if (asset ? !(node.complete && node.naturalWidth && hint.test((node.currentSrc || node.src).split('?')[0].split('/').pop())) : !(row(node) || strip(node))) continue;
        const kind = asset ? 'asset' : 'stars';
        const ids = [node.getAttribute('aria-labelledby'), node.getAttribute('aria-describedby')].filter(Boolean).join(' ').split(/\s+/).filter(Boolean);
        const group = node.closest('[role=img],[role=meter],figure,[aria-label]:not(main):not(nav):not(section):not(body)');
        const own = ['alt', 'aria-label', 'title', 'aria-valuetext', 'aria-valuenow'].flatMap(key => [node.getAttribute(key), group?.getAttribute(key)]);
        const inside = [...node.querySelectorAll('[aria-label],[title],[alt]')].map(el => el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('alt'));
        const hidden = [...node.childNodes].filter(child => child.nodeType === 1 && !shown(child)).map(child => child.textContent);
        const words = [...own, ...inside, ...hidden, ...ids.map(id => document.getElementById(id)?.textContent),
            node.previousElementSibling?.innerText, node.nextElementSibling?.innerText].filter(Boolean).join(' | ');
        taken.push(node);
        if (states(words)) continue;
        const css = selector(node);
        if (css.length <= 200 && document.querySelectorAll(css).length === 1 && document.querySelector(css) === node) {
            matches.push({selector: css, mechanism: kind});
        }
    }
    return matches;
}"""


async def unnamed_visual_ratings(page) -> list[dict[str, str]]:
    return await page.evaluate(_VISUAL_RATINGS)
