"""Stable Hangul spellings for Tape fragments and BPE-based packing."""
from base64 import b64encode
from bisect import bisect_left
from functools import lru_cache
import re

from h0_syntax import MAX_REPEAT_LITERAL, decode_bytes, quote_bytes

# Shuffled from the syllables that are single tokens in both encodings.
# The assignment is fixed so its meaning never depends on a random seed.
BASE_GLYPHS = {
    "진": "Qa*bb",
    "러": "11400714819323198485",
    "수": "18446744073709551615",
    "경": "Qa",
    "고": "+ab",
    "드": "+c1",
    "자": "*bb",
    "산": "%ab",
    "원": "Za",
    "환": "Ba0",
    "비": "Bb0",
    "출": "Za0",
    "우": "Za1",
    "록": "@a",
    "운": "W1",
    "나": "'1",
    "체": "`1",
    "제": "Kac",
    "구": "]eb",
    "턴": "+Ba0",
    "인": "GcZa",
    "공": "^bSb",
    "류": "^bTb",
    "회": ":2ba",
    "게": "e0",
    "크": "Ef0",
    "리": "Bac",
    "세": "P*b",
    "료": "P^",
    "내": "Ef255",
}

HOST_GLYPHS = {
    "능": "+_h0_host_get",
    "로": "+_h0_host_put",
    "들": '+_h0_host_stdin"a',
    "라": "+_h0_host_stdout'a",
    "니": "+_h0_host_flush",
    "래": "+_h0_host_stderr'a",
    "른": "+_h0_host_flush_error",
    "결": "+_h0_host_file_open'a",
    "첨": "+_h0_host_file_append'a",
    "편": "+_h0_host_file_update'a",
    "닷": '+_h0_host_file_read_handle"b',
    "그": "+_h0_host_file_write_handle'b",
    "디": "+_h0_host_file_close",
    "옮": "+_h0_host_file_seek",
    "잭": "+_h0_host_tcp_listen",
    "젠": "+_h0_host_tcp_port",
    "짓": "+_h0_host_tcp_accept",
    "찬": '+_h0_host_tcp_read"b',
    "척": "+_h0_host_tcp_write'b",
    "찍": "+_h0_host_tcp_close",
    "저": "+_h0_host_file_replace'ab",
}

HEADER_GLYPHS = {
    "남": "1-",
    "난": "2-",
    "객": "3-",
    "극": "1-'a",
    "긴": "2-'a",
    "날": "1-'a~",
    "낼": "2-'a~",
    "겠": "2-`a",
}

HEADER_BODY_GLYPHS = {
    "곡": "1-'a\n:",
    "준": "2replace'ab\n:>'",
}

NUMBER_GLYPHS = {"너": r"\m", "느": r"\k", "던": r"\j"}
REGISTER_GLYPHS = {glyph: f"${index}" for index, glyph in enumerate("새샵석섭셀셔셌셨슈슘슴슷싱았앙앤", 26)}

MASK_PREFIXES = {255: "덤", 65535: "녁", 4294967295: "랙"}
FIELD_PREFIXES = {255: "닥", 65535: "란", 4294967295: "렉"}

