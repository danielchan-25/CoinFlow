"""Helpers for verifying and re-reading a rewards task list."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from typing import TypeVar

from droidfleet import ocr

Page = TypeVar("Page")
Fingerprint = dict[str, float]


def fingerprint(lines: Iterable[tuple[str, float, float]]) -> Fingerprint:
    rows = {}
    for text, x, y in lines:
        if not (0.04 <= x <= 0.65 and 0.16 <= y <= 0.86):
            continue
        label = "".join(re.findall(r"[\u4e00-\u9fff]", text))
        if len(label) >= 4:
            rows[label] = y
    return rows


def same_position(before: Fingerprint, after: Fingerprint) -> bool:
    aligned = sum(abs(before[text] - after[text]) <= 0.012 for text in before.keys() & after.keys())
    return aligned >= 2 and aligned >= min(len(before), len(after)) * 0.65


def rewind(initial: Page, *, read: Callable[[], Page], scroll_up: Callable[[Page], None],
           is_list: Callable[[Page], bool], at_top: Callable[[Page], bool],
           position: Callable[[Page], Fingerprint], max_swipes: int = 12) -> Page | None:
    """Rewind the list and require a top marker after a swipe no longer moves it."""
    current = initial
    previous: Fingerprint = {}
    previous_page = initial
    stationary = 0
    for attempt in range(max_swipes + 1):
        if not is_list(current):
            current = read()
            if not is_list(current):
                return None
        visible = position(current)
        stationary = stationary + 1 if same_position(previous, visible) else 0
        same_single_row = (len(visible) == len(previous) == 1 and any(
            abs(visible[text] - previous[text]) <= .012 for text in visible.keys() & previous.keys()))
        if attempt and (stationary or same_single_row) and at_top(current) and (
                stationary or at_top(previous_page)):
            return current
        if stationary >= 2:
            return None
        if attempt < max_swipes:
            previous = visible
            previous_page = current
            scroll_up(current)
            current = read()
    return None


def focused_ocr(screen: ocr.Screen) -> ocr.Screen | None:
    """Read titles and buttons separately, preserving their original screen coordinates."""
    if not screen.png or screen.width >= screen.height:
        return None
    columns = ((0.025, 0.68), (0.64, 0.98))
    top, bottom = 0.12, 0.88
    middle = 0.66
    groups = []
    for index, (left, right) in enumerate(columns):
        bounds = (round(left * screen.width), round(top * screen.height),
                  round(right * screen.width), round(bottom * screen.height))
        groups.append([line for line in ocr.read_crop(screen, bounds) if (line.x >= middle) == bool(index)])
    if not any(groups):
        return None
    cropped = [line for group in groups for line in group]

    def refined(line: ocr.Line) -> bool:
        original = re.sub(r"\s+", "", line.text)
        return top <= line.y <= bottom and any(
            abs(item.y - line.y) <= .015 and item.max_x > line.min_x and item.min_x < line.max_x
            and re.sub(r"\s+", "", item.text) in original for item in cropped
        )

    lines = [line for line in screen.lines if not refined(line)]
    lines.extend(cropped)
    return ocr.Screen(screen.png, screen.width, screen.height, lines)
