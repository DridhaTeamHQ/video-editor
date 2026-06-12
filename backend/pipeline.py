"""Pipeline orchestrator: INGEST -> PERCEIVE -> PLAN -> RENDER.

Each stage updates the project's stage list on disk so the frontend can poll.
Without a Gemini key, PERCEIVE is skipped and PLAN falls back to a
deterministic edit (sequential A-roll, evenly spaced b-roll, evenly
distributed caption words) — so the whole machine runs end-to-end today.
"""
from __future__ import annotations

import json
import re
import traceback
from pathlib import Path

from . import align, gemini, renderer
from .models import (EDL, BrollInsert, ClipMeta, Project, Segment, WordTiming)

ROOT = Path(__file__).resolve().parent.parent
PROJECTS = ROOT / "projects"
SFX_DIR = ROOT / "assets" / "sfx"
MUSIC_DIR = ROOT / "assets" / "music"


def sfx_names() -> list[str]:
    if not SFX_DIR.exists():
        return []
    return sorted({f.stem for f in SFX_DIR.iterdir()
                   if f.suffix in (".wav", ".mp3")})


def music_moods() -> list[str]:
    if not MUSIC_DIR.exists():
        return []
    return sorted({f.stem for f in MUSIC_DIR.iterdir() if f.suffix == ".mp3"})

DIMENSIONS = {"16:9": (1920, 1080), "9:16": (1080, 1920), "1:1": (1080, 1080)}


def resolve_dimensions(p: Project) -> tuple[int, int]:
    if p.aspect in DIMENSIONS:
        return DIMENSIONS[p.aspect]
    # auto: follow the first A-roll clip's orientation
    for c in p.clips:
        if c.role == "aroll" and c.width and c.height:
            if c.height > c.width:
                return DIMENSIONS["9:16"]
            if c.height == c.width:
                return DIMENSIONS["1:1"]
            return DIMENSIONS["16:9"]
    return DIMENSIONS["16:9"]


def project_dir(pid: str) -> Path:
    return PROJECTS / pid


def load_project(pid: str) -> Project:
    return Project.model_validate_json(
        (project_dir(pid) / "project.json").read_text(encoding="utf-8"))


def save_project(p: Project) -> None:
    """Atomic write — a process killed mid-save must never corrupt a project."""
    import os
    d = project_dir(p.id)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "project.json.tmp"
    tmp.write_text(p.model_dump_json(indent=2), encoding="utf-8")
    os.replace(tmp, d / "project.json")


def _set_stage(p: Project, name: str, status: str, detail: str = "") -> None:
    for s in p.stages:
        if s.name == name:
            s.status, s.detail = status, detail
    save_project(p)


# ------------------------------------------------------------------ stages --

def stage_ingest(p: Project) -> None:
    media = project_dir(p.id) / "media"
    for clip in p.clips:
        meta = renderer.probe(media / clip.filename)
        clip.duration = meta["duration"]
        clip.width, clip.height = meta["width"], meta["height"]
        clip.fps, clip.has_audio = meta["fps"], meta["has_audio"]
    save_project(p)
    # Phase 2: word-level alignment of every A-roll clip (local, free)
    if align.available():
        for clip in p.clips:
            if clip.role != "aroll" or not clip.has_audio:
                continue
            _set_stage(p, "ingest", "running",
                       f"aligning words in {clip.filename}")
            try:
                clip.words = align.snap_to_script(
                    align.align_clip(media / clip.filename), p.script)
            except Exception as e:
                clip.words = []
                print(f"alignment failed for {clip.filename}: {e}")
            save_project(p)