INLINE_GLYPHS = BASE_GLYPHS | {
    "곱": r"\%",
    "빈": r"\t",
    "삭": r"\H!",
    "살": "%g",
    "벽": r"\H",
    "팩": r"\H@",
    "브": "%p",
    "블": "%w",
    "벨": r"\RU",
    "홀": r"\PU",
    "셜": r"\+U",
    "슨": r"\>U",
    "룸": r"\MU",
    "룹": r"\MQ",
    "률": r"\MI",
    "르": r"\ME",
    "릭": r"\MD",
    "린": r"\MC",
    "릴": r"\MB",
    "림": "%oU",
    "립": "%oY",
    "릿": "%oK",
    "망": "%oQ",
    "맨": "%oI",
    "멀": "%oE",
    "멘": "%oH",
    "며": "%oJ",
    "몬": "%oF",
    "므": "%oD",
    "밍": "%oC",
    "벤": "%oB",
    "련": r"\GU",
    "렬": r"\GY",
    "렴": r"\GK",
    "렵": r"\GQ",
    "렸": r"\GI",
    "령": r"\GE",
    "례": r"\GH",
    "론": r"\GJ",
    "롤": r"\GF",
    "롭": r"\GD",
    "롯": r"\GC",
    "루": r"\GB",
    "랑": "%aU",
    "랜": "%aY",
    "랩": "%aK",
    "랫": "%aQ",
    "략": "%aI",
    "량": "%aE",
    "럭": "%aH",
    "럴": "%aJ",
    "럼": "%aF",
    "럽": "%aD",
    "렇": "%aC",
    "렌": "%aB",
    "렛": "%mQ",
    "려": "%mI",
    "갖": r"\D",
    "램": r"\A",
    "옵": r"\Yu",
    "왜": r"\Yi",
    "웹": r"\YU",
    "존": r"\YI",
    "찍": r"\Yf",
    "착": r"\YF",
    "됩": r"\Z8",
    "득": r"\Z6",
    "딩": r"\Z2",
    "랍": r"\Zw",
    "큰": r"\N\Zw",
    "탈": r"\B2",
    "팔": r"\B4",
    "팬": r"\B8",
    "혁": r"\Q2",
    "혈": r"\Q4",
    "혹": r"\Q8",
    "없": "?O<Za8>b-Za8.",
    "있": "@8",
    "배": "+g1",
    "가": "65535",
    "명": "4294967295",
    "서": "2147483648",
    "음": "9223372036854775808",
    "요": "\\d",
    "일": "\\r",
    "만": "\\e",
    "다": "\\i",
    "염": "\\x",
    "바": "\\y",
    "밖": "\\h",
    "밤": "\\q",
    "읽": "\\w",
    "핑": "\\BH",
    "윈": "\\BW",
    "짐": "\\BD",
    "욱": "\\QH",
    "물": "\\QW",
    "픽": "\\QD",
    "끝": "\\a4",
    "쳐": "\\a5",
    "킬": "\\a6",
    "념": "\\C",
    "닌": "\\J",
    "님": "\\F",
    "덕": "\\U",
    "맛": "\\I",
    "몇": "\\N",
    "델": "%I",
    "몰": "\\8",
    "솔": "\\6",
    "싸": "\\2",
    "왕": "\\W",
    "몸": "\\L",
    "됐": "\\V",
    "됨": "\\X",
    "설": "\\ya",
    "든": "Xac^*c3b",
    "부": "@ZbXb",
    "하": ":0ab",
    "사": "Wb 3",
    "기": "c*c3",
    "력": "I/ab",
    "번": "%*c",
    "어": "c+c",
    "조": ":0c",
    "위": ".F7",
    "는": "\\i<ZaZbZaZb",
    "검": "@\\i<ZaZbZaZbXacBbc",
    "반": "@\\i<ZaZbZaZbXbcBac",
    "모": "XacBbc",
    "연": "\\i<ZabZab",
    "예": "\\i<Za3Za3",
    "초": "\\i<Za4Za4",
    "중": "\\i<Za7Za7",
    "최": "\\i<Za16Za16",
    "동": "\\i<abab",
    "된": "\\i>abab",
    "각": "L-a48 9",
    "갈": "48 9",
    "녀": "97 25",
    "더": "192 128",
    "필": "Xab",
    "클": "Xab^Bab",
    "추": "@Za",
    "처": "Xab+Bab",
    "종": "Xab-Bab",
    "포": "Xac+Bac",
    "프": "Xac-Bac",
    "지": "Q\\i<ZaZbZaZb^BacBbc",
    "거": "+_h0_host_",
    "당": "\\l",
    "성": "\\la",
    "치": "\\t",
    "미": "\\ta",
    "함": "\\f",
    "광": "Q@",
    "작": "\\f1",
    "이": "\\g",
    "입": "\\g1",
    "전": "\\p2ZaEBac",
    "후": "\\p3ZaEBad",
    "앞": ":>'",
    "직": ":<'",
    "받": "::'",
    "까": ":0a",
    "깔": ":1'",
    "깨": ":5'",
    "낌": ":2bc",
    "납": ":4d",
    "났": ":1d",
    "낸": ":1a",
    "맞": ":9b",
    "넘": ":4cb",
    "돌": ":7cb",
    "막": ":11",
    "람": "Y:11",
    "첫": ":38",
    "잠": ':4"',
    "맥": "?d.1",
    "쇄": "?AEBa-b2 10 AEBa-b1 13 EBa-b3 13.H+b1",
    "황": "1844674407370955161",
    "활": "?!Za.",
    "확": "?GbTZa3.",
    "탁": "18446744073709551615.18446744073709551615",
    "칙": "?DZaZb.0",
    "같": "?AEBa-b2 10AEBa-b1 13EBa-b3 13.H+b1",
    "계": "?O!cADa10ADa13Da256.F1",
    "등": "?O>b1844674407370955161AEb1844674407370955161>a53.F1",
    "때": "@ZcXa+bdBcd",
    "마": "?O>d9O>b1844674407370955161AEb1844674407370955161>d5.J",
    "걸": "A!%a4O%a100!%a400",
    "균": "Qab",
    "잔": "|&-a1N&a1&Ta1 1",
    "겁": "Vb0",
    "것": "\\vbc",
    "귀": "?O!d",
    "담": "?O!",
    "닝": "?D&",
    "규": "?!Zb",
    "근": "?!Zc",
    "급": "W<cZb",
    "김": "+ZbZc",
    "격": "+e1",
    "돈": "+b1",
    "돼": "-c1",
    "겼": "+-+d/d4/d100/d400",
    "곤": "+48%",
    "널": "+48%a10",
    "넷": "+48%b10",
    "노": "?b 1 1",
    "년": "?<dZb",
    "네": "?<b3b3",
    "논": "Q'a",
    "녕": "A!bE",
    "골": "+48/",
    "갑": "b+cb",
    "감": "+bc",
    "뜻": "+-a48*b10",
    "칠": "\\vc-dZb",
    "덜": "Vc0f",
    "금": "-'a",
    "건": "-'a~",
    "견": "-`a",
    "대": ".",
    "한": "+",
    "민": " 80 ",
    "국": " 2 ",
} | HOST_GLYPHS | HEADER_GLYPHS | NUMBER_GLYPHS | REGISTER_GLYPHS | {
    glyph: f"&{mask}" for mask, glyph in MASK_PREFIXES.items()
} | {
    glyph: f"&{mask}T" for mask, glyph in FIELD_PREFIXES.items()
}

