"""Telegram message fitting: split an over-long HTML text without losing or altering content.

A sealed forecast must reach the user even when one card or diagnostic line grows past
Telegram's limit. Text is divided at line boundaries; a single line longer than the limit is
divided between characters (never inside a tag or an entity). Tags still open at a cut are
closed in that piece and reopened in the next one, so every piece is valid HTML on its own.
"""
import re

TELEGRAM_LIMIT = 4096                  # UTF-16 code units
_ATOM = re.compile(r'<[^<>]+>|&(?:#\d+|#x[0-9a-fA-F]+|\w+);|[\s\S]')
_TAG = re.compile(r'<(/?)([a-zA-Z][\w-]*)[^<>]*>')


def units(text):
    return len(text.encode('utf-16-le')) // 2


def _closing(stack):
    return ''.join(f'</{name}>' for _, name in reversed(stack))


def _track(stack, text):
    """Open tags after ``text``, as [(opening tag, name), ...]."""
    stack = list(stack)
    for match in _TAG.finditer(text):
        name = match.group(2).lower()
        if not match.group(1):
            stack.append((match.group(0), name))
        elif stack and stack[-1][1] == name:
            stack.pop()
    return stack


def split_html(text, limit=TELEGRAM_LIMIT):
    """[text] when it fits; otherwise pieces of at most ``limit`` units in the original order."""
    if units(text) <= limit:
        return [text]
    pieces, current, stack, filled = [], '', [], False

    def cut():
        nonlocal current, filled
        pieces.append(current + _closing(stack))
        current, filled = ''.join(tag for tag, _ in stack), False

    def fits(addition, after):
        return units(current + addition + _closing(after)) <= limit

    for line in text.split('\n'):
        addition = '\n' + line if filled else line
        after = _track(stack, line)
        if not fits(addition, after) and filled:
            cut()
            addition = line
        if fits(addition, after):
            current, stack, filled = current + addition, after, True
            continue
        for atom in _ATOM.findall(addition):                 # one line alone exceeds the limit
            after = _track(stack, atom)
            if not fits(atom, after):
                if not filled:
                    raise ValueError('TELEGRAM_MESSAGE_LIMIT_TOO_SMALL')
                cut()
            current, stack, filled = current + atom, after, True
    if filled:
        pieces.append(current + _closing(stack))
    return [piece for piece in pieces if _TAG.sub('', piece).strip()]


def fit_blocks(blocks, limit):
    """Blocks for elite_render.split_blocks: each one within ``limit``."""
    return [piece for block in blocks for piece in split_html(block, limit)]
