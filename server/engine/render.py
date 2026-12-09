"""Движок монтажа эдитов.

Трек + строки текста с таймингами + папка футажей -> вертикальное видео 1080x1920.
Зависимости: только ffmpeg/ffprobe (с libass) и Python 3.10+.
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import tempfile
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path

W, H, FPS = 1080, 1920, 30
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm"}


@dataclass
class Line:
    start: float  # секунды от начала трека
    end: float
    text: str
    wt: list | None = None      # время каждого слова [[старт, конец], ...] из распознавания


@dataclass
class Style:
    mode: str = "line"          # "line" — строкой, "word" — по одному слову
    font: str = "Inter Light"   # имя семейства (fontconfig)
    font_size: int = 72
    bw: bool = False            # чёрно-белый
    color: str = "FFFFFF"       # цвет текста, hex RRGGBB
    cut: float = 1.0            # средняя длина склейки, сек
    darken: float = 0.10        # затемнение под текст (0..0.4)
    anim: str = "blur"          # появление текста: blur / pop / slide / type / spread / glitch / fade / rise / drop / mix
    invert: bool = False        # текст инвертирует цвета картинки под собой
    grade: str = ""             # цветокоррекция: "" / "cyan"
    letter_case: str = ""        # "upper" / "lower" / "" — как в тексте
    show_next: bool = False     # показывать следующую строку блекло (режим line)
    watermark: str | None = None  # надпись внизу (бесплатный тариф)
    fonts_dir: str | None = None  # папка со шрифтами для libass
    seed: int | None = None


@dataclass
class EditJob:
    audio: Path
    lines: list[Line]
    footage: list[Path]
    out: Path
    priority: list[Path] = field(default_factory=list)   # выбранные артистом клипы: идут первыми, потом остальные
    start: float | None = None  # откуда резать трек; None = с первой строки
    duration: float | None = None
    style: Style = field(default_factory=Style)


# ---------- утилиты ----------

NICE = int(os.environ.get("EDITS_NICE", "0"))  # >0 — рендер с пониженным приоритетом, чтобы не мешать другим сервисам


def _run(cmd: list[str]) -> str:
    if NICE and cmd[0] == "ffmpeg":
        cmd = ["nice", "-n", str(NICE)] + cmd
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"ffmpeg error:\n{p.stderr[-2000:]}")
    return p.stdout


def probe_duration(path: Path) -> float:
    out = _run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "json", str(path)])
    return float(json.loads(out)["format"]["duration"])


def list_footage(folder: Path) -> list[Path]:
    def ok(p: Path) -> bool:          # битые симлинки и пустые файлы пропускаем — иначе ffmpeg падает на «No such file»
        try:
            return p.suffix.lower() in VIDEO_EXT and p.is_file() and p.stat().st_size > 1024
        except OSError:
            return False
    return sorted(p for p in folder.rglob("*") if ok(p))


def _ass_rgb(hexrgb: str, alpha: str = "00") -> str:
    """RRGGBB -> &HAABBGGRR для libass."""
    h = (hexrgb or "FFFFFF").lstrip("#").upper()
    if len(h) != 6 or any(c not in "0123456789ABCDEF" for c in h):
        h = "FFFFFF"
    return f"&H{alpha}{h[4:6]}{h[2:4]}{h[0:2]}"


def _ass_time(t: float) -> str:
    t = max(0.0, t)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h)}:{int(m):02d}:{s:05.2f}"


def _ass_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


# ---------- субтитры ----------

def _anim_line(kind: str, cx: int, cy: int, i: int) -> str:
    if kind == "fade":
        return f"{{\\pos({cx},{cy})\\fad(180,150)}}"
    return _anim(kind, cx, cy, i)


ANIMS = ("fade", "pop", "rise", "blur", "spread", "drop", "glitch", "slide", "type", "letters", "stretch", "wipe", "flash", "smooth", "pulse", "alarm", "zoomin", "wobble")
MIX = ("blur", "type", "letters", "stretch", "wipe", "flash", "glitch")


def _anim(kind: str, cx: int, cy: int, i: int) -> str:
    """ASS-теги появления текста. i — номер слова/строки (для «микса» выбираем по кругу, но детерминированно)."""
    if kind == "mix":
        kind = MIX[(i * 5 + 2) % len(MIX)]
    pos = f"\\pos({cx},{cy})"
    if kind == "pop":
        return f"{{{pos}\\fscx55\\fscy55\\fad(40,40)\\t(0,130,\\fscx114\\fscy114)\\t(130,240,\\fscx100\\fscy100)}}"
    if kind == "rise":
        return f"{{\\move({cx},{cy + 70},{cx},{cy},0,210)\\fad(90,40)}}"
    if kind == "blur":
        return f"{{{pos}\\blur16\\alpha&HFF&\\t(0,240,\\blur0\\alpha&H00&)}}"
    if kind == "spread":
        return f"{{{pos}\\fsp46\\alpha&HFF&\\t(0,300,\\fsp0\\alpha&H00&)\\fad(0,40)}}"
    if kind == "drop":
        return f"{{\\move({cx},{cy - 80},{cx},{cy},0,200)\\frz-7\\t(0,200,\\frz0)\\fad(60,40)}}"
    if kind == "glitch":      # без fscx: ширина не меняется, строка не перескакивает на две
        return f"{{{pos}\\fax0.28\\blur5\\fad(0,40)\\t(0,70,\\fax-0.12\\blur2)\\t(70,150,\\fax0\\blur0)}}"
    if kind == "stretch":     # растяжка по вертикали из размытия (ширина не меняется)
        return f"{{{pos}\\fscy175\\blur14\\alpha&HFF&\\t(0,360,\\fscy100\\blur0\\alpha&H00&)\\fad(0,50)}}"
    if kind == "wipe":        # раскрытие шторкой слева направо
        y1, y2 = cy - 260, cy + 260
        return f"{{{pos}\\clip(0,{y1},0,{y2})\\t(0,380,\\clip(0,{y1},{W},{y2}))\\fad(0,60)}}"
    if kind == "flash":       # вспышка: белое свечение схлопывается в текст
        return f"{{{pos}\\bord9\\3c&HFFFFFF&\\3a&H60&\\blur10\\frz-2\\t(0,210,\\bord0\\blur0\\frz0)\\fad(0,50)}}"
    # плавные: старт всегда уже/мельче финала, ширина не растёт, строка не перескакивает на две
    if kind == "smooth":      # плавная смена: лёгкий блюр и масштаб до нормы
        return f"{{{pos}\\fscx94\\fscy94\\blur8\\alpha&HFF&\\t(0,480,\\fscx100\\fscy100\\blur0\\alpha&H00&)\\fad(0,140)}}"
    if kind == "pulse":       # сигнал: один мягкий вдох свечения
        return (f"{{{pos}\\alpha&HFF&\\bord0\\3c&HFFFFFF&\\3a&HA0&\\blur2\\t(0,260,\\alpha&H00&)"
                f"\\t(160,460,\\bord6\\blur7)\\t(460,800,\\bord0\\blur0)\\fad(0,120)}}")
    if kind == "alarm":       # моргание: одно тихое
        return (f"{{{pos}\\alpha&HFF&\\blur5\\t(0,260,\\alpha&H00&\\blur0)\\t(480,640,\\alpha&H70&)\\t(640,820,\\alpha&H00&)\\fad(0,120)}}")
    if kind == "wobble":      # колебание внутрь: чуть качнулось и осело
        return (f"{{{pos}\\frz2.4\\blur6\\alpha&HFF&\\t(0,260,\\alpha&H00&\\blur0)\\t(0,320,\\frz-1.5)"
                f"\\t(320,620,\\frz0.8)\\t(620,900,\\frz0)\\fad(0,120)}}")
    return f"{{{pos}\\fad(60,40)}}"


def _typed(text: str, dur: float) -> str:
    """Печать как на клавиатуре: буквы проявляются по одной (\\k + прозрачный SecondaryColour)."""
    chars = list(text)
    per = max(2, min(7, int(round(dur * 100 * 0.55 / max(1, len(chars))))))
    return "".join(f"{{\\k{per}}}{c}" for c in chars)


def _emit(layer: int, sty: str, s: float, e: float, text: str, kind: str, cx: int, cy: int, i: int) -> list[str]:
    """Событие(я) для одного текста. slide: залетает слева за границей и уезжает вправо; type: печатается."""
    if kind == "mix":
        kind = MIX[(i * 5 + 2) % len(MIX)]
    esc = _ass_escape(text)
    st = _ass_time
    if kind == "slide":
        d = min(0.26, (e - s) * 0.35)
        far = W // 2 + len(text) * 22 + 60
        if e - s <= 2 * d + 0.05:
            d = (e - s) / 2.2
        out = [f"Dialogue: {layer},{st(s)},{st(s + d)},{sty},,0,0,0,,{{\\move({cx - far},{cy},{cx},{cy},0,{int(d * 1000)})\\blur2}}{esc}",
               f"Dialogue: {layer},{st(s + d)},{st(e - d)},{sty},,0,0,0,,{{\\pos({cx},{cy})}}{esc}",
               f"Dialogue: {layer},{st(e - d)},{st(e)},{sty},,0,0,0,,{{\\move({cx},{cy},{cx + far},{cy},0,{int(d * 1000)})\\blur2}}{esc}"]
        return out
    if kind == "type":
        return [f"Dialogue: {layer},{st(s)},{st(e)},{sty},,0,0,0,,{{\\pos({cx},{cy})\\2a&HFF&\\shad0\\fad(0,120)}}{_typed(esc, e - s)}"]
    if kind == "letters":     # буквы проявляются по очереди из размытия
        chars = list(esc)
        step = max(12, min(55, int(700 / max(1, len(chars)))))
        body = "".join(c if c == " " else f"{{\\alpha&HFF&\\blur9\\t({k * step},{k * step + 170},\\alpha&H00&\\blur0)}}{c}" for k, c in enumerate(chars))
        return [f"Dialogue: {layer},{st(s)},{st(e)},{sty},,0,0,0,,{{\\pos({cx},{cy})\\fad(0,90)}}{body}"]
    if kind == "zoomin":      # приближение фразы: медленный наезд на всю длину строки
        ms = max(600, int((e - s) * 1000))
        return [f"Dialogue: {layer},{st(s)},{st(e)},{sty},,0,0,0,,{{\\pos({cx},{cy})\\fscx92\\fscy92\\alpha&HFF&\\t(0,320,\\alpha&H00&)\\t(0,{ms},\\fscx100\\fscy100)\\fad(0,120)}}{esc}"]
    tags = _anim_line(kind, cx, cy, i) if sty == "Main" else _anim(kind, cx, cy, i)
    return [f"Dialogue: {layer},{st(s)},{st(e)},{sty},,0,0,0,,{tags}{esc}"]


def build_ass(lines: list[Line], offset: float, length: float, style: Style) -> str:
    """Строки -> ASS-файл. offset — где начинается отрывок в треке."""
    if style.invert:
        style = dataclasses.replace(style, color="FFFFFF")     # маска инверсии: белый текст на чёрном
    fs = style.font_size
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{style.font},{fs},{_ass_rgb(style.color)},{_ass_rgb(style.color)},&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,0,2,5,120,120,0,1
Style: Next,{style.font},{int(fs*0.8)},{_ass_rgb(style.color, "70")},{_ass_rgb(style.color, "70")},&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,0,1,5,140,140,0,1
Style: Word,{style.font},{int(fs*1.45)},{_ass_rgb(style.color)},{_ass_rgb(style.color)},&H00000000,&H64000000,0,0,0,0,100,100,0,0,1,0,2,5,80,80,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    ev: list[str] = []
    cx, cy = W // 2, int(H * 0.52)
    visible = [ln for ln in lines if ln.end > offset and ln.start < offset + length]
    if style.letter_case in ("upper", "lower"):
        fn = str.upper if style.letter_case == "upper" else str.lower
        visible = [Line(ln.start, ln.end, fn(ln.text), ln.wt) for ln in visible]

    for i, ln in enumerate(visible):
        s = max(0.0, ln.start - offset)
        e = min(length, ln.end - offset)
        if e <= s:
            continue
        if style.mode == "word":
            words = ln.text.split()
            if not words:
                continue
            wt = ln.wt if (ln.wt and len(ln.wt) == len(words) and abs(ln.wt[0][0] - ln.start) < 0.6) else None
            if wt:      # точные времена слов: слово появляется, когда его поют, и не висит в паузе
                for k, w in enumerate(words):
                    ws = max(0.0, wt[k][0] - offset)
                    nxt = wt[k + 1][0] - offset if k + 1 < len(words) else wt[k][1] - offset + 0.25
                    we = min(nxt, ws + max(0.4, wt[k][1] - wt[k][0] + 0.3), length)
                    if we <= ws or ws >= length:
                        continue
                    ev += _emit(0, "Word", ws, we, w, style.anim, cx, cy, k + i)
            else:       # времён слов нет (строка угадана или отредактирована) — делим время строки по числу букв
                total = sum(len(w) + 2 for w in words)
                t = s
                for w in words:
                    d = (e - s) * (len(w) + 2) / total
                    ev += _emit(0, "Word", t, t + d, w, style.anim, cx, cy, len(ev))
                    t += d
        else:
            ev += _emit(1, "Main", s, e, ln.text, style.anim, cx, cy, i)
            if style.show_next and i + 1 < len(visible):
                nxt = visible[i + 1]
                ev.append(f"Dialogue: 0,{_ass_time(s)},{_ass_time(e)},Next,,0,0,0,,"
                          f"{{\\pos({cx},{cy + int(fs * 1.9)})\\fad(180,150)}}{_ass_escape(nxt.text)}")
    if style.watermark:
        # знак ездит из правого нижнего угла в левый верхний и обратно, по 6 с на ход
        fs_w = 40; hw = int(len(style.watermark) * fs_w * 0.36) + 20
        ax, ay, bx, by = W - 60 - hw, H - 170, 60 + hw, 230
        leg, tt, k = 6.0, 0.0, 0
        while tt < length:
            te = min(length, tt + leg)
            p0, p1 = ((ax, ay), (bx, by)) if k % 2 == 0 else ((bx, by), (ax, ay))
            ms = int((te - tt) * 1000)
            ev.append(f"Dialogue: 2,{_ass_time(tt)},{_ass_time(te)},Next,,0,0,0,,"
                      f"{{\\an5\\move({p0[0]},{p0[1]},{p1[0]},{p1[1]},0,{ms})\\fs{fs_w}\\b1\\alpha&H70&}}{_ass_escape(style.watermark)}")
            tt, k = te, k + 1
    return header + "\n".join(ev) + "\n"


# ---------- нарезка футажа ----------

_STATS = Path(os.environ.get("EDITS_DATA", Path(__file__).resolve().parents[2] / "data")) / "footage_dark.json"


def _is_dark_card(p: Path, dur: float) -> bool:
    """Заставки/логотипы на чёрном: почти чёрный кадр в 2 из 3 точек. Результат кэшируется (один лёгкий кадр на точку)."""
    try:
        st = p.stat(); key = f"{p}|{st.st_size}|{int(st.st_mtime)}"
        cache = json.loads(_STATS.read_text()) if _STATS.exists() else {}
    except Exception:
        key, cache = None, {}
    if key and key in cache:
        return cache[key]
    dark = 0
    for f in (0.25, 0.5, 0.75):
        try:
            r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-ss", f"{dur * f:.2f}", "-i", str(p), "-frames:v", "1",
                                "-vf", "scale=32:32,format=gray", "-f", "rawvideo", "-"], capture_output=True, timeout=20)
            b = r.stdout
            if b and sum(b) / len(b) < 30:
                dark += 1
        except Exception:
            pass
    res = dark >= 2
    if key:
        try:
            cache[key] = res; _STATS.parent.mkdir(parents=True, exist_ok=True); _STATS.write_text(json.dumps(cache))
        except Exception:
            pass
    return res


def plan_cuts(footage: list[Path], length: float, cut: float, rng: random.Random, priority: list[Path] | None = None):
    """Возвращает список (файл, offset, dur). Клипы не повторяются: сначала выбранные артистом (по порядку),
    затем остальные вперемешку, каждый файл один раз. Если файлов не хватило на весь хронометраж, берём
    ещё не использованные куски тех же файлов (без пересечений), и только в крайнем случае любой кусок."""
    durs = {p: probe_duration(p) for p in footage}
    good = [p for p in footage if durs[p] <= 0.3 or not _is_dark_card(p, durs[p])]
    if len(good) >= max(3, len(footage) // 3):      # если всё тёмное (ночной футаж) — не режем выбор
        footage = good
        priority = [p for p in (priority or []) if p in good] or None
    prio = [p for p in (priority or []) if p in durs and durs[p] > 0.3]
    rest = [p for p in footage if p not in prio and durs[p] > 0.3]
    rng.shuffle(rest)
    pool = prio + rest or list(footage)
    plan, t, used, qi = [], 0.0, {}, 0
    while t < length - 0.01:
        d = min(length - t, cut * rng.uniform(0.8, 1.25))
        if length - t - d < 0.4:      # не оставлять огрызок в конце
            d = length - t
        if qi < len(pool):            # первый проход: каждый файл ровно один раз
            p = pool[qi]; qi += 1
            lo = 1.2 if durs[p] > d + 3.0 else 0.0
            max_off = max(lo, durs[p] - d - 0.05 - (1.0 if lo else 0.0))
            off = rng.uniform(lo, max_off) if max_off > lo else lo
        else:                         # файлов не хватило: свободные куски тех же файлов, без пересечений
            best = None
            for p in rng.sample(pool, len(pool)):
                max_off = max(0.0, durs[p] - d - 0.05)
                for _ in range(25):
                    o = rng.uniform(0, max_off) if max_off > 0 else 0.0
                    if all(o + d <= a or o >= b for a, b in used.get(p, [])):
                        best = (p, o); break
                if best:
                    break
            if best is None:
                p = rng.choice(pool); best = (p, 0.0)
            p, off = best
        dd = min(d, durs[p])
        used.setdefault(p, []).append((off, off + dd))
        plan.append((p, off, dd))
        t += d
    return plan


# ---------- сборка ----------

def render_edit(job: EditJob) -> Path:
    st = job.style
    rng = random.Random(st.seed)
    if not job.lines and job.start is None:
        raise ValueError("нет строк текста и не задан фрагмент")
    if not job.footage:
        raise ValueError("нет футажей")

    start = job.start if job.start is not None else max(0.0, job.lines[0].start - 0.3)
    if job.duration is not None:
        length = job.duration
    else:
        last_end = max(ln.end for ln in job.lines)
        length = min(45.0, last_end - start + 0.6)
    length = min(length, probe_duration(job.audio) - start)
    if length < 3:
        raise ValueError("отрывок слишком короткий")

    plan = plan_cuts(job.footage, length, st.cut, rng, job.priority)

    with tempfile.TemporaryDirectory() as tmp:
        ass_path = Path(tmp) / "subs.ass"
        ass_path.write_text(build_ass(job.lines, start, length, st), encoding="utf-8")

        cmd = ["ffmpeg", "-y", "-v", "error"]
        for p, off, d in plan:
            cmd += ["-ss", f"{off:.3f}", "-t", f"{d:.3f}", "-i", str(p)]
        cmd += ["-ss", f"{start:.3f}", "-t", f"{length:.3f}", "-i", str(job.audio)]

        parts = []
        for i, (_, _, d) in enumerate(plan):
            parts.append(
                f"[{i}:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                f"fps={FPS},setsar=1,format=yuv420p,trim=duration={d:.3f},setpts=PTS-STARTPTS[v{i}]"
            )
        chain = "".join(f"[v{i}]" for i in range(len(plan)))
        tail = []
        if st.darken > 0:
            tail.append(f"eq=brightness={-st.darken:.2f}:contrast=1.05")
        tail.append("vignette=PI/5")
        look = []                 # окраска картинки: циан или ч/б
        if st.grade == "cyan":
            look.append("hue=s=0,colorchannelmixer=rr=0.10:gg=0.66:bb=1.0,eq=contrast=1.12")
        elif st.bw:
            look.append("hue=s=0")
        look_neg = ["hue=s=0"] if (st.bw and st.grade != "cyan") else []     # негатив для инверсии берём с цветной картинки, чтобы на циане он был виден
        look += tail
        look_neg += tail
        ass_arg = str(ass_path).replace("\\", "/").replace(":", "\\:")
        ass_f = (f"ass=filename='{ass_arg}':fontsdir='" + str(st.fonts_dir).replace("\\", "/").replace(":", "\\:") + "'"
                 if st.fonts_dir else f"ass='{ass_arg}'")
        if st.invert:
            # текст рисуем белым на чёрном (это маска) и в его контуре берём негатив картинки
            parts.append(f"{chain}concat=n={len(plan)}:v=1:a=0,format=gbrp,split[ba0][bb0]")
            parts.append(f"[ba0]{','.join(look)},format=gbrp[ba]")
            parts.append(f"[bb0]{','.join(look_neg)},format=gbrp,negate[bn]")
            parts.append(f"color=c=black:s={W}x{H}:r={FPS}:d={length:.3f},format=gbrp,{ass_f},format=gbrp[bm]")
            parts.append("[ba][bn][bm]maskedmerge,format=yuv420p[vout]")
        else:
            look.append(ass_f)
            parts.append(f"{chain}concat=n={len(plan)}:v=1:a=0,{','.join(look)}[vout]")
        a_idx = len(plan)
        parts.append(f"[{a_idx}:a]afade=t=in:d=0.25,afade=t=out:st={max(0, length-0.6):.3f}:d=0.6[aout]")

        cmd += ["-filter_complex", ";".join(parts),
                "-map", "[vout]", "-map", "[aout]",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
                "-pix_fmt", "yuv420p", "-r", str(FPS),
                "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", "-t", f"{length:.3f}",
                str(job.out)]
        job.out.parent.mkdir(parents=True, exist_ok=True)
        _run(cmd)
    return job.out
