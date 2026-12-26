"""Transcript cleanup via a local Ollama LLM. Model name comes ONLY from config."""
import difflib
import re
import threading
import time

import requests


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
                                  json={"model": self.model, "prompt": "", "keep_alive": self.keep_alive},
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
        system = self.cfg.get("system_prompt", "")
        if self.vocabulary:
            system += ("\nThese names and terms are already spelled correctly. Never change, "
                       "split or respell them: " + ", ".join(self.vocabulary) + ".")
        messages = [{"role": "system", "content": system}]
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
                "options": {"temperature": temperature},
            },
            timeout=30,
        )
        return r.json().get("message", {}).get("content", "")

    def clean(self, text, category="default"):
        # LATENCY RULE: short utterances skip the LLM entirely.
        if not self.enabled or not text or len(text.split()) < self.min_words:
            return text
        if not self._ready():
            return text
        try:
            for temperature in (float(self.cfg.get("temperature", 0.1)), 0.0):
                cleaned = normalize(self._chat(text, temperature, category), text)
                cleaned = restore_vocabulary(text, cleaned, self.vocabulary)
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
    """Put back vocabulary words the LLM respelled (e.g. "Ollama missing" -> "Olling missing")."""
    vocab = {w.lower() for term in vocabulary for w in _words(term)}
    if not vocab:
        return out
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
        elif i2 - i1 == 1 and raw_tokens[i1].lower() in vocab:  # one word split up ("Oll-ama")
            fixes.append((out_matches[j1].start(), out_matches[j2 - 1].end(), raw_tokens[i1]))
    for start, end, word in reversed(fixes):
        out = out[:start] + word + out[end:]
    return out


def _unlist_pairs(out):
    """A 2-item bullet list reads as forced: put the two items back into the paragraph above."""
    merged = []
    for block in out.split("\n\n"):
        lines = block.split("\n")
        if len(lines) == 2 and all(line.startswith("- ") for line in lines):
            items = " ".join(line[2:].strip() for line in lines)
            if merged and not merged[-1].lstrip().startswith(("- ", "1.")):
                merged[-1] = merged[-1].rstrip() + " " + items
                continue
            block = items
        merged.append(block)
    return "\n\n".join(merged)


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
    out = _unlist_pairs(out)
    out = "\n".join(line.rstrip() for line in out.splitlines())
    return re.sub(r"\n{3,}", "\n\n", out).strip()