def stage_perceive(p: Project) -> tuple[int, int]:
    """Watch each clip with Gemini Flash. A failed clip never sinks the run —
    it just gets empty perception. Returns (succeeded, attempted)."""
    if not gemini.has_key():
        return (0, 0)
    key = gemini.get_key()
    media = project_dir(p.id) / "media"
    ok = attempted = 0
    for clip in p.clips:
        if clip.role == "music":
            continue
        if clip.role == "styleref":
            # extract the editing style once per reference file
            if p.style.get("_source") == clip.filename:
                continue
            _set_stage(p, "perceive", "running",
                       f"studying editing style of {clip.filename}")
            try:
                p.style = gemini.analyze_style(media / clip.filename, key)
                p.style["_source"] = clip.filename
            except Exception as e:
                p.style = {"error": str(e)[:200]}
            save_project(p)
            continue
        attempted += 1
        _set_stage(p, "perceive", "running", f"watching {clip.filename}")
        try:
            clip.perception = gemini.perceive_clip(media / clip.filename,
                                                   clip.prompt, key)
            ok += 1
        except Exception as e:
            clip.perception = {"error": str(e)[:200]}
        save_project(p)
    return (ok, attempted)


def stage_plan(p: Project, ai: bool) -> EDL:
    aroll = [c for c in p.clips if c.role == "aroll"]
    broll = [c for c in p.clips if c.role == "broll"]
    music = next((c for c in p.clips if c.role == "music"), None)

    def clip_payload(c: ClipMeta) -> dict:
        d = c.model_dump(exclude={"words"})
        # keep the planner prompt lean: long perception strings add latency
        perc = d.get("perception") or {}
        d["perception"] = {k: (v[:280] if isinstance(v, str) else v)
                           for k, v in perc.items()}
        if c.words:
            d["transcript"] = " ".join(
                f"{w.word}@{w.start:.2f}" for w in c.words)
        return d

    edl = None
    if ai and gemini.has_key():
        style = {k: v for k, v in (p.style or {}).items()
                 if not k.startswith("_") and k != "error"}
        directives = _style_directives(style)
        user_music = next((c.filename for c in p.clips if c.role == "music"), None)
        music_options = (f'"user" (their uploaded bed: {user_music}) or '
                         if user_music else "") + " | ".join(
            f'"library:{m}"' for m in music_moods()) or '"library:upbeat"'

        def _build(raw: dict) -> EDL:
            _scrub_raw_edl(raw, p)
            e = _sanitize_edl(EDL.model_validate({**raw, "words": []}), p)
            if raw.get("caption_mode") in ("pop", "impact", "karaoke"):
                e.caption_style.mode = raw["caption_mode"]
            from .renderer import CAPTION_FONTS
            if raw.get("caption_font") in CAPTION_FONTS:
                e.caption_style.font = raw["caption_font"]
            return e

        # Pro is the editor-in-chief; Flash is the backup editor when
        # Google's Pro capacity is overloaded. Both beat the dumb fallback.
        for model in (gemini.PRO_MODEL, gemini.FLASH_MODEL):
            try:
                raw = gemini.plan_edit(
                    p.script,
                    [clip_payload(c) for c in aroll],
                    [clip_payload(c) for c in broll],
                    gemini.get_key(),
                    style=style or None, model=model,
                    sfx_list=sfx_names(), directives=directives,
                    music_options=music_options)
                edl = _build(raw)
                break
            except Exception as e:
                _set_stage(p, "plan", "running",
                           f"{model} failed ({str(e)[:60]}) — trying next")

        # self-correction: measure the plan against the style targets and
        # make the model fix its own violations (one round)
        if edl is not None and style:
            issues = _compliance_issues(edl, style)
            if issues:
                _set_stage(p, "plan", "running",
                           f"self-correcting {len(issues)} style violation(s)")
                try:
                    raw2 = gemini.repair_plan(
                        edl.model_dump_json(exclude={"words"}),
                        issues, gemini.get_key())
                    edl = _build(raw2)
                except Exception:
                    pass  # keep the first plan — better than nothing
    if edl is None:
        # deterministic fallback: every A-roll clip in upload order, full length
        segments, t = [], 0.0
        for i, c in enumerate(aroll):
            segments.append(Segment(id=f"s{i}", clip=c.filename,
                                    in_s=0.0, out_s=c.duration))
            t += c.duration
        inserts = []
        if broll and t > 8:
            # spread b-roll across the middle of the timeline
            slot = t / (len(broll) + 1)
            for i, c in enumerate(broll):
                dur = min(3.0, c.duration)
                inserts.append(BrollInsert(clip=c.filename,
                                           at=round(slot * (i + 1), 2),
                                           duration=dur, mode="fullscreen"))
        reason = "AI plan unavailable" if gemini.has_key() else "no Gemini key"
        edl = EDL(segments=segments, broll=inserts,
                  notes=f"deterministic fallback plan ({reason})")

    edl.width, edl.height = resolve_dimensions(p)
    edl.words = _timeline_words(p, edl) or _distribute_words(p.script, edl)
    _apply_style_captions(p, edl)
    from .models import Music
    if edl.music is None:
        # the planner didn't decide — fall back: user's bed, else library
        if music:
            edl.music = Music(file=music.filename)
        elif music_moods():
            mood_map = {"cinematic": "cinematic", "moody": "chill",
                        "vibrant": "upbeat", "clean": "drive"}
            mood = mood_map.get(edl.grade, "upbeat")
            if mood in music_moods():
                edl.music = Music(file=f"library:{mood}.mp3", gain_db=-10.0)
    return edl


