"""«Плакат»: огромное название стопкой, обложка внизу (9:16) или справа (16:9).

Строки названия влетают по очереди, средняя — цветом из обложки, пульс под бит, обложка поднимается снизу.
Зависимости те же: numpy, opencv, Pillow, ffmpeg.
"""
from __future__ import annotations

import colorsys
import math
import os
import re
import subprocess
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .cover_anim import bump, detect_beats, ease_in, ease_io, ease_out, lerp

FPS = 30
NICE = int(os.environ.get("EDITS_NICE", "0"))
VOW = set("АЕЁИОУЫЭЮЯAEIOUY")


def _lines(song: str) -> list[str]:
    """Название -> до 3 строк плаката. Слова как есть; одно длинное слово режем по слогам."""
    words = re.sub(r"\s+", " ", (song or "").strip().upper()).split(" ")
    words = [w for w in words if w]
    if not words:
        return []
    if len(words) == 1:
        w = words[0]
        n = 3 if len(w) >= 9 else 2 if len(w) >= 6 else 1
        if n == 1:
            return [w]
        cuts, last = [], 0
        for k in range(1, n):
            target = round(len(w) * k / n)
            best = None
            for i in range(max(last + 2, target - 2), min(len(w) - 1, target + 3)):
                if w[i] not in VOW and i + 1 < len(w) and w[i + 1] in VOW:   # слог начинается с согласной+гласной: НЕЗЕМ|НАЯ
                    if best is None or abs(i - target) < abs(best - target):
                        best = i
            cuts.append(best if best else min(max(target, last + 2), len(w) - 1))
            last = cuts[-1]
        parts, p = [], 0
        for c in cuts + [len(w)]:
            parts.append(w[p:c]); p = c
        return [x for x in parts if x]
    while len(words) > 3:                                    # больше трёх слов — склеиваем самые короткие
        i = min(range(len(words) - 1), key=lambda k: len(words[k]) + len(words[k + 1]))
        words[i:i + 2] = [words[i] + " " + words[i + 1]]
    return words


def _accent(rgb: np.ndarray) -> tuple[int, int, int]:
    px = cv2.resize(rgb, (48, 48), interpolation=cv2.INTER_AREA).reshape(-1, 3) / 255.0
    hsv = np.array([colorsys.rgb_to_hsv(*p) for p in px])
    ok = (hsv[:, 1] > 0.4) & (hsv[:, 2] > 0.45)
    if ok.sum() < 20:
        return (240, 144, 48)
    h = float(np.median(hsv[ok, 0]))
    r, g, b = colorsys.hsv_to_rgb(h, min(1.0, float(hsv[ok, 1].mean()) + 0.1), 1.0)
    return int(r * 255), int(g * 255), int(b * 255)


