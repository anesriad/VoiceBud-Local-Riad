"""Transcript cleanup via a local Ollama LLM. Model name comes ONLY from config."""
import difflib
import re
import threading
import time

import requests

from corrections import apply_corrections


class Cleaner:
    RECHECK_SECONDS = 30  # how long an Ollama availability check is trusted

    def __init__(self, cfg, vocabulary=None):
        self.cfg = cfg
        self.vocabulary = list(vocabulary or [])
        self.enabled = bool(cfg.get("enabled", True))
        self.model = cfg["model"]
        self.base_url = cfg.get("base_url", "http://localhost:11434").rstrip("/")
        self.min_words = int(cfg.get("min_words_for_cleanup", 10))
        self.max_added = float(cfg.get("max_added", 0.12))
        self.max_removed = float(cfg.get("max_removed", 0.35))
        self.styles = cfg.get("styles") or {}
        self.keep_alive = cfg.get("keep_alive", "30m")
        # Ollama defaults to a 32K-token context, mostly empty KV cache (7.5 GB for the 4B
        # model). Prompt + longest dictation + output fit in 8K: same speed, ~half the memory.
        # Every request must send the same value, or Ollama reloads the model.
        self.options = {"num_ctx": int(cfg.get("context_tokens", 8192))}
        self._available = None
        self._checked_at = 0.0
        if self.enabled:
            # Ollama often starts after VoiceBud at login: never disable for good, just
            # re-check lazily. Warm the model in the background so the first dictation is fast.
            threading.Thread(target=self._warm, daemon=True).start()

    # --- Ollama availability ---
    def _check(self):
        try:
            r = requests.get(f"{self.base_url}/api/tags", timeout=3)
            names = [m["name"] for m in r.json().get("models", [])]
            if any(n == self.model or n.split(":")[0] == self.model for n in names):
                return True
            print(f"Model {self.model} not installed — run: ollama pull {self.model}")
        except requests.RequestException:
            print(f"Ollama not reachable at {self.base_url} — using raw transcripts until it is.")
        return False

    def _ready(self):
        now = time.monotonic()
        if self._available is None or now - self._checked_at > self.RECHECK_SECONDS:
            was = self._available
            self._available = self._check()
            self._checked_at = now
            if self._available and was is False:
                print("Ollama is back — cleanup enabled.")
        return self._available

    def _warm(self):
        for _ in range(20):  # keep trying for ~10 min while Ollama boots
            if self._ready():
                try:
                    requests.post(f"{self.base_url}/api/generate",
                                  json={"model": self.model, "prompt": "", "keep_alive": self.keep_alive,
                                        "options": self.options},
                                  timeout=60)
                except requests.RequestException:
                    pass
                return
            time.sleep(30)

    # --- cleanup ---
    def _destination(self, category):
        style = self.styles.get(category) or self.styles.get("default", "general text.")
        return f"[Destination: {style}]"

    def _chat(self, text, temperature, category):
        # No vocabulary list in the prompt: 50+ jargon terms made the 4B model garble ordinary
        # words ("don't" -> "don-tp"). restore_vocabulary() protects those spellings in code.
        messages = [{"role": "system", "content": self.cfg.get("system_prompt", "")}]
        # Worked examples (small models copy examples better than they follow rules). They and
        # the system prompt are identical on every call, so Ollama reuses their cached prefix
        # and only the final message costs time: the destination goes there, not in the system.
        for ex in self.cfg.get("examples") or []:
            messages += [
                {"role": "user", "content": f"{self._destination(ex['style'])}\n{ex['input'].strip()}"},
                {"role": "assistant", "content": ex["output"].strip()},
            ]
        messages.append({"role": "user", "content": f"{self._destination(category)}\n{text}"})
        r = requests.post(
            f"{self.base_url}/api/chat",
            json={
                "model": self.model,
                "messages": messages,
                "stream": False,
                "think": False,  # disable reasoning mode (qwen3 etc.) — cleanup must be instant
                "keep_alive": self.keep_alive,
                "options": {**self.options, "temperature": temperature},
            },
            timeout=30,
        )
        return r.json().get("message", {}).get("content", "")

    def clean(self, text, category="default"):
        # self-corrections first, in code (the 4B model mostly ignores them); everything below,
        # including the rewording guard and the raw fallback, works on the corrected text
        text = apply_corrections(text)
        # LATENCY RULE: short utterances skip the LLM entirely.
        if not self.enabled or not text or len(text.split()) < self.min_words:
            return text
        if not self._ready():
            return text
        try:
            for temperature in (float(self.cfg.get("temperature", 0.1)), 0.0):
                cleaned = normalize(self._chat(text, temperature, category), text)
                cleaned = restore_vocabulary(text, cleaned, self.vocabulary)
                cleaned = number_if_counted(text, cleaned)
                added, removed = edit_stats(text, cleaned)
                remark = "(" in cleaned and "(" not in text  # the model's own aside
                if cleaned and added <= self.max_added and removed <= self.max_removed and not remark:
                    return cleaned
                print(f"Cleanup changed too many words (added {added:.0%}, removed {removed:.0%}) — retrying.")
            print("Cleanup kept rewording; using raw transcript.")
            return text
        except requests.RequestException as e:
            self._available = None  # force a re-check next time
            print(f"Cleanup failed ({e}); using raw transcript.")
            return text


