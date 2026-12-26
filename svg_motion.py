"""Offline estimates of declarative SVG motion. Never execute model output."""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET


PRIMITIVES = frozenset({'path', 'circle', 'ellipse', 'rect', 'polygon', 'polyline', 'line'})
_SMIL = {'animate', 'animateTransform', 'animateMotion'}
_CLOCK = re.compile(r'(?:\d+(?:\.\d+)?|\.\d+)(?:ms|s|min|h)?|(?:\d+:)?\d\d:\d\d(?:\.\d+)?')
_KEYFRAMES = re.compile(r'@(?:-webkit-)?keyframes\s+([\w-]+)\s*\{((?:[^{}]|\{[^{}]*\})*)\}', re.I)


def requests_animation(prompt: str) -> bool:
    text = re.sub(
        r"\b(?:no|without|avoid|do not|don't|non[- ]?)(?:\s+use)?(?:\s+any)?\s*(?:animated?|animations?|motion|smil|keyframes)\b"
        r"|(?:不要|不用|无需|禁止|不加|不需要|无)(?:使用|添加)?(?:任何)?(?:动画|动图|动态|运动|转动|旋转)",
        "", prompt.lower(),
    )
    if re.search(r'\b(?:static (?:svg|image|drawing|picture)|still image)\b|静态(?:图|作品|svg)', text):
        return False
    return bool(re.search(
        r'\b(?:animat\w*|motion|moving|spin(?:ning)?|rotat\w*|loop\w*|keyframes|smil|repeatcount)\b'
        r'|动态|动图|动画|动起来|转动|旋转|滚动|循环|摆动', text,
    ))


def _tag(el: ET.Element) -> str:
    return el.tag.rsplit('}', 1)[-1]


def _href(el: ET.Element) -> str:
    return el.get('href', el.get('{http://www.w3.org/1999/xlink}href', ''))


def drawable_elements(root: ET.Element) -> set[ET.Element]:
    """Exclude hidden subtrees, empty groups and unused definitions. Follow local use references once."""
    ids = {'#' + e.get('id'): e for e in root.iter() if e.get('id')}
    stack = [root]
    seen = set()
    parents = {}
    visible = set()
    while stack:
        el = stack.pop()
        if el in seen:
            continue
        seen.add(el)
        tag = _tag(el)
        if (tag in {'defs', 'metadata', 'foreignObject', 'clipPath', 'mask', 'pattern', 'style', 'script'}
                or el.get('display') == 'none' or el.get('visibility') == 'hidden'
                or re.search(r'(?:display\s*:\s*none|visibility\s*:\s*hidden)\b', el.get('style', ''), re.I)):
            continue
        if tag == 'use' and _href(el) in ids:
            stack.append(ids[_href(el)])
            visible.add(el)
        if tag in PRIMITIVES or tag in {'text', 'image'}:
            visible.add(el)
        for child in el:
            if _tag(child) != 'symbol':
                parents[child] = el
                stack.append(child)
    for el in list(visible):
        while el in parents and parents[el] not in visible:
            el = parents[el]
            visible.add(el)
    return visible


def _positive_clock(value: str) -> bool:
    return bool(_CLOCK.fullmatch(value) and re.search('[1-9]', value))


def _repeats(count: str, infinite: str) -> bool:
    return count == infinite or bool(re.fullmatch(r'(?:\d+(?:\.\d*)?|\.\d+)', count) and float(count) > 0)


def _smil_changes(el: ET.Element, target: ET.Element, ids: dict) -> bool:
    attr = el.get('attributeName', '').strip()
    tag = _tag(el)
    if tag != 'animateMotion' and (not attr or attr.lower().endswith('href')):
        return False
    if tag == 'animateTransform' and el.get('type', 'translate') not in {'rotate', 'translate', 'scale', 'skewX', 'skewY'}:
        return False
    if not _positive_clock(el.get('dur', '').strip()):
        return False
    def can_start(time: str) -> bool:
        sync = re.match(r'([\w-]+)\.(?:begin|end)\b', time)
        return bool(_CLOCK.fullmatch(time.lstrip('+-')) or (sync and '#' + sync[1] in ids))

    if not any(can_start(t.strip()) for t in el.get('begin', '0s').split(';')):
        return False
    if not _repeats(el.get('repeatCount', '1').strip(), 'indefinite'):
        return False
    repeat_dur = el.get('repeatDur', 'indefinite').strip()
    if repeat_dur != 'indefinite' and not _positive_clock(repeat_dur):
        return False
    if tag == 'animateMotion':
        path = el.get('path', '')
        for child in el:
            if _tag(child) == 'mpath' and _href(child) in ids:
                path = ids[_href(child)].get('d', '')
        if path:
            return bool(re.search('[LlHhVvCcSsQqTtAa]', path) or len(re.findall(r'\d+', path)) >= 4)
    if 'values' in el.attrib:
        return len({v.strip() for v in el.get('values').split(';') if v.strip()}) > 1
    dest = el.get('to', '').strip()
    if dest:
        return dest != el.get('from', target.get(attr, '')).strip()
    return bool(re.search('[1-9]', el.get('by', '')))


def _changing_keyframes(body: str) -> bool:
    props = {}
    for times, block in re.findall(r'(?:^|(?<=\}))([^{}]+)\{([^{}]*)\}', body):
        for decl in block.split(';'):
            key, _, value = decl.strip().partition(':')
            if not value.strip() or key.startswith('animation-'):
                continue
            frames = props.setdefault(key, {})
            for time in times.split(','):
                frames[time.strip().replace('from', '0%').replace('to', '100%')] = value.strip()
    # A single "to" frame interpolates from the underlying value.
    return any(len(set(f.values())) > 1 or not {'0%', '100%'} <= f.keys() for f in props.values())