LINE_GLYPHS = {
    "보": "\n\\p",
    "버": "\nQZaBa",
    "글": "\n@ZaXa",
    "개": "\n@ZbXb",
    "상": "\n^bSb",
    "도": "\n.^",
    "되": "\n.+",
    "간": "\n@a ",
    "강": "\n@+a1",
    "곳": "-'a\n:",
    "교": "\nc:",
    "군": "\nd:",
    "굴": "\nc0",
    "늘": "\n?E",
    "과": "\nQa*bb",
    "값": "\nY:0 ",
    "시": "\n?>ZbZa.0\n@Zb\n?DBacBbc.0\n1",
    "십": "\n?>ZbZa.0\n@Zb 4\ndBac\neBbc\nf|e32\n?ADdeOD^de32>-f97 25.0\n1",
} | HEADER_BODY_GLYPHS

GLYPHS = INLINE_GLYPHS | LINE_GLYPHS
FLAT_GLYPHS = GLYPHS | {" ": "\n"}
WORD_OPENER = '\\s"'
BYTES_OPENER = '\\b"'
CHAR_OPENER = '\\c"'
STR_OPENER = '\\z"'
BYTE_FRAGMENTS = {
    "정": b"HTTP/1.1 200 OK\r\nContent-Length: ",
    "메": b"HTTP/1.1 ",
    "색": b"\r\nContent-Length: ",
    "째": b"\r\nConnection: close\r\n\r\n",
    "름": b"\r\n\r\n",
}
BYTE_FRAGMENT_PATTERNS = tuple(
    (glyph, spelling, re.compile(r"(?P<fragment>" + re.escape(spelling)
                       + r")|\\(?:\*[0-9]+:[0-9a-fA-F]{2}|x[0-9a-fA-F]{2}|.)"))
    for glyph, fragment in sorted(BYTE_FRAGMENTS.items(), key=lambda pair: -len(pair[1]))
    for spelling in (quote_bytes(fragment)[1:-1],)
)
WORD_REGION = re.compile(r'\\[sbcz]"(?:[^"\\\r\n]|\\[^\r\n])*(?:"|\\?(?=[\r\n]|$))')
HOST_HEADER = re.compile(r"^([0-9]+)(\+_h0_host_[^\n]+)$", re.MULTILINE)
HOST_SPELLINGS = {spelling: glyph for glyph, spelling in HOST_GLYPHS.items()}
HOST_CALLS = {glyph: HOST_GLYPHS[glyph][1:].partition("'")[0].partition('"')[0] + "\t"
              for glyph in "들라능니래결닷그디옮첨편잭젠짓찬척찍"}