def _words(s):
    return re.findall(r"[a-z0-9']+", s.lower().replace("’", "'"))


def edit_stats(raw, cleaned):
    """(added, removed) word shares. Added = output words the speaker never said, which is how
    rewording or answering the transcript shows up. Removed = spoken words dropped, which is
    expected for fillers, list markers ("first", "second") and self-corrections."""
    cleaned = re.sub(r"^[ \t]*(\d+\.|-)[ \t]+", "", cleaned, flags=re.M)  # list markers aren't words
    a, b = _words(raw), _words(cleaned)
    added = removed = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op in ("replace", "insert"):
            added += j2 - j1
        if op in ("replace", "delete"):
            removed += i2 - i1
    return added / max(1, len(b)), removed / max(1, len(a))


def restore_vocabulary(raw, out, vocabulary):
    """Put back words the LLM respelled or garbled: vocabulary terms ("Ollama" -> "Olling"),
    and any word it split up ("Oll-ama", "45" -> "4 5", "don't" -> "don-tp")."""
    vocab = {w.lower() for term in vocabulary for w in _words(term)}
    raw_tokens = re.findall(r"[A-Za-z0-9']+", raw.replace("\u2019", "'"))
    out_matches = list(re.finditer(r"[A-Za-z0-9']+", out))
    sm = difflib.SequenceMatcher(None, [t.lower() for t in raw_tokens],
                                 [m.group().lower() for m in out_matches], autojunk=False)
    fixes = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op != "replace":
            continue
        if i2 - i1 == j2 - j1:
            for r, m in zip(raw_tokens[i1:i2], out_matches[j1:j2]):
                if r.lower() in vocab:
                    fixes.append((m.start(), m.end(), r))
        elif i2 - i1 == 1:  # one spoken word came out as several pieces
            r, pieces = raw_tokens[i1], out_matches[j1:j2]
            start, end = pieces[0].start(), pieces[-1].end()
            joined = "".join(m.group() for m in pieces).lower()
            garbled_contraction = "'" in r and "-" in out[start:end] and joined.startswith(r.lower().split("'")[0])
            if r.lower() in vocab or joined == r.lower() or garbled_contraction:
                fixes.append((start, end, r))
    for start, end, word in reversed(fixes):
        out = out[:start] + word + out[end:]
    return out


_ITEM = re.compile(r"^(- |\d+\. )")