def _style_directives(style: dict) -> list[str]:
    """Convert the fuzzy style profile into hard numeric compliance targets —
    the planner follows numbers far better than prose."""
    if not style:
        return []
    out = []
    pacing = style.get("pacing") or {}
    avg = pacing.get("avg_shot_seconds")
    if isinstance(avg, (int, float)) and 0.5 < avg < 30:
        out.append(f"Average segment length MUST be {avg:.1f}s (±25%). "
                   f"SPLIT long takes (same clip, contiguous in_s/out_s, "
                   f"alternating zoom) until you hit it.")
    broll = style.get("broll") or {}
    ipm = broll.get("inserts_per_minute")
    if isinstance(ipm, (int, float)) and ipm > 0:
        out.append(f"Use ~{max(1, round(ipm)):d} b-roll inserts per minute "
                   f"of timeline (as many as the footage allows).")
    cap = style.get("captions") or {}
    if cap.get("style") == "word-pop":
        out.append('caption_mode MUST be "pop".')
    n = cap.get("max_words_visible")
    if isinstance(n, int) and 1 <= n <= 6:
        out.append(f"Captions show at most {n} words at once.")
    sfx = style.get("sfx") or {}
    dens = sfx.get("density")
    if dens in ("moderate", "heavy"):
        out.append("SFX every 8-12 seconds (vary the names)."
                   if dens == "moderate" else
                   "SFX every 4-8 seconds (vary the names).")
    trans = (style.get("transitions") or {}).get("dominant")
    if trans == "cut":
        out.append("Transitions: hard cuts only (no fades/slides).")
    elif trans in ("fade", "mixed"):
        out.append("Mix in crossfade/slide transitions at topic changes.")
    grade = (style.get("grade") or {}).get("closest_preset")
    if grade in ("vibrant", "cinematic", "moody", "clean"):
        out.append(f'grade MUST be "{grade}".')
    return out


def _compliance_issues(edl: EDL, style: dict) -> list[str]:
    """Measure the plan against the style profile's numeric targets."""
    issues: list[str] = []
    durs = [s.out_s - s.in_s for s in edl.segments]
    if not durs:
        return issues
    total = sum(durs)
    tgt = (style.get("pacing") or {}).get("avg_shot_seconds")
    if isinstance(tgt, (int, float)) and 0.5 < tgt < 30:
        avg = total / len(durs)
        if avg > tgt * 1.45:
            issues.append(
                f"average shot is {avg:.1f}s but the style demands "
                f"{tgt:.1f}s — split long takes into more segments "
                f"(same clip, contiguous in_s/out_s, alternate zoom)")
    ipm = (style.get("broll") or {}).get("inserts_per_minute")
    if isinstance(ipm, (int, float)) and ipm > 0 and total > 20:
        have = len(edl.broll) / (total / 60)
        if have < ipm * 0.5:
            issues.append(f"only {have:.1f} b-roll inserts/min vs the "
                          f"style's ~{ipm:.0f} — add more, spread out")
    want = {"word-pop": "pop", "phrase": "karaoke"}.get(
        (style.get("captions") or {}).get("style"))
    if want and edl.caption_style.mode != want:
        issues.append(f'caption_mode must be "{want}"')
    g = (style.get("grade") or {}).get("closest_preset")
    if g in ("vibrant", "cinematic", "moody", "clean") and edl.grade != g:
        issues.append(f'grade must be "{g}"')
    return issues


