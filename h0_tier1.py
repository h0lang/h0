"""Tier-1 Immutable Core Hangul Glyph registry & Canonical Core Tape normalizer.

Separates H0's Hangul glyphs into:
  - Tier 1 (Immutable Core): register-independent language operators, numeric/type
    prefixes, endian loads/stores, text/string/record/vector opcodes, and standard
    constants. Permanently fixed for zero-guide LoRA fine-tuning and stable editing.
  - Tier 2 (Dense Wire Macros): register-specific or section-ordinal macros used
    for extreme OTA/archive packing (`h0 pack --tokens ...`).
"""
from h0_glyphs import GLYPHS, INLINE_GLYPHS, NUMBER_GLYPHS, strip_comment, word_parts
from h0_tape import MODULE_CALLS, flatten_section

# Immutable language-level core glyphs (register-independent, project-independent).
TIER1_CATEGORIES = {
    "constants": ("수", "가", "명", "서", "음", "너", "느", "던"),
    "control": ("다", "염", "갖", "광", "함"),
    "narrow_unsigned": ("몰", "솔", "싸", "왕"),
    "signed": ("맛", "몇", "됩", "득", "딩", "랍", "큰", "요", "일", "만"),
    "boolean": ("밖", "밤"),
    "floats": ("몸", "됐", "됨", "램", "옵", "왜", "웹", "존", "찍", "착"),
    "memory_le": ("탈", "팔", "팬", "혁", "혈", "혹"),
    "memory_be": ("핑", "윈", "짐", "욱", "물", "픽"),
    "text": ("읽", "끝", "쳐", "킬", "념", "닌", "님", "덕"),
    "records_vectors": ("벽", "삭", "팩", "브", "블", "살", "벨", "홀", "셜", "슨", "룸", "룹"),
    "bitwise_intrinsics": ("당", "치", "바", "곱"),
}

TIER1_SPELLING = {}
for _cat, _glyphs in TIER1_CATEGORIES.items():
    for _g in _glyphs:
        if _g in NUMBER_GLYPHS:
            TIER1_SPELLING[_g] = NUMBER_GLYPHS[_g]
        elif _g in INLINE_GLYPHS:
            TIER1_SPELLING[_g] = INLINE_GLYPHS[_g]
        elif _g in GLYPHS:
            TIER1_SPELLING[_g] = GLYPHS[_g]

TIER1_GLYPHS = frozenset(TIER1_SPELLING.keys())

# Reverse map from ASCII Tape spelling -> Tier-1 Hangul glyph (longest-first for deterministic packing).
_ASCII_TO_TIER1 = sorted(
    ((spelling, glyph) for glyph, spelling in TIER1_SPELLING.items()),
    key=lambda item: (-len(item[0]), item[0]),
)

# All Tier-2 macros = everything in GLYPHS or MODULE_CALLS that is NOT in Tier-1.
ALL_EXPANSIONS = GLYPHS | {glyph: f":{slot}.{section}" for glyph, (slot, section) in MODULE_CALLS.items()}
TIER2_EXPANSIONS = {
    glyph: flatten_section(spelling)
    for glyph, spelling in ALL_EXPANSIONS.items()
    if glyph not in TIER1_GLYPHS
}


def expand_tier2(source):
    """Expand all Tier-2 contextual macros while preserving Tier-1 immutable core glyphs."""
    out_lines = []
    for line in source.split("\n"):
        code = strip_comment(line)
        comment = line[len(code):]
        pieces = []
        for literal, span in word_parts(code):
            if literal:
                pieces.append(span)
            else:
                text = span
                # Expand iteratively in case a Tier-2 macro contains another Tier-2 macro,
                # stopping cleanly at Tier-1 glyphs.
                for _ in range(3):
                    replaced = "".join(TIER2_EXPANSIONS.get(ch, ch) for ch in text)
                    if replaced == text:
                        break
                    text = replaced
                pieces.append(text)
        out_lines.append("".join(pieces) + comment)
    return "\n".join(out_lines)


def pack_tier1(source):
    """Apply ONLY Tier-1 immutable core glyphs to ASCII/expanded Tape outside string literals."""
    expanded = expand_tier2(source)
    out_lines = []
    for line in expanded.split("\n"):
        code = strip_comment(line)
        comment = line[len(code):]
        pieces = []
        for literal, span in word_parts(code):
            if literal:
                pieces.append(span)
            else:
                text = span
                for spelling, glyph in _ASCII_TO_TIER1:
                    if spelling in text:
                        # Avoid partial numeric matches like replacing '65535' inside '1655350'.
                        if spelling.isdigit():
                            import re
                            text = re.sub(rf"(?<![0-9]){re.escape(spelling)}(?![0-9])", glyph, text)
                        else:
                            text = text.replace(spelling, glyph)
                pieces.append(text)
        out_lines.append("".join(pieces) + comment)
    return "\n".join(out_lines)


def classify_source_glyphs(source):
    """Return (tier1_used, tier2_used) sorted tuples for a Tape source string."""
    t1, t2 = set(), set()
    for line in source.splitlines():
        for literal, span in word_parts(strip_comment(line)):
            if literal:
                continue
            for ch in span:
                if ch in TIER1_GLYPHS:
                    t1.add(ch)
                elif ch in ALL_EXPANSIONS:
                    t2.add(ch)
    return tuple(sorted(t1)), tuple(sorted(t2))


def tier1_cheat_sheet():
    """Emit a compact, fixed ~250-token Tier-1 core reference for LoRA system prompts."""
    lines = ["# H0 Tier-1 Immutable Core Glyphs"]
    for cat, glyphs in TIER1_CATEGORIES.items():
        pairs = " ".join(f"{g}={TIER1_SPELLING[g]}" for g in glyphs if g in TIER1_SPELLING)
        lines.append(f"- {cat}: {pairs}")
    return "\n".join(lines) + "\n"