def _css_animations(style: str, names: set[str]):
    """Resolve common shorthand, longhands and comma-separated lists in source order."""
    fields = {}
    for field, value in re.findall(r'(?:^|;)\s*(?:-webkit-)?animation(?:-([\w-]+))?\s*:\s*([^;]+)', style, re.I):
        # Commas inside timing functions are not list separators.
        items = re.sub(r'\([^()]*\)|!\s*important', '', value, flags=re.I).strip().split(',')
        if field:
            fields[field.lower()] = [x.strip() for x in items]
            continue
        fields = {'name': [], 'duration': [], 'iteration-count': [], 'play-state': []}
        for item in items:
            tokens = item.split()
            fields['name'].append(next((t for t in tokens if t in names), ''))
            fields['duration'].append(next((t for t in tokens if re.fullmatch(r'-?[\d.]+m?s', t)), ''))
            fields['iteration-count'].append(next((t for t in tokens if t == 'infinite' or re.fullmatch(r'[\d.]+', t)), '1'))
            fields['play-state'].append('paused' if 'paused' in tokens else 'running')
    for i, name in enumerate(fields.get('name', [])):
        def get(key, default):
            values = fields.get(key, [default])
            return values[i % len(values)]
        count = get('iteration-count', '1')
        duration = get('duration', '0s')
        if (name in names and duration.endswith('s') and _positive_clock(duration) and get('play-state', '') != 'paused'
                and _repeats(count, 'infinite')):
            yield name, count == 'infinite'


def without_keyframes(css: str) -> str:
    return _KEYFRAMES.sub('', css)


def _animation_styles(css: str, visible: set, root: ET.Element):
    # Index common class, id and tag selectors once, including compound selectors like g.wheel.
    index = {'*': visible, ':root': {root}}
    styles = {}
    for el in visible:
        keys = [_tag(el), *('.' + c for c in el.get('class', '').split())]
        if el.get('id'):
            keys.append('#' + el.get('id'))
        for key in keys:
            index.setdefault(key, set()).add(el)
    parents = {child: el for el in visible for child in el if child in visible}
    for selectors, style in re.findall(r'(?:^|(?<=[{}]))([^{}]+)\{([^{}]*)\}', without_keyframes(css)):
        if 'animation' not in style.lower():
            continue
        for selector in selectors.split(','):
            # Common descendant and direct-child selectors. Skip unsupported combinators.
            chain = re.sub(r'\s*>\s*', '>', selector.strip()).split()
            if not chain:
                continue
            matches = None
            for group in chain:
                for i, subject in enumerate(group.split('>')):
                    parts = re.findall(r'[.#]?[\w-]+|\*|:root', subject)
                    if not parts or ''.join(parts) != subject or any(k not in index for k in parts):
                        matches = set()
                        break
                    candidates = set.intersection(*(index[k] for k in parts))
                    if matches is None:
                        matches = candidates
                    elif i:
                        matches = {el for el in candidates if parents.get(el) in matches}
                    else:
                        children = set()
                        for el in candidates:
                            ancestor = parents.get(el)
                            while ancestor is not None and ancestor not in matches:
                                ancestor = parents.get(ancestor)
                            if ancestor is not None:
                                children.add(el)
                        matches = children
                if not matches:
                    break
            for el in matches:
                styles.setdefault(el, []).append(style)
    for el in visible:
        inline = re.sub(r'/\*[\s\S]*?\*/', '', el.get('style', ''))
        if el in styles or inline:
            yield el, ';'.join([*styles.get(el, []), inline])


def analyze_motion(root: ET.Element | None, visible: set[ET.Element], css: str) -> dict:
    """Count changing bindings and distinct targets independently. This is not a pixel renderer."""
    frames = {name: _changing_keyframes(body) for name, body in _KEYFRAMES.findall(css)}
    names = {name for name, changes in frames.items() if changes}
    targets = set()
    bound = set()
    loops = False
    smil = declarations = 0
    none = bool(re.search(r'\banimation(?:-name)?\s*:\s*none\b', css, re.I))
    if root is not None:
        ids = {'#' + e.get('id'): e for e in root.iter() if e.get('id')}
        for parent in root.iter():
            for el in parent:
                if _tag(el) not in _SMIL:
                    continue
                declarations += 1
                target = ids.get(_href(el)) if _href(el) else parent
                if target in visible and _smil_changes(el, target, ids):
                    targets.add(target)
                    smil += 1
                    loops |= (el.get('repeatCount', '').strip() == 'indefinite' and
                              el.get('repeatDur', 'indefinite').strip() == 'indefinite' and
                              el.get('end', 'indefinite').strip() == 'indefinite')
        if frames and visible:
            for el, style in _animation_styles(css, visible, root):
                none |= bool(re.search(r'\banimation(?:-name)?\s*:\s*none\b', style, re.I))
                for name, infinite in _css_animations(style, names):
                    targets.add(el)
                    bound.add(name)
                    loops |= infinite
    return dict(smil_anims=smil, smil_declarations=declarations, css_keyframes=len(frames),
                bound_css_anims=len(bound), animation_none_only=none and not bound,
                anim_count=smil + len(bound), animation_targets=len(targets),
                has_animation=bool(targets), has_loop=loops)