def _apply_style_captions(p: Project, edl: EDL) -> None:
    """Carry caption traits from the style profile into the render."""
    cap = (p.style or {}).get("captions") or {}
    if not isinstance(cap, dict):
        return
    ref_mode = {"word-pop": "pop", "phrase": "karaoke"}.get(cap.get("style"))
    if ref_mode:
        edl.caption_style.mode = ref_mode
    if cap.get("uppercase") is False:
        edl.caption_style.uppercase = False
    n = cap.get("max_words_visible")
    if isinstance(n, int) and 1 <= n <= 6:
        edl.caption_style.max_words_per_line = n
    if cap.get("position") == "center":
        edl.caption_style.margin_v = 440
    if cap.get("style") == "none":
        edl.words = []


def _timeline_words(p: Project, edl: EDL) -> list[WordTiming]:
    """Map each chosen segment's aligned words from source-clip time onto the
    final timeline. This is what makes captions land on the spoken word."""
    by_clip = {c.filename: c.words for c in p.clips}
    out: list[WordTiming] = []
    offset = 0.0
    for seg in edl.segments:
        for w in by_clip.get(seg.clip) or []:
            if seg.in_s <= w.start < seg.out_s:
                start = offset + (w.start - seg.in_s)
                end = min(offset + (seg.out_s - seg.in_s),
                          offset + (w.end - seg.in_s))
                out.append(WordTiming(word=w.word, start=round(start, 3),
                                      end=round(max(end, start + 0.05), 3)))
        offset += seg.out_s - seg.in_s
    return out


_TRANSITIONS = ("cut", "fade", "crossfade", "slideleft", "slideright",
                "wipeleft", "circleopen")


def _resolve_music(raw: dict, p: Project) -> None:
    m = raw.get("music")
    if not isinstance(m, dict) or not m.get("file"):
        raw["music"] = None
        return
    user = next((c.filename for c in p.clips if c.role == "music"), None)
    f = str(m["file"])
    if f in ("user", "uploaded") or (user and f == user):
        if not user:
            raw["music"] = None
            return
        m["file"] = user
    else:
        name = (f[8:] if f.startswith("library:") else f).replace(".mp3", "")
        if name in music_moods():
            m["file"] = f"library:{name}.mp3"
        else:
            raw["music"] = None
            return
    for k, default, lo, hi in (("gain_db", -10, -40, 6), ("at", 0, 0, 600),
                               ("in_s", 0, 0, 600), ("fade_in", 0.8, 0, 5),
                               ("fade_out", 1.5, 0.2, 6), ("duck_db", -12, -30, 0)):
        try:
            m[k] = min(hi, max(lo, float(m.get(k, default))))
        except (TypeError, ValueError):
            m[k] = default


def _scrub_raw_edl(raw: dict, p: Project | None = None) -> None:
    """Coerce creative-but-invalid planner output to legal enum values
    BEFORE pydantic validation, so one bad field never sinks the plan."""
    valid_sfx = set(sfx_names())
    raw["sfx"] = [s for s in raw.get("sfx") or []
                  if isinstance(s, dict) and s.get("name") in valid_sfx]
    for s in raw.get("segments") or []:
        if isinstance(s, dict):
            if s.get("transition") not in _TRANSITIONS:
                s["transition"] = "cut"
            if s.get("zoom") not in ("none", "punch", "slow"):
                s["zoom"] = "none"
    for b in raw.get("broll") or []:
        if isinstance(b, dict) and b.get("mode") not in ("fullscreen", "pip"):
            b["mode"] = "fullscreen"
    def _drawable(s: str) -> str:
        # the caption font has no emoji/symbol glyphs — they render as boxes
        return "".join(ch for ch in s if ord(ch) < 0x2000).strip()

    if not isinstance(raw.get("title"), str):
        raw["title"] = ""
    raw["title"] = _drawable(raw["title"])[:60]
    raw["texts"] = [t for t in raw.get("texts") or []
                    if isinstance(t, dict)
                    and isinstance(t.get("text"), str) and t["text"].strip()
                    and isinstance(t.get("at"), (int, float))][:6]
    for t in raw["texts"]:
        t["text"] = _drawable(t["text"])[:40]
        t["duration"] = min(3.0, max(0.6, float(t.get("duration") or 1.6)))
    raw["texts"] = [t for t in raw["texts"] if t["text"]]
    raw["emphasis_words"] = [w for w in raw.get("emphasis_words") or []
                             if isinstance(w, str)][:12]
    raw["caption_mute"] = [
        {"start": float(r["start"]), "end": float(r["end"])}
        for r in raw.get("caption_mute") or []
        if isinstance(r, dict)
        and isinstance(r.get("start"), (int, float))
        and isinstance(r.get("end"), (int, float))
        and r["end"] > r["start"]][:10]
    if p is not None:
        _resolve_music(raw, p)
    else:
        raw.pop("music", None)