def render_cover_plakat(cover: str, audio: str, out: str, start: float, dur: float, caption: str = "ПРЕМЬЕРА",
                        font_path: str | None = None, song: str = "", artist: str = "", fmt: dict | None = None,
                        seed: int = 7) -> str:
    land = (fmt or {}).get("id") == "16x9"
    W, H = (1920, 1080) if land else (1080, 1920)
    dur = float(max(8.0, min(30.0, dur)))
    N = int(FPS * dur)
    rng = np.random.default_rng(seed)
    BEATS = detect_beats(audio, start, dur)

    def pulse(t, tau=0.30):
        v = 0.0
        for b in BEATS:
            if 0.9 <= b <= t:
                v += 0.8 * (1 - math.exp(-(t - b) / 0.06)) * math.exp(-(t - b) / tau)
        return min(v, 1.2)

    img = cv2.imread(cover)
    if img is None:
        raise ValueError("не удалось прочитать обложку — нужна картинка JPG, PNG или WebP")
    ih, iw = img.shape[:2]
    if ih != iw:
        s_ = min(ih, iw)
        img = img[(ih - s_) // 2:(ih - s_) // 2 + s_, (iw - s_) // 2:(iw - s_) // 2 + s_]
    cov = cv2.cvtColor(img, cv2.COLOR_BGR2RGB)
    ACC = _accent(cov)
    fpath = font_path or str(Path(__file__).resolve().parents[2] / "fonts" / "unbounded-black.ttf")
    f_small = str(Path(__file__).resolve().parents[2] / "fonts" / "inter.ttf")

    # ---- раскладка ----
    lines = _lines(song)
    M = 64
    if land:
        col_w = W * 0.52 - M
        CS = H - 2 * 90                                           # сторона обложки
        cov_cx, cov_cy = W - M - CS / 2, H / 2
    else:
        col_w = W - 2 * M
        CS = int(W - 2 * 60)
        cov_cx = W / 2
    # размер шрифта: самая длинная строка влезает в колонку, не больше потолка
    size = 250 if not land else 170
    if lines:
        probe = ImageFont.truetype(fpath, 100)
        longest = max(probe.getlength(t) for t in lines)
        size = int(min(size, 100 * col_w / max(longest, 1)))
        n = len(lines)
        avail_h = (H * 0.46 if not land else H - 330) / n / 0.95
        size = int(min(size, avail_h))
    lh = int(size * 0.98)
    fnt = ImageFont.truetype(fpath, max(size, 20))
    layers = []                                                    # RGBA-плашки строк
    for k, t in enumerate(lines):
        col = ACC if (k == 1 or len(lines) == 1) else (255, 255, 255)
        w_ = int(fnt.getlength(t)) + 20
        im = Image.new("RGBA", (w_, int(size * 1.3)), (0, 0, 0, 0))
        ImageDraw.Draw(im).text((10, int(size * 0.08)), t, font=fnt, fill=col + (255,))
        layers.append(np.asarray(im, np.float32) / 255)
    block_h = lh * len(lines)
    if land:
        ty0 = int(H / 2 - block_h / 2 - 50)
        tx = M
    else:
        ty0 = 70
        tx = M
        cov_cy = min(H - 150 - CS / 2, ty0 + block_h + 60 + CS / 2 + 40)
        cov_cy = max(cov_cy, ty0 + block_h + 40 + CS / 2)
        cov_cy = min(cov_cy, H - 150 - CS / 2 + 40)

    # ---- карточка обложки ----
    SS = 1000
    card = cv2.resize(cov, (SS, SS), interpolation=cv2.INTER_AREA).astype(np.float32) / 255
    mk = Image.new("L", (SS * 2, SS * 2), 0)
    ImageDraw.Draw(mk).rounded_rectangle([0, 0, SS * 2 - 1, SS * 2 - 1], radius=40 * 2, fill=255)
    mask = np.asarray(mk.resize((SS, SS), Image.LANCZOS), np.float32)[..., None] / 255
    card_rgba = np.concatenate([card * mask, mask], 2)
    src_pts = np.float32([[0, 0], [SS, 0], [SS, SS], [0, SS]])

    # ---- фон: размытая обложка, затемнение к низу ----
    BG = 1400
    bg = cv2.resize(cov, (BG, BG), interpolation=cv2.INTER_AREA).astype(np.float32) / 255
    bg = cv2.GaussianBlur(bg, (0, 0), 34) * 0.55
    sc = max(W, H) / BG * 1.1
    Mx = np.float32([[sc, 0, W / 2 - BG / 2 * sc], [0, sc, H / 2 - BG / 2 * sc]])
    bg = cv2.warpAffine(bg, Mx, (W, H), borderMode=cv2.BORDER_REFLECT)
    yy = np.linspace(0, 1, H, dtype=np.float32)[:, None, None]
    xx = np.linspace(-1, 1, W, dtype=np.float32)[None, :, None]
    bg = bg * (1.0 - 0.75 * yy ** 1.6) * (1 - 0.35 * xx ** 2)
    # зерно на статичном фоне не нужно: добавляем лёгкое на кадр

    fs = ImageFont.truetype(f_small, 34 if not land else 30)
    fcap = ImageFont.truetype(fpath, 40 if not land else 34)

    def text_layer(t, font, color):
        w_ = int(font.getlength(t)) + 20
        im = Image.new("RGBA", (w_, int(font.size * 1.5)), (0, 0, 0, 0))
        ImageDraw.Draw(im).text((10, int(font.size * 0.15)), t, font=font, fill=color)
        return np.asarray(im, np.float32) / 255

    cap_l = text_layer((caption or "ПРЕМЬЕРА").upper(), fcap, (255, 255, 255, 255))
    art_l = text_layer((artist or "").upper(), fs, (215, 215, 220, 255)) if artist else None

    def blit(cv, rgba, x, y, alpha=1.0, scale=1.0):
        if scale != 1.0:
            rgba = cv2.resize(rgba, None, fx=scale, fy=scale, interpolation=cv2.INTER_LINEAR)
        h, w = rgba.shape[:2]
        x, y = int(round(x)), int(round(y))
        x0, y0, x1, y1 = max(x, 0), max(y, 0), min(x + w, W), min(y + h, H)
        if x0 >= x1 or y0 >= y1:
            return
        p = rgba[y0 - y:y1 - y, x0 - x:x1 - x]
        a = p[..., 3:4] * alpha
        cv[y0:y1, x0:x1] = cv[y0:y1, x0:x1] * (1 - a) + p[..., :3] * a

    def persp(cx, cy, size, rx):
        s = size / 2
        pts = []
        for px, py in ((-s, -s), (s, -s), (s, s), (-s, s)):
            ya = py * math.cos(math.radians(rx))
            za = py * math.sin(math.radians(rx))
            f = 1800.0 / (1800.0 + za)
            pts.append([cx + px * f, cy + ya * f])
        return np.float32(pts)

    TO = dur - 0.8

    def frame(t):
        canvas = bg.copy()
        pp = pulse(t)
        fade = (0.85 + 0.15 * min(1, t / 0.25)) * (1 - ease_io((t - TO) / 0.8))
        # строки названия
        for k, lay in enumerate(layers):
            t0 = 0.25 + 0.2 * k
            u = ease_out((t - t0) / 0.55)
            over = 1 + 0.07 * math.sin(min(max((t - t0) / 0.55, 0), 1) * math.pi)
            if u <= 0:
                continue
            sc_ = lerp(1.18, 1.0, u) * (1 + (0.028 * pp if (k == 1 or len(layers) == 1) else 0.012 * pp))
            x = tx - (1 - u) * 240
            y = ty0 + k * lh - (1 - u) * 20
            blit(canvas, lay, x - (lay.shape[1] * (sc_ - 1)) / 2 * 0, y, alpha=min(1, u * 1.6), scale=sc_ * over if over > 1 and u < 1 else sc_)
        # обложка поднимается снизу
        ku = ease_out((t - 0.5) / 0.9)
        cy = cov_cy + (1 - ku) * (H * 0.35)
        size = CS * (0.88 + 0.12 * ku) * (1 + 0.02 * pp) * (1 + 0.012 * math.sin(t * 1.3))
        rx = lerp(38, 0, ku) + 2.0 * math.sin(t * 0.9)
        cx = cov_cx + 8 * math.sin(t * 0.7)
        Mp = cv2.getPerspectiveTransform(src_pts, persp(cx, cy, size, rx))
        layer = cv2.warpPerspective(card_rgba, Mp, (W, H), flags=cv2.INTER_LINEAR, borderValue=0)
        a = layer[..., 3:4] * min(1, ku * 2.2)
        small = cv2.resize(layer, (W // 4, H // 4), interpolation=cv2.INTER_AREA)
        sh = cv2.GaussianBlur(small[..., 3], (0, 0), 10)
        sh = cv2.warpAffine(sh, np.float32([[1, 0, 0], [0, 1, 6]]), (W // 4, H // 4))
        canvas *= (1 - 0.8 * cv2.resize(sh, (W, H))[..., None])
        canvas += cv2.resize(cv2.GaussianBlur(small[..., :3], (0, 0), 18), (W, H)) * 0.35 * (1 + 0.5 * pp)
        canvas = canvas * (1 - a) + layer[..., :3] * a * (1 + 0.04 * pp)
        # подписи
        ca = ease_out((t - 1.3) / 0.6)
        if land:
            ycap = ty0 + block_h + 40
            blit(canvas, cap_l, tx - 10, ycap, ca)
            if art_l is not None:
                blit(canvas, art_l, tx - 10, ycap + 58, ca)
        else:
            ycap = int(cov_cy + CS / 2 + 26)
            blit(canvas, cap_l, M - 10, ycap, ca)
            if art_l is not None:
                blit(canvas, art_l, W - M - art_l.shape[1] + 10, ycap + 6, ca)
        canvas *= fade
        canvas += rng.normal(0, 0.014, (H, W, 1)).astype(np.float32)
        return (np.clip(canvas, 0, 1) * 255).astype(np.uint8)

    vb = min(13.0, 40 * 8 / dur)
    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
           "-i", "-", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", audio, "-map", "0:v", "-map", "1:a",
           "-af", f"afade=t=in:d=0.15,afade=t=out:st={dur - 0.8:.3f}:d=0.8", "-c:a", "aac", "-b:a", "256k",
           "-shortest", "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{vb:.1f}M", "-maxrate", f"{vb * 1.15:.1f}M",
           "-bufsize", f"{vb * 2:.1f}M", "-pix_fmt", "yuv420p", "-movflags", "+faststart", out]
    if NICE:
        cmd = ["nice", "-n", str(NICE)] + cmd
    ff = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in range(N):
            ff.stdin.write(frame(i / FPS).tobytes())
        ff.stdin.close()
    except BrokenPipeError:
        pass
    if ff.wait() != 0:
        raise RuntimeError("ffmpeg: " + ff.stderr.read().decode()[-800:])
    return out
