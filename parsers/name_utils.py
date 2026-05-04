"""
Utilities for matching Chinese and English versions of the same person's name
using pinyin transliteration.
"""
import re


def has_chinese(s: str) -> bool:
    return any('\u4e00' <= c <= '\u9fff' for c in s)


def pinyin_name_match(name_a: str, name_b: str) -> bool:
    """
    Return True if name_a and name_b are likely the same person written in
    Chinese and English (pinyin) respectively.

    Handles:
      - Chinese order:  '赖际舟' ↔ 'Lai Ji Zhou' / 'Lai Jizhou'
      - Western order:  '赖际舟' ↔ 'Ji Zhou Lai' / 'Jizhou Lai'
      - Initials:       '赖际舟' ↔ 'J. Z. Lai' / 'Jizhou L.'
      - Combined syllables: 'Jizhou' counts as ji+zhou

    Only attempts matching when one name contains Chinese and the other does not.
    Requires the `pypinyin` package; returns False if it is not installed.
    """
    try:
        from pypinyin import lazy_pinyin
    except ImportError:
        return False

    a_cn = has_chinese(name_a)
    b_cn = has_chinese(name_b)
    if a_cn == b_cn:
        return False

    cn_name = name_a if a_cn else name_b
    en_name = name_b if a_cn else name_a

    # Only handle typical Chinese personal names of 2-5 characters
    cn_chars = [c for c in cn_name if '\u4e00' <= c <= '\u9fff']
    if not (2 <= len(cn_chars) <= 5):
        return False

    pinyin = [p.lower() for p in lazy_pinyin(cn_name)]
    en_parts = [t.strip('.,').lower() for t in re.split(r'[\s\-]+', en_name)]
    en_parts = [t for t in en_parts if t]

    if not pinyin or not en_parts:
        return False

    # Build candidate orderings to try:
    #
    #   1. Original (Chinese order, surname first):
    #      赖际舟 → [lai, ji, zhou]  matches "Lai Ji Zhou" / "Lai Jizhou"
    #
    #   2. Western order (surname moved to END, not full reversal):
    #      赖际舟 → [ji, zhou, lai]  matches "Ji Zhou Lai" / "Jizhou Lai"
    #      This is correct for 1-char surnames; for 2-char surnames try both splits.
    #
    #   3. Full reversal (kept for 2-char names like 张三 ↔ San Zhang):
    #      赖际舟 → [zhou, ji, lai]
    #
    orderings = [pinyin, list(reversed(pinyin))]
    # Western order: surname (first 1 or 2 chars) moved to the end
    for surname_len in range(1, min(3, len(pinyin))):
        western = pinyin[surname_len:] + pinyin[:surname_len]
        if western not in orderings:
            orderings.append(western)

    return any(_cover_match(order, en_parts) for order in orderings)


def _cover_match(py: list, ep: list) -> bool:
    """
    Check whether the English parts `ep` exactly cover the pinyin syllables `py`,
    where each English token may:
      - equal one pinyin syllable exactly  ("zhou" = "zhou")
      - be a single initial letter          ("z"    matches "zhou")
      - be two or more syllables merged     ("jizhou" = "ji"+"zhou")

    Uses recursive backtracking; fast enough for names (≤5 syllables).
    """
    def go(pi: int, ei: int) -> bool:
        # Both exhausted simultaneously → success
        if pi == len(py) and ei == len(ep):
            return True
        if pi >= len(py) or ei >= len(ep):
            return False

        e = ep[ei]

        # Single initial: must match start of current syllable only
        if len(e) == 1:
            if py[pi].startswith(e):
                return go(pi + 1, ei + 1)
            return False

        # Try to match ep[ei] against py[pi], py[pi:pi+2], py[pi:pi+3] ...
        combined = ""
        for k in range(1, len(py) - pi + 1):
            combined += py[pi + k - 1]
            if combined == e:
                return go(pi + k, ei + 1)
            if len(combined) >= len(e):
                break  # already too long, no point continuing

        return False

    return go(0, 0)
