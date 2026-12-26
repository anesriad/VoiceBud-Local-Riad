"""Apply spoken self-corrections before the LLM sees the text.

"at seven thirty, sorry, eight"            -> "at eight"
"send it to Tom, no wait, to Sam"          -> "send it to Sam"
"I'll ping Sarah, scratch that, I'll ping Joey" -> "I'll ping Joey"

The 4B cleanup model mostly ignores corrections, so this is done in code. It is deliberately
conservative: a correction is applied only when one of the rules below can tell exactly which
words are being replaced. Anything ambiguous ("sorry for the delay", "I mean it") is left as is.
"""
import re

MARKERS = [("scratch", "that"), ("no", "wait"), ("actually", "no"), ("i", "mean"), ("sorry",)]
NUMBERS = set("""zero one two three four five six seven eight nine ten eleven twelve thirteen
fourteen fifteen sixteen seventeen eighteen nineteen twenty thirty forty fifty sixty seventy
eighty ninety hundred thousand million half quarter""".split())
DATES = set("""monday tuesday wednesday thursday friday saturday sunday today tomorrow tonight
january february march april may june july august september october november december""".split())
# "sorry" is an apology, not a correction, after these words or before these words
SORRY_BEFORE = {"i'm", "im", "am", "so", "very", "really", "be", "feel", "was", "we're", "are", "say"}
SORRY_AFTER = {"for", "about", "that", "but", "if", "i", "i'm", "we", "you", "again"}
APOLOGY_TO = {"hear", "bother", "say", "interrupt", "disturb", "be", "have", "keep", "ask", "see"}
WINDOW = 6  # how far back the corrected words can be


def _core(tok):
    return re.sub(r"[^\w']", "", tok).lower()


def _is_num(tok):
    w = _core(tok)
    return w in NUMBERS or bool(re.fullmatch(r"\d+([:.]\d+)?(am|pm|k|%)?", w))


def _ends_sentence(tok):
    return tok.endswith((".", "?", "!"))


def _find_marker(toks, start):
    for i in range(start, len(toks)):
        for m in MARKERS:
            if tuple(_core(t) for t in toks[i:i + len(m)]) == m:
                return i, len(m)
    return None


def _replaced_start(toks, i, k):
    """Index where the mistaken words start, or None if it can't be told for sure."""
    if i == 0 or i + k >= len(toks):
        return None
    marker, before, after = _core(toks[i]), toks[:i], toks[i + k:]
    nxt = [_core(t) for t in after[:2]]
    if marker == "sorry" and (_core(before[-1]) in SORRY_BEFORE or nxt[0] in SORRY_AFTER
                              or _ends_sentence(before[-1])
                              or (nxt[0] == "to" and len(nxt) > 1 and nxt[1] in APOLOGY_TO)):
        return None
    if marker == "i" and nxt[0] in {"is", "it", "that", "like", "yeah", "you", "honestly"}:
        return None
    lo = max(0, i - WINDOW)
    crosses = marker in {"scratch", "no"}  # "Send it today. Scratch that. Send it tomorrow."
    if not crosses:  # don't reach back past the start of the sentence
        for j in range(i - 1, lo - 1, -1):
            if j < i - 1 and _ends_sentence(toks[j]):
                lo = j + 1
                break
    window = [_core(t) for t in toks[lo:i]]
    # 1. the fix repeats the first word: "to Tom, sorry, to Sam"
    if nxt[0] in window:
        return lo + len(window) - 1 - window[::-1].index(nxt[0])
    # 2. numbers replace the run of numbers just before: "seven thirty, sorry, eight"
    if _is_num(after[0]):
        j = i
        while j > lo and _is_num(toks[j - 1]):
            j -= 1
        if j < i:
            return j
    # 3. a number/date followed by a repeated word: "three clients, sorry, four clients"
    if len(nxt) > 1 and nxt[1] in window[:-1] and (_is_num(after[0]) or nxt[0] in DATES):
        p = lo + len(window) - 1 - window[::-1].index(nxt[1])
        if p > lo and (_is_num(toks[p - 1]) or _core(toks[p - 1]) in DATES):
            return p - 1
    # 4. a day or month replaces a day or month: "on Monday, I mean Tuesday"
    if nxt[0] in DATES and _core(before[-1]) in DATES:
        return i - 1
    return None


def apply_corrections(text):
    toks = text.split()
    i = 0
    while True:
        found = _find_marker(toks, i)
        if not found:
            break
        i, k = found
        start = _replaced_start(toks, i, k)
        if start is None:
            i += k
            continue
        fix = toks[i + k:]
        if fix:
            fix[0] = fix[0].lstrip(",")
            if start == 0 or _ends_sentence(toks[start - 1]):
                fix[0] = fix[0][:1].upper() + fix[0][1:]
        toks = toks[:start] + fix
        i = start
    out = " ".join(toks)
    return re.sub(r"\s+([,.!?])", r"\1", out)