def compact_host_headers(source):
    return HOST_HEADER.sub(lambda match: match[1] + HOST_SPELLINGS.get(match[2], match[2]), source)


def word_parts(text):
    start = 0
    for match in WORD_REGION.finditer(text):
        yield False, text[start:match.start()]
        yield True, match[0]
        start = match.end()
    yield False, text[start:]


def strip_comment(text):
    if not any(opener in text for opener in (WORD_OPENER, BYTES_OPENER, CHAR_OPENER, STR_OPENER)):
        return text.partition("#")[0]
    parts = []
    for literal, part in word_parts(text):
        before, marker, _ = part.partition("#") if not literal else (part, "", "")
        parts.append(before)
        if marker:
            break
    return "".join(parts)


def expand(text, *, flat=False):
    """Expand glyphs and map each resulting column back to its source column."""
    if not flat and (text.isascii() or not any(char in GLYPHS for char in text)):
        return text, None
    glyphs = FLAT_GLYPHS if flat else GLYPHS
    fragments = []
    for literal, part in word_parts(text):
        for char in part:
            pos = len(fragments)
            if not literal and char in HOST_CALLS and pos and text[pos - 1] == ":":
                fragments.append(HOST_CALLS[char])
            elif flat and not literal and char == ")" and pos and not text[pos - 1].isspace():
                fragments.append("\n)")
            else:
                fragments.append(char if literal else glyphs.get(char, char))
    columns = [column for column, piece in enumerate(fragments) for _ in piece]
    return "".join(fragments), [*columns, len(text)]


def _ordered_glyphs(glyphs):
    return sorted(glyphs.items(), key=lambda item: -len(item[1]))


def greedy_pack(source, score, glyphs=GLYPHS):
    return _greedy_pack_ordered(source, score, _ordered_glyphs(glyphs))