def _sanitize_edl(edl: EDL, p: Project, auto_sfx: bool = True) -> EDL:
    """Clamp the AI's plan to physical reality: real filenames, real durations."""
    durations = {c.filename: c.duration for c in p.clips}
    edl.segments = [s for s in edl.segments if s.clip in durations]
    for s in edl.segments:
        s.in_s = max(0.0, min(s.in_s, durations[s.clip] - 0.2))
        s.out_s = max(s.in_s + 0.2, min(s.out_s, durations[s.clip]))
    if not edl.segments:
        raise ValueError("plan referenced no valid A-roll clips")
    timeline = sum(s.out_s - s.in_s for s in edl.segments)
    broll = []
    for b in edl.broll:
        if b.clip not in durations:
            continue
        b.in_s = max(0.0, min(b.in_s, max(0.0, durations[b.clip] - 0.5)))
        b.duration = max(0.5, min(b.duration, durations[b.clip] - b.in_s))
        b.at = max(0.0, min(b.at, max(0.0, timeline - b.duration)))
        broll.append(b)
    edl.broll = broll
    for s in edl.sfx:
        s.at = max(0.0, min(s.at, timeline - 0.5))
    for t in edl.texts:
        t.at = max(0.0, min(t.at, max(0.0, timeline - t.duration)))
    if edl.grade not in ("none", "clean", "vibrant", "cinematic", "moody"):
        edl.grade = "clean"
    if auto_sfx and not edl.sfx and edl.broll:
        # planner skipped sfx — give every b-roll entrance a whoosh anyway
        from .models import SfxInsert
        edl.sfx = [SfxInsert(name="whoosh", at=b.at, gain_db=-12.0)
                   for b in edl.broll[:4]]
    return edl


def _distribute_words(script: str, edl: EDL) -> list[WordTiming]:
    """Placeholder timing until WhisperX (Phase 2): spread script words
    evenly across the timeline."""
    words = re.findall(r"\S+", script)
    if not words:
        return []
    total = sum(s.out_s - s.in_s for s in edl.segments)
    per = total / len(words)
    return [WordTiming(word=w, start=round(i * per, 3),
                       end=round((i + 1) * per - 0.02, 3))
            for i, w in enumerate(words)]


def stage_render(p: Project, edl: EDL, stage_name: str = "render",
                 out_name: str = "final.mp4") -> Path:
    d = project_dir(p.id)
    return renderer.render(
        edl, d / "media", d / "work", d / "out", sfx_dir=SFX_DIR,
        out_name=out_name,
        progress=lambda msg: _set_stage(p, stage_name, "running", msg))


