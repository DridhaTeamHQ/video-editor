"""Phase 2: WhisperX word-level alignment.

Transcribes each A-roll clip locally and force-aligns to get ±50ms word
timestamps. Models are loaded lazily and cached; everything runs on CPU.
If WhisperX is unavailable the caller falls back to even word distribution.
"""
from __future__ import annotations

import os
from pathlib import Path

from .models import WordTiming
from .renderer import FFMPEG

# whisperx shells out to a bare `ffmpeg`; make sure ours is findable
_ffdir = str(Path(FFMPEG).parent)
if _ffdir not in os.environ.get("PATH", ""):
    os.environ["PATH"] = _ffdir + os.pathsep + os.environ.get("PATH", "")

_asr = None
_align_cache: dict[str, tuple] = {}
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "small")


def available() -> bool:
    try:
        import whisperx  # noqa: F401
        return True
    except ImportError:
        return False


def _load_asr():
    global _asr
    if _asr is None:
        import whisperx
        _asr = whisperx.load_model(WHISPER_MODEL, "cpu", compute_type="int8")
    return _asr


def snap_to_script(words: list[WordTiming], script: str) -> list[WordTiming]:
    """The script is ground truth for SPELLING — Whisper mishears names and
    numbers in AI voices. Anchor the clip's transcript inside the script,
    then replace each heard word with the script word it clearly matches."""
    import difflib
    import re

    sw = re.findall(r"\S+", script)
    if not sw or not words:
        return words
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())

    # anchor: find where this clip's opening words sit inside the script
    head = " ".join(norm(w.word) for w in words[:6])
    best_i, best_r = 0, 0.0
    for i in range(max(1, len(sw) - 3)):
        cand = " ".join(norm(x) for x in sw[i:i + 6])
        r = difflib.SequenceMatcher(None, head, cand).ratio()
        if r > best_r:
            best_r, best_i = r, i
    if best_r < 0.45:
        return words  # this clip doesn't read from the script — leave it

    def window_match(target: str, si: int) -> tuple[float, int | None]:
        best_j, best = None, 0.0
        for j in range(si, min(si + 8, len(sw))):
            r = difflib.SequenceMatcher(None, target, norm(sw[j])).ratio()
            if r > best:
                best, best_j = r, j
        return best, best_j

    clean = lambda s: s.strip(",.;:!?—–\"'()[]")
    si, i = best_i, 0
    out: list[WordTiming] = []
    while i < len(words):
        w = words[i]
        t1 = norm(w.word)
        r1, j1 = window_match(t1, si) if t1 else (0.0, None)
        r2, j2 = (0.0, None)
        if i + 1 < len(words):
            # Whisper often splits one word in two ("hider bad" = "Hyderabad")
            t2 = t1 + norm(words[i + 1].word)
            r2, j2 = window_match(t2, si)
        if j2 is not None and r2 >= 0.78 and r2 > r1:
            out.append(WordTiming(word=clean(sw[j2]) or w.word,
                                  start=w.start, end=words[i + 1].end))
            si, i = j2 + 1, i + 2
            continue
        if j1 is not None and r1 >= 0.66:
            w.word = clean(sw[j1]) or w.word
            si = j1 + 1
        out.append(w)
        i += 1
    return out


def align_clip(path: Path) -> list[WordTiming]:
    """Transcribe + force-align one clip. Returns word timings in
    source-clip seconds."""
    import whisperx

    audio = whisperx.load_audio(str(path))
    result = _load_asr().transcribe(audio, batch_size=8)
    lang = result.get("language", "en")
    if lang not in _align_cache:
        model, meta = whisperx.load_align_model(language_code=lang, device="cpu")
        _align_cache[lang] = (model, meta)
    model, meta = _align_cache[lang]
    aligned = whisperx.align(result["segments"], model, meta, audio, "cpu",
                             return_char_alignments=False)
    words: list[WordTiming] = []
    last_end = 0.0
    for w in aligned.get("word_segments", []):
        text = (w.get("word") or "").strip()
        if not text:
            continue
        # words without timestamps (digits etc.) inherit a small slot
        start = float(w.get("start", last_end))
        end = float(w.get("end", start + 0.25))
        words.append(WordTiming(word=text, start=round(start, 3),
                                end=round(end, 3)))
        last_end = end
    return words