def _greedy_pack_ordered(source, score, ordered):
    best = score(source)
    parts = None
    quoted = any(opener in source for opener in (WORD_OPENER, BYTES_OPENER, CHAR_OPENER, STR_OPENER))
    for glyph, fragment in ordered:
        if fragment not in source:
            continue
        if not quoted:
            candidate = source.replace(fragment, glyph)
        else:
            if parts is None:
                regions = list(word_parts(source))
                parts = [part for _, part in regions]
                editable = [index for index, (literal, _) in enumerate(regions) if not literal]
            proposed = parts.copy()
            for index in editable:
                proposed[index] = parts[index].replace(fragment, glyph)
            candidate = "".join(proposed)
        candidate_score = score(candidate)
        if candidate_score < best:
            source, best = candidate, candidate_score
            if parts is not None:
                parts = proposed
    return source


GLYPH_SEARCH_LIMIT = 4096


def search_fragments(text, score, glyphs):
    """Keep a small beam of encodings at each reachable replacement offset."""
    if len(text) > GLYPH_SEARCH_LIMIT:
        return text
    matches = {}
    offset = 0
    for literal, part in word_parts(text):
        if not literal:
            for glyph, expansion in glyphs.items():
                at = part.find(expansion)
                while at >= 0:
                    matches.setdefault(offset + at, []).append((offset + at + len(expansion), glyph))
                    at = part.find(expansion, at + 1)
        offset += len(part)
    if not matches or len(matches) > 256:
        return text

    sites = sorted(matches)
    end = len(text)
    sites.append(end)
    pending = {sites[0]: [text[:sites[0]]]}
    for at, next_site in zip(sites, sites[1:]):
        # Include the unchanged suffix so ASCII/Hangul boundaries affect the score.
        suffix = text[at:]
        prefixes = sorted(dict.fromkeys(pending.pop(at)), key=lambda prefix: score(prefix + suffix))[:6]
        pending.setdefault(next_site, []).extend(prefix + text[at:next_site] for prefix in prefixes)
        for after, glyph in matches[at]:
            target = sites[bisect_left(sites, after)]
            pending.setdefault(target, []).extend(prefix + glyph + text[after:target] for prefix in prefixes)
    return min(pending[end], key=score)


def refine_glyphs(source, score, render_section=None):
    """Reconsider glyph boundaries in the final Tape layout."""
    glyphs = ({glyph: render_section(fragment) for glyph, fragment in GLYPHS.items()}
              if render_section else GLYPHS)
    separator = "\n" if render_section else "\n\n"

    def refine(section):
        if section.startswith(">") or len(section) > GLYPH_SEARCH_LIMIT:
            return section
        candidate = search_fragments(section, score, glyphs)
        expanded = "".join(part if literal else "".join(glyphs.get(char, char) for char in part)
                           for literal, part in word_parts(section))
        if expanded != section:
            return min(candidate, search_fragments(expanded, score, glyphs), key=score)
        return candidate

    refined = separator.join(map(refine, source.split(separator)))
    return min(source, refined, key=score)


def compact_byte_fragments(source, score):
    if BYTES_OPENER not in source:
        return source
    best = score(source)
    for glyph, spelling, pattern in BYTE_FRAGMENT_PATTERNS:
        if spelling not in source:
            continue
        parts = []
        for literal, part in word_parts(source):
            if literal and part.startswith(BYTES_OPENER) and part.endswith('"'):
                body = part[len(BYTES_OPENER):-1]
                body = pattern.sub(lambda match: "\\" + glyph if match.lastgroup else match[0], body)
                part = BYTES_OPENER + body + '"'
            parts.append(part)
        candidate = "".join(parts)
        if candidate != source and (cost := score(candidate)) < best:
            source, best = candidate, cost
    return source


DENSE_BYTE_RUNS = re.compile(r"(?P<run>(?:\\x[0-9a-fA-F]{2}){4,})|\\(?:x[0-9a-fA-F]{2}|.)")
REPEAT_BYTE_SPANS = re.compile(rb"(.)\1{3,}", re.DOTALL)


