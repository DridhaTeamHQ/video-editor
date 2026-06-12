"""The Hands: compiles an EDL into FFmpeg commands and renders the final video.

Deterministic by design — the AI decides *what*, this module decides *how*.
Renders normalized segments first, concats them, then does one compose pass
(b-roll overlays + burned ASS karaoke captions + music ducking + loudness).
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

from .models import EDL, CaptionStyle, WordTiming

WINGET_PKG_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
FONTS_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"


def _find_binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    # winget installs may not be on PATH of the current process yet
    if WINGET_PKG_DIR.exists():
        hits = sorted(WINGET_PKG_DIR.glob(f"Gyan.FFmpeg*/**/{name}.exe"))
        if hits:
            return str(hits[0])
    return name  # hope for the best; subprocess will raise a clear error


FFMPEG = _find_binary("ffmpeg")
FFPROBE = _find_binary("ffprobe")


def run(cmd: list[str], cwd: Path | None = None) -> None:
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-2000:]
        raise RuntimeError(f"ffmpeg failed ({proc.returncode}):\n{tail}")


def probe(path: Path) -> dict:
    proc = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path.name}: {proc.stderr[-500:]}")
    data = json.loads(proc.stdout)
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    fps = 0.0
    if v and v.get("avg_frame_rate") and v["avg_frame_rate"] != "0/0":
        num, den = v["avg_frame_rate"].split("/")
        fps = float(num) / float(den) if float(den) else 0.0
    return {
        "duration": float(data["format"].get("duration", 0.0)),
        "width": int(v["width"]) if v else 0,
        "height": int(v["height"]) if v else 0,
        "fps": round(fps, 3),
        "has_audio": a is not None,
    }


# ---------------------------------------------------------------- captions --

def _ass_time(t: float) -> str:
    cs = max(0, int(round(t * 100)))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _hex_to_ass(rgb: str) -> str:
    rgb = rgb.lstrip("#")
    r, g, b = rgb[0:2], rgb[2:4], rgb[4:6]
    return f"&H00{b}{g}{r}".upper()


CAPTION_FONTS = {
    "Anton": "Anton-Regular.ttf",
    "Archivo Black": "ArchivoBlack-Regular.ttf",
    "Bangers": "Bangers-Regular.ttf",
    "Bebas Neue": "BebasNeue-Regular.ttf",
    "Luckiest Guy": "LuckiestGuy-Regular.ttf",
}


def _norm_word(w: str) -> str:
    return "".join(ch for ch in w.lower() if ch.isalnum())


def _visible_words(edl: EDL) -> list[WordTiming]:
    """Glitch-proofing + selective captions: drop words inside mute ranges or
    under an active slam text (double text = noise), then force timings to be
    strictly monotonic so events can never overlap and flicker."""
    def hidden(w: WordTiming) -> bool:
        mid = (w.start + w.end) / 2
        for r in edl.caption_mute:
            if r.start - 0.05 <= mid <= r.end + 0.05:
                return True
        for t in edl.texts:
            if t.enabled and t.at - 0.1 <= mid <= t.at + t.duration + 0.1:
                return True
        return False

    words = sorted((w for w in edl.words if not hidden(w)),
                   key=lambda w: w.start)
    out: list[WordTiming] = []
    prev_end = -1.0
    for w in words:
        start = max(w.start, prev_end + 0.001)
        end = max(w.end, start + 0.05)
        out.append(WordTiming(word=w.word, start=round(start, 3),
                              end=round(end, 3)))
        prev_end = start
    return out


def write_captions_ass(edl: EDL, width: int, height: int,
                       out_path: Path) -> None:
    """Aggressive caption engine: animated word-pop lines, one-word IMPACT
    mode, classic karaoke, emphasis-colored punch words, and slam-in
    keyword overlays — all as ASS events burned in one pass."""
    style = edl.caption_style
    font = style.font if style.font in CAPTION_FONTS else "Anton"
    scale = min(width, height) / 1080  # narrow edge governs line fit
    fs = int(style.size * scale)
    margin_v = int(style.margin_v * (height / 1080))
    hl = _hex_to_ass(style.highlight_color)
    em = _hex_to_ass(style.emphasis_color)
    base = _hex_to_ass(style.base_color)
    # Pop: primary = BASE (inactive words white; active gets explicit \c).
    # Karaoke: primary = highlight, secondary = base (the \kf fill pair).
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Pop,{font},{fs},{base},{base},&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,{style.outline},2,2,60,60,{margin_v},1
Style: Karaoke,{font},{fs},{hl},{base},&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,{style.outline},2,2,60,60,{margin_v},1
Style: Impact,{font},{int(fs * 1.55)},{base},{base},&H00000000,&H80000000,-1,0,0,0,100,100,1,0,1,{style.outline + 1},3,5,60,60,0,1
Style: Slam,{font},{int(fs * 1.35)},{hl},{base},&H00000000,&H80000000,-1,0,0,0,100,100,2,0,1,{style.outline + 1},4,5,60,60,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    emphasis = {_norm_word(w) for w in edl.emphasis_words}
    events: list[str] = []

    def fmt(word: str) -> str:
        return word.upper() if style.uppercase else word

    # ---- caption words (filtered + monotonic = no overlap glitches) ----
    words = _visible_words(edl)
    if words and style.mode == "impact":
        for i, w in enumerate(words):
            end = words[i + 1].start if i + 1 < len(words) else w.end + 0.25
            end = max(end, w.start + 0.12)
            color = hl if _norm_word(w.word) in emphasis else base
            events.append(
                f"Dialogue: 1,{_ass_time(w.start)},{_ass_time(end)},Impact,,"
                f"0,0,0,,{{\\pos({width // 2},{int(height * 0.46)})"
                f"\\c{color}\\fscx135\\fscy135"
                f"\\t(0,80,\\fscx100\\fscy100)}}{fmt(w.word)}")
    elif words:
        # group into short lines, broken on real pauses
        groups: list[list[WordTiming]] = []
        group: list[WordTiming] = []
        for w in words:
            if group and (w.start - group[-1].end > 0.8
                          or len(group) >= style.max_words_per_line):
                groups.append(group)
                group = []
            group.append(w)
        if group:
            groups.append(group)
        if style.mode == "karaoke":
            for g in groups:
                parts = []
                for w in g:
                    dur_cs = max(1, int(round((w.end - w.start) * 100)))
                    parts.append(f"{{\\kf{dur_cs}}}{fmt(w.word)}")
                events.append(
                    f"Dialogue: 1,{_ass_time(g[0].start)},"
                    f"{_ass_time(g[-1].end)},Karaoke,,0,0,0,," + " ".join(parts))
        else:  # pop — one event per active word, animated scale-in
            for g in groups:
                for i, w in enumerate(g):
                    start = w.start
                    end = (g[i + 1].start if i + 1 < len(g)
                           else g[-1].end + 0.25)
                    end = max(end, start + 0.1)
                    parts = []
                    for j, x in enumerate(g):
                        word = fmt(x.word)
                        if j == i:
                            parts.append(
                                f"{{\\c{hl}\\fscx132\\fscy132"
                                f"\\t(0,90,\\fscx100\\fscy100)}}{word}{{\\r}}")
                        elif _norm_word(x.word) in emphasis:
                            parts.append(f"{{\\c{em}}}{word}{{\\r}}")
                        else:
                            parts.append(word)
                    events.append(
                        f"Dialogue: 1,{_ass_time(start)},{_ass_time(end)},"
                        f"Pop,,0,0,0,," + " ".join(parts))

    # ---- slam keyword overlays ----
    for t in edl.texts:
        if not t.enabled:
            continue
        txt = fmt(t.text)
        tfs = int(fs * 1.35 * max(0.3, min(3.0, t.size)))
        events.append(
            f"Dialogue: 2,{_ass_time(t.at)},{_ass_time(t.at + t.duration)},"
            f"Slam,,0,0,0,,{{\\pos({int(width * t.x)},{int(height * t.y)})"
            f"\\fs{tfs}\\fscx240\\fscy240\\t(0,110,\\fscx100\\fscy100)"
            f"\\fad(40,160)}}{txt}")

    out_path.write_text(header + "\n".join(events) + "\n",
                        encoding="utf-8-sig")


# ------------------------------------------------------------- color tools --

GRADES = {
    "none": "",
    "clean": "eq=contrast=1.05:saturation=1.08",
    "vibrant": "eq=contrast=1.09:saturation=1.26:brightness=0.01",
    "cinematic": ("curves=blue='0/0.04 0.5/0.5 1/0.96':"
                  "red='0/0 0.5/0.52 1/1',"
                  "eq=contrast=1.10:saturation=1.10,vignette=angle=PI/5"),
    "moody": ("eq=contrast=1.12:saturation=0.86:brightness=-0.02,"
              "curves=blue='0/0.05 1/1'"),
}


def clip_stats(path: Path, at: float) -> dict | None:
    """Average luma + saturation of a few frames around `at` (signalstats)."""
    proc = subprocess.run(
        [FFMPEG, "-ss", f"{max(0.0, at):.2f}", "-i", str(path),
         "-frames:v", "5", "-vf", "signalstats,metadata=print:file=-",
         "-f", "null", "-"],
        capture_output=True, text=True)
    y, s, n = 0.0, 0.0, 0
    for line in proc.stdout.splitlines():
        if "signalstats.YAVG" in line:
            y += float(line.rsplit("=", 1)[1]); n += 1
        elif "signalstats.SATAVG" in line:
            s += float(line.rsplit("=", 1)[1])
    if not n:
        return None
    return {"y": y / n, "sat": s / n}


def _match_filter(a: dict | None, b: dict | None) -> str:
    """eq adjustment that nudges b-roll toward the A-roll's exposure/sat."""
    if not a or not b:
        return ""
    brightness = max(-0.10, min(0.10, (a["y"] - b["y"]) / 255.0))
    sat = max(0.85, min(1.30, (a["sat"] + 1e-6) / (b["sat"] + 1e-6)))
    return f"eq=brightness={brightness:.3f}:saturation={sat:.3f}"