def _unlist_pairs(out):
    """A 2-item list reads as forced: put the two items back into the paragraph above."""
    merged = []
    for block in out.split("\n\n"):
        lines = block.split("\n")
        if len(lines) == 2 and all(_ITEM.match(line) for line in lines):
            items = " ".join(_ITEM.sub("", line).strip() for line in lines)
            if merged and not merged[-1].lstrip().startswith(("- ", "1.")):
                merged[-1] = merged[-1].rstrip() + " " + items
                continue
            block = items
        merged.append(block)
    return "\n\n".join(merged)


_COUNTING = re.compile(r"\b(first(ly)?\b.*\bsecond(ly)?|step one|number one|one\b.*\btwo\b.*\bthree)\b",
                       re.IGNORECASE | re.DOTALL)


def number_if_counted(raw, out):
    """The speaker counted ("first... second..."), so a bullet list should be numbered."""
    if not _COUNTING.search(raw):
        return out
    blocks = []
    for block in out.split("\n\n"):
        lines = block.split("\n")
        if len(lines) >= 3 and all(line.startswith("- ") for line in lines):
            block = "\n".join(f"{n}. {line[2:]}" for n, line in enumerate(lines, 1))
        blocks.append(block)
    return "\n\n".join(blocks)


def _join_soft_breaks(out):
    """Single line breaks inside prose are noise from the model ("the fifteenth.\nSorry, ...").
    Keep them only around list items and after a line ending in "," (greeting or sign-off,
    as in "Best,\nAnas")."""
    lines = out.split("\n")
    result = [lines[0]] if lines else []
    for line in lines[1:]:
        prev = result[-1]
        keep = (not line.strip() or not prev.strip() or _ITEM.match(line) or _ITEM.match(prev)
                or prev.rstrip().endswith(","))
        if keep:
            result.append(line)
        else:
            result[-1] = prev.rstrip() + " " + line.strip()
    return "\n".join(result)


def _split_long_paragraphs(out, max_words=70, target=45):
    """The 4B model sometimes returns a long dictation as one block. Split any prose paragraph
    over max_words at sentence ends, into chunks of about target words."""
    paras = []
    for para in out.split("\n\n"):
        if len(para.split()) <= max_words or "\n" in para:  # short, a list, or a greeting block
            paras.append(para)
            continue
        sentences = re.split(r"(?<=[.!?])\s+", para)
        chunk, words, total = [], 0, len(para.split())
        for sent in sentences:
            chunk.append(sent)
            words += len(sent.split())
            total -= len(sent.split())
            if words >= target and total >= 20:  # don't leave a tiny last paragraph
                paras.append(" ".join(chunk))
                chunk, words = [], 0
        if chunk:
            paras.append(" ".join(chunk))
    return "\n\n".join(paras)


def normalize(out, raw):
    """Strip LLM typography habits so the text reads like the speaker typed it."""
    out = out.strip()
    if len(out) > 1 and out[0] == out[-1] == '"' and not raw.strip().startswith('"'):
        out = out[1:-1].strip()
    out = out.translate({0x2018: "'", 0x2019: "'", 0x201C: '"', 0x201D: '"'})
    out = re.sub(r"(\d)\s*[–—]\s*(\d)", r"\1-\2", out)  # 30–300 -> 30-300
    out = re.sub(r"\s*[–—]\s*", ", ", out)                 # em/en dash -> comma
    out = re.sub(r",\s*([,.!?;:])", r"\1", out)                      # ", ." -> "."
    out = re.sub(r"^[ \t]*[*\u2022][ \t]+", "- ", out, flags=re.M)    # "* " / "• " -> "- "
    out = out.replace("**", "")                                      # no markdown bold
    # half-applied self-correction: "by Thursday, sorry, by Thursday" -> "by Thursday"
    out = re.sub(r"\b([\w']+(?: [\w']+){0,4}),? (?:sorry|actually|I mean|no),? \1\b", r"\1",
                 out, flags=re.IGNORECASE)
    out = _join_soft_breaks(out)
    out = _unlist_pairs(out)
    out = _split_long_paragraphs(out)
    out = "\n".join(line.rstrip() for line in out.splitlines())
    return re.sub(r"\n{3,}", "\n\n", out).strip()