def stage_review(p: Project, edl: EDL) -> tuple[EDL | None, str]:
    """Phase 4: Gemini watches its own render. Returns (revised_edl, summary)."""
    if not gemini.has_key():
        return None, "awaiting Gemini key"
    import json as _json
    out = project_dir(p.id) / "out" / p.output
    compact = edl.model_dump_json(exclude={"words"})
    res = gemini.review_render(out, p.script, compact, gemini.get_key())
    issues = res.get("issues") or []
    summary = ("approved" if res.get("approve")
               else f"{len(issues)} issue(s): " + "; ".join(issues)[:160])
    revised_raw = res.get("revised_edl")
    if res.get("approve") or not isinstance(revised_raw, dict):
        return None, summary
    _scrub_raw_edl(revised_raw, p)
    try:
        revised = _sanitize_edl(EDL.model_validate(
            {**revised_raw, "words": []}), p)
    except Exception as e:
        return None, f"revision invalid ({str(e)[:80]}) — keeping first cut"
    revised.width, revised.height = resolve_dimensions(p)
    revised.words = _timeline_words(p, revised) or _distribute_words(p.script, revised)
    revised.music = edl.music
    return revised, summary


def run_render(pid: str) -> None:
    """Render-only job: compile the project's CURRENT edl (e.g. after manual
    edits in the editor) without re-running any AI stages."""
    p = load_project(pid)
    if not p.edl:
        p.error = "no edit plan to render"
        save_project(p)
        return
    p.error = ""
    try:
        _set_stage(p, "render", "running", "rendering your edit")
        out = stage_render(p, p.edl)
        p.output = out.name
        _set_stage(p, "render", "done", "final.mp4 ready")
    except Exception as e:
        p.error = str(e)[:300]
        _set_stage(p, "render", "error", p.error[:140])


# --------------------------------------------------------------------- run --

def run_pipeline(pid: str) -> None:
    from .models import StageState
    p = load_project(pid)
    p.error, p.output = "", ""
    p.stages = [StageState(name=n) for n in
                ("ingest", "perceive", "plan", "render", "review")]
    save_project(p)
    try:
        _set_stage(p, "ingest", "running", "probing clips")
        stage_ingest(p)
        _set_stage(p, "ingest", "done",
                   f"{len(p.clips)} clips probed")

        _set_stage(p, "perceive", "running", "")
        ok, attempted = stage_perceive(p)
        has_key = gemini.has_key()
        if not has_key:
            _set_stage(p, "perceive", "skipped",
                       "awaiting Gemini key — using fallback")
        elif ok == attempted:
            _set_stage(p, "perceive", "done", "Gemini watched every clip")
        else:
            _set_stage(p, "perceive", "done",
                       f"watched {ok}/{attempted} clips (some failed, continuing)")

        _set_stage(p, "plan", "running",
                   "Gemini Pro is planning the edit" if has_key
                   else "building deterministic plan")
        edl = stage_plan(p, ai=has_key)
        p.edl = edl
        save_project(p)
        plan_note = (" — FALLBACK plan (Gemini overloaded, review may rescue)"
                     if "fallback" in edl.notes else "")
        _set_stage(p, "plan", "done",
                   f"{len(edl.segments)} cuts, {len(edl.broll)} "
                   f"b-roll inserts{plan_note}")

        _set_stage(p, "render", "running", "starting FFmpeg")
        out = stage_render(p, edl)
        p.output = out.name
        _set_stage(p, "render", "done", "final.mp4 ready")

        # Phase 4: the editor watches its own work
        if gemini.has_key():
            _set_stage(p, "review", "running",
                       "Gemini is watching its own render")
            try:
                revised, summary = stage_review(p, edl)
                if revised is not None:
                    _set_stage(p, "review", "running",
                               f"revising: {summary[:120]}")
                    out_dir = project_dir(p.id) / "out"
                    (out_dir / "final.mp4").replace(out_dir / "final_v1.mp4")
                    out = stage_render(p, revised, stage_name="review",
                                       out_name="final.mp4")
                    p.edl = revised
                    p.output = out.name
                    _set_stage(p, "review", "done",
                               f"revised & re-rendered — {summary[:100]}")
                else:
                    _set_stage(p, "review", "done", summary[:140])
            except Exception as e:
                _set_stage(p, "review", "skipped",
                           f"review failed ({str(e)[:80]}) — first cut stands")
        else:
            _set_stage(p, "review", "skipped", "awaiting Gemini key")
    except Exception as e:
        p.error = f"{e}"
        traceback.print_exc()
        for s in p.stages:
            if s.status == "running":
                s.status, s.detail = "error", str(e)[:300]
        save_project(p)