# ------------------------------------------------------------------ render --

XFADE_MAP = {"fade": "fadeblack", "crossfade": "fade",
             "slideleft": "slideleft", "slideright": "slideright",
             "wipeleft": "wipeleft", "circleopen": "circleopen"}
CUT_DUR = 0.033   # 1 frame — a "cut" inside an xfade chain


def render(edl: EDL, media_dir: Path, work_dir: Path, out_dir: Path,
            sfx_dir: Path | None = None, out_name: str = "final.mp4",
            progress=lambda msg: None) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    W, H, fps = edl.width, edl.height, edl.fps

    durs = [s.out_s - s.in_s for s in edl.segments]
    use_xfade = any(s.transition in XFADE_MAP for s in edl.segments[1:])

    # -- Pass 1: normalize + trim every segment ------------------------------
    seg_files = []
    for i, seg in enumerate(edl.segments):
        src = media_dir / seg.clip
        dst = work_dir / f"seg_{i:03d}.mp4"
        progress(f"cutting segment {i + 1}/{len(edl.segments)} ({seg.clip})")
        has_audio = probe(src)["has_audio"]
        dur = durs[i]
        vf = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
              f"crop={W}:{H},fps={fps},setsar=1")
        if seg.zoom == "punch":
            vf += f",crop=w='iw/1.12':h='ih/1.12',scale={W}:{H}"
        elif seg.zoom == "slow":
            rate = 0.07 / max(1.0, dur * fps)   # ~7% creep over the segment
            vf += (f",zoompan=z='1+{rate:.6f}*on':"
                   f"x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                   f"d=1:s={W}x{H}:fps={fps}")
        vf += ",format=yuv420p"
        cmd = [FFMPEG, "-y", "-ss", f"{seg.in_s:.3f}", "-to", f"{seg.out_s:.3f}",
               "-i", str(src)]
        if not has_audio:
            cmd += ["-f", "lavfi", "-t", f"{dur:.3f}",
                    "-i", "anullsrc=r=48000:cl=stereo"]
        # de-raw the cut: 15ms fades kill clicks at every splice, and
        # per-segment loudnorm evens out level jumps between AI takes
        af = (f"afade=t=in:st=0:d=0.015,"
              f"afade=t=out:st={max(0.0, dur - 0.02):.3f}:d=0.02")
        if has_audio and dur >= 1.5:   # loudnorm misbehaves on tiny slices
            af += ",loudnorm=I=-16:TP=-2:LRA=11"
        cmd += ["-vf", vf, "-af", af,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "192k",
                str(dst)]
        run(cmd)
        seg_files.append(dst)

    # -- Pass 2: join — plain concat, or an xfade transition chain -----------
    base = work_dir / "base.mp4"
    if not use_xfade:
        progress("joining segments")
        concat_list = work_dir / "concat.txt"
        concat_list.write_text(
            "\n".join(f"file '{f.name}'" for f in seg_files), encoding="utf-8")
        run([FFMPEG, "-y", "-f", "concat", "-safe", "0", "-i", "concat.txt",
             "-c", "copy", str(base)], cwd=work_dir)
    else:
        progress("joining segments with transitions")
        # ACTUAL encoded durations — planned durations drift slightly per
        # segment (frame rounding, aac priming) and 19+ segments of drift
        # is exactly how xfade offsets end up past EOF and freeze the video
        act = [probe(f)["duration"] for f in seg_files]
        overlaps = []
        for i, s in enumerate(edl.segments[1:], start=1):
            if s.transition in XFADE_MAP:
                td = min(max(s.transition_dur, 0.1), 0.5)
            else:
                td = CUT_DUR
            # an overlap can never exceed half of either neighbour
            overlaps.append(min(td, act[i - 1] / 2, act[i] / 2))
        # a crossfade that ends exactly on the previous stream's last frame
        # makes xfade collapse to the second input — keep a 2-frame margin
        margin = 2.0 / fps
        chain, cur_v, cur_a = [], "[0:v]", "[0:a]"
        cum = act[0]
        actual_starts = [0.0]
        for i in range(1, len(seg_files)):
            td = overlaps[i - 1]
            name = XFADE_MAP.get(edl.segments[i].transition, "fade")
            off = max(0.0, cum - td - margin)
            chain.append(f"{cur_v}[{i}:v]xfade=transition={name}:"
                         f"duration={td:.3f}:offset={off:.3f}[vx{i}]")
            chain.append(f"{cur_a}[{i}:a]acrossfade=d={td:.3f}[ax{i}]")
            cur_v, cur_a = f"[vx{i}]", f"[ax{i}]"
            actual_starts.append(off)
            cum = off + act[i]  # xfade output length = offset + second input
        cmd = [FFMPEG, "-y"]
        for f in seg_files:
            cmd += ["-i", str(f)]
        cmd += ["-filter_complex", ";".join(chain),
                "-map", cur_v, "-map", cur_a,
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "16",
                "-c:a", "aac", "-b:a", "192k", str(base)]
        run(cmd, cwd=work_dir)

        # remap planned-timeline times onto the actual (compressed) timeline
        planned_starts = [0.0]
        for i in range(1, len(edl.segments)):
            planned_starts.append(planned_starts[-1] + durs[i - 1])

        def shift(t: float) -> float:
            k = 0
            for i, ps in enumerate(planned_starts):
                if t >= ps:
                    k = i
            return max(0.0, actual_starts[k] + (t - planned_starts[k]))

        edl = edl.model_copy(deep=True)  # never mutate the saved plan
        for w in edl.words:
            w.start, w.end = shift(w.start), shift(w.end)
        for b in edl.broll:
            b.at = shift(b.at)
        for s in edl.sfx:
            s.at = shift(s.at)
        for t in edl.texts:
            t.at = shift(t.at)

    # -- Pass 3: compose — b-roll overlays, grade, captions, music ------------
    progress("composing b-roll, captions and music")

    # reference stats from the first A-roll segment, for b-roll color match
    a_stats = None
    if edl.color_match_broll and edl.broll and edl.segments:
        s0 = edl.segments[0]
        a_stats = clip_stats(media_dir / s0.clip,
                             s0.in_s + (s0.out_s - s0.in_s) / 2)

    inputs: list[str] = ["-i", "base.mp4"]
    filters: list[str] = []
    vcur = "[0:v]"

    broll_list = [b for b in edl.broll if b.enabled]
    for j, b in enumerate(broll_list):
        idx = j + 1
        inputs += ["-i", str(media_dir / b.clip)]
        has_xform = b.scale is not None or b.x is not None
        if has_xform and (b.scale or 1.0) < 0.999:
            pw = int(W * (b.scale or 0.42))
            scale = f"scale={pw}:-2,setsar=1"
            bx, by = (b.x if b.x is not None else 0.5), (b.y if b.y is not None else 0.5)
            pos = f"x=W*{bx:.4f}-w/2:y=H*{by:.4f}-h/2"
        elif b.mode == "pip" and not has_xform:
            pw = int(W * 0.42)
            scale = (f"scale={pw}:-2,setsar=1")
            pos = f"x=W-w-{int(W*0.033)}:y={int(H*0.059)}"
        else:
            scale = (f"scale={W}:{H}:force_original_aspect_ratio=increase,"
                     f"crop={W}:{H},setsar=1")
            pos = "x=0:y=0"
        match = ""
        if edl.color_match_broll:
            b_stats = clip_stats(media_dir / b.clip, b.in_s + b.duration / 2)
            mf = _match_filter(a_stats, b_stats)
            match = mf + "," if mf else ""
        afd = min(0.25, b.duration / 4)
        filters.append(
            f"[{idx}:v]trim={b.in_s:.3f}:{b.in_s + b.duration:.3f},"
            f"setpts=PTS-STARTPTS+{b.at:.3f}/TB,fps={fps},{scale},{match}"
            f"format=yuva420p,"
            f"fade=t=in:st={b.at:.3f}:d={afd:.2f}:alpha=1,"
            f"fade=t=out:st={b.at + b.duration - afd:.3f}:d={afd:.2f}:alpha=1"
            f"[b{j}]")
        filters.append(
            f"{vcur}[b{j}]overlay={pos}:eof_action=pass:"
            f"enable='between(t,{b.at:.3f},{(b.at + b.duration):.3f})'[v{j}]")
        vcur = f"[v{j}]"

    in_count = 1 + len(broll_list)  # inputs consumed so far

    grade = GRADES.get(edl.grade, "")
    if grade:
        filters.append(f"{vcur}{grade}[vg]")
        vcur = "[vg]"

    if edl.title:
        # textfile sidesteps drawtext escaping entirely
        (work_dir / "title.txt").write_text(edl.title.upper()[:60],
                                            encoding="utf-8")
        fkey = edl.caption_style.font
        ffile = FONTS_DIR / CAPTION_FONTS.get(fkey, "Anton-Regular.ttf")
        if ffile.exists():
            shutil.copy(ffile, work_dir / "title_font.ttf")
            fontfile = "title_font.ttf"
        else:
            fontfile = "C\\:/Windows/Fonts/arialbd.ttf"
        fs = int(min(W, H) * 0.062)
        filters.append(
            f"{vcur}drawtext=fontfile='{fontfile}':"
            f"textfile=title.txt:fontsize={fs}:fontcolor=white:"
            f"borderw={max(2, fs // 16)}:bordercolor=black:"
            f"x=(w-text_w)/2:y=h*0.16:enable='lt(t,3.2)':"
            f"alpha='if(lt(t,0.35),t/0.35,if(gt(t,2.6),max(0,(3.2-t)/0.6),1))'"
            f"[vt]")
        vcur = "[vt]"

    ass_file = None
    if edl.words or edl.texts:
        if edl.scrim and edl.words:
            scrim_h = int(H * 0.32)
            scrim = work_dir / "scrim.png"
            if not scrim.exists():
                subprocess.run(
                    [FFMPEG, "-y", "-f", "lavfi",
                     "-i", f"gradients=s={W}x{scrim_h}:"
                           f"c0=0x00000000:c1=0x000000A0:"
                           f"x0=0:y0=0:x1=0:y1={scrim_h - 1}",
                     "-frames:v", "1", str(scrim)],
                    capture_output=True, text=True)
            if scrim.exists():
                inputs += ["-i", str(scrim)]
                filters.append(
                    f"{vcur}[{in_count}:v]overlay=x=0:y={H - scrim_h}:"
                    f"eof_action=repeat[vs]")
                vcur = "[vs]"
                in_count += 1
        ass_file = work_dir / "captions.ass"
        write_captions_ass(edl, W, H, ass_file)
        fontsdir = ""
        if FONTS_DIR.exists():
            shutil.copytree(FONTS_DIR, work_dir / "fonts", dirs_exist_ok=True)
            fontsdir = ":fontsdir=fonts"
        filters.append(f"{vcur}subtitles=captions.ass{fontsdir}[vfinal]")
        vcur = "[vfinal]"

    # -- audio graph: voice + ducked music + sfx -> loudnorm ----------------
    next_idx = in_count
    mix_feeds = ["[0:a]"]

    if edl.music and edl.music.enabled:
        m = edl.music
        if m.file.startswith("library:"):
            mpath = Path(__file__).resolve().parent.parent / "assets" / "music" / m.file[8:]
        else:
            mpath = media_dir / m.file
        # planned entry: source offset, timeline entry point, fades
        inputs += ["-stream_loop", "-1",
                   "-ss", f"{max(0.0, m.in_s):.2f}", "-i", str(mpath)]
        base_dur = probe(base)["duration"]
        delay = int(max(0.0, m.at) * 1000)
        fi = max(0.05, m.fade_in)
        fo = max(0.2, m.fade_out)
        fo_st = max(m.at, base_dur - fo)
        filters.append(
            f"[{next_idx}:a]adelay={delay}|{delay},volume={m.gain_db}dB,"
            f"afade=t=in:st={max(0.0, m.at):.2f}:d={fi:.2f},"
            f"afade=t=out:st={fo_st:.2f}:d={fo:.2f}[mraw];"
            f"[mraw][0:a]sidechaincompress=threshold=0.03:ratio=8:"
            f"attack=80:release=600:makeup=1[mduck]")
        mix_feeds.append("[mduck]")
        next_idx += 1

    sfx_list = [s for s in edl.sfx if s.enabled
                and sfx_dir and (sfx_dir / f"{s.name}.wav").exists()]
    for k, s in enumerate(sfx_list):
        inputs += ["-i", str(sfx_dir / f"{s.name}.wav")]
        delay_ms = max(0, int(s.at * 1000))
        filters.append(
            f"[{next_idx}:a]volume={s.gain_db}dB,"
            f"adelay={delay_ms}|{delay_ms}[sfx{k}]")
        mix_feeds.append(f"[sfx{k}]")
        next_idx += 1

    if len(mix_feeds) > 1:
        filters.append(
            "".join(mix_feeds)
            + f"amix=inputs={len(mix_feeds)}:duration=first:"
            f"dropout_transition=2:normalize=0,"
            f"loudnorm=I=-14:TP=-1.5:LRA=11[afinal]")
    else:
        filters.append("[0:a]loudnorm=I=-14:TP=-1.5:LRA=11[afinal]")
    acur = "[afinal]"

    out = out_dir / out_name
    if not filters:
        run([FFMPEG, "-y", "-i", "base.mp4", "-c", "copy", str(out)], cwd=work_dir)
        return out

    cmd = [FFMPEG, "-y", *inputs,
           "-filter_complex", ";".join(filters),
           "-map", vcur, "-map", acur, "-shortest",
           "-c:v", "libx264", "-preset", "medium", "-crf", "18",
           "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart",
           str(out)]
    run(cmd, cwd=work_dir)
    progress("render complete")
    return out