def compact_dense_bytes(source, score):
    """Compare escapes, repeated bytes and base64 by measured token count."""
    if BYTES_OPENER not in source or r"\x" not in source:
        return source

    def dense(data):
        return r"\z" + b64encode(data).decode("ascii").rstrip("=") + ";"

    def literal(body):
        return BYTES_OPENER + body + '"'

    def partition(data):
        # Repeated bytes can make either a short repeat or a very cheap base64
        # token sequence. Compare both around each run and include adjacent bytes.
        if len(data) > 256:
            return None
        runs = {(match.start(), match.end()): match[1].hex() for match in REPEAT_BYTE_SPANS.finditer(data)}
        if not runs or len(runs) > 8:
            return None
        edges = sorted({0, len(data), *(index for span in runs for index in span)})
        prefixes = [""] + [None] * (len(edges) - 1)
        for start_index, start in enumerate(edges[:-1]):
            prefix = prefixes[start_index]
            for end_index in range(start_index + 1, len(edges)):
                end = edges[end_index]
                chunk = data[start:end]
                forms = [dense(chunk), quote_bytes(chunk, ascii_only=True)[1:-1]]
                if byte := runs.get((start, end)):
                    forms.append(f"\\*{end - start}:{byte}")
                candidates = [prefix + form for form in forms]
                if prefixes[end_index] is not None:
                    candidates.append(prefixes[end_index])
                prefixes[end_index] = min(candidates, key=lambda body: score(literal(body)))
        return literal(prefixes[-1])

    def compact_literal(part):
        body = part[len(BYTES_OPENER):-1]
        if r"\x" not in body:
            return part, part
        data = decode_bytes(body, repeat=True, fragments=BYTE_FRAGMENTS, dense=True)
        if len(data) > MAX_REPEAT_LITERAL:
            return part, part
        mixed = DENSE_BYTE_RUNS.sub(lambda match: dense(decode_bytes(match[0])) if match["run"] else match[0], body)
        baseline = min(part, literal(mixed), literal(dense(data)), key=score)
        split = partition(data)
        return baseline, min(baseline, split, key=score) if split is not None else baseline

    packed, partitioned = [], []
    for quoted, part in word_parts(source):
        base, split = (part, part)
        if quoted and part.startswith(BYTES_OPENER) and part.endswith('"'):
            base, split = compact_literal(part)
        packed.append(base)
        partitioned.append(split)
    return min(source, "".join(packed), "".join(partitioned), key=score)


def glyph_packer(encoder, *, line_breaks=True, render=None, measure=None):
    if measure is None:
        def measure(text):
            return len(encoder.encode_ordinary(text)), len(text.encode("utf-8"))

    @lru_cache(maxsize=2048)
    def score(text):
        return measure(render(text) if render else text)

    @lru_cache(maxsize=512)
    def search(line):
        return search_fragments(line, score, INLINE_GLYPHS)

    baseline_order = _ordered_glyphs(BASE_GLYPHS)
    inline_order = _ordered_glyphs(INLINE_GLYPHS)
    line_order = _ordered_glyphs(LINE_GLYPHS) if line_breaks else ()

    def pack(source):
        # Keep the original dictionary's result as a whole-program baseline.
        baseline = _greedy_pack_ordered(source, score, baseline_order)
        greedy = _greedy_pack_ordered(source, score, inline_order)
        searched = "".join(map(search, source.splitlines(keepends=True)))
        candidates = [baseline, greedy, searched]
        if line_breaks:
            fused = _greedy_pack_ordered(source, score, line_order)
            if fused != source:
                candidates += [fused, _greedy_pack_ordered(fused, score, inline_order)]
            candidates.extend(_greedy_pack_ordered(text, score, line_order)
                              for text in dict.fromkeys((greedy, searched)) if text != source)
        return compact_byte_fragments(min(candidates, key=score), score)

    return pack


def pack_glyphs(source, encoder, *, line_breaks=True, render=None):
    return glyph_packer(encoder, line_breaks=line_breaks, render=render)(source)
