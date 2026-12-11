"""Стиль «Караоке» (по мотивам плеера Apple Music) — вертикаль 1080x1920, до 40 с.

Размытый цветной фон из обложки, справа сверху обложка с мягким свечением (она слегка «дышит»),
под ней название и артист, полоска времени. Внизу строки песни плавно едут вверх: текущая белая,
соседние тусклые, дальние гаснут. Время строк берётся из выровненного текста трека — режим автоматический.

Лёгкий для сервера: фон считается один раз, строки заранее рисуются масками, на кадр — только наложение.
"""
from __future__ import annotations

import math
import os
import subprocess

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .cover_coin import _accent
from .cover_glow import FONTS, _rounded_mask

W, H, FPS = 1080, 1920, 30
NICE = int(os.environ.get("EDITS_NICE", "0"))
COV = 468                      # сторона обложки
COV_R = 1000                   # правый край обложки/подписей
COV_T = 215
LYR_X, LYR_W = 80, 920         # левый край и ширина строк
CUR_Y = 1180                   # где стоит текущая строка (центр)
GAP = 40


def _font(path: str | None, size: int, bold: bool = True) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(path or str(FONTS / "inter.ttf"), size)
    f.stroke = max(1, size // 22) if (bold and not path) else 0       # inter.ttf — один начертательный вес, жирность добавляем обводкой
    return f


def _wrap(text: str, font, width: int) -> list[str]:
    words, rows, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if cur and font.getlength(t) > width:
            rows.append(cur)
            cur = w
        else:
            cur = t
    if cur:
        rows.append(cur)
    return rows or [""]


def _mask(rows: list[str], font, align: str = "left", width: int = LYR_W) -> np.ndarray:
    asc, desc = font.getmetrics()
    lh = int((asc + desc) * 1.08)
    img = Image.new("L", (width, lh * len(rows) + 8), 0)
    d = ImageDraw.Draw(img)
    for i, r in enumerate(rows):
        x = 0 if align == "left" else width - int(font.getlength(r)) - 8
        d.text((x + 3, i * lh + 3), r, font=font, fill=255, stroke_width=getattr(font, "stroke", 0), stroke_fill=255)
    return np.asarray(img, np.float32) / 255


def _smooth(x):
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def _blit(frame: np.ndarray, mask: np.ndarray, x: int, y: int, alpha: float, color=(255, 255, 255)):
    """Накладывает маску цветом color с прозрачностью alpha; выход за кадр обрезается."""
    if alpha <= 0.01:
        return
    h, w = mask.shape
    y0, y1, x0, x1 = max(0, y), min(H, y + h), max(0, x), min(W, x + w)
    if y1 <= y0 or x1 <= x0:
        return
    m = mask[y0 - y:y1 - y, x0 - x:x1 - x][..., None] * alpha
    reg = frame[y0:y1, x0:x1].astype(np.float32)
    frame[y0:y1, x0:x1] = (reg * (1 - m) + np.float32(color) * m).astype(np.uint8)


def _mmss(t: float) -> str:
    t = max(0, int(t))
    return f"{t // 60}:{t % 60:02d}"


def render(*, cover, audio, out, start, dur, font_path, fmt, fields, lines, icon=None, layout="classic"):
    global W, H, COV, COV_R, COV_T, LYR_X, LYR_W, CUR_Y
    land = (fmt or {}).get("id") == "16x9"
    if land:   # YouTube 1920x1080: слева обложка с подписями, справа строки на всю высоту
        W, H, COV, COV_R, COV_T, LYR_X, LYR_W, CUR_Y = 1920, 1080, 440, 540, 170, 760, 1060, 540
    if not land:
        W, H, COV, COV_R, COV_T, LYR_X, LYR_W, CUR_Y = 1080, 1920, 468, 1000, 215, 80, 920, 1180
    TW = 460 if land else 560                                       # ширина подписей под обложкой
    E_T, E_B = ((70, 110), (930, 110)) if land else ((930, 90), (1800, 110))
    bigl = layout == "big"
    if bigl:    # «крупные строки»: маленькая обложка сверху слева, подписи справа от неё, строки огромные на весь экран
        if land:
            COV, COV_R, COV_T, LYR_X, LYR_W, CUR_Y = 220, 320, 70, 100, 1720, 660
            E_T, E_B, TW = (330, 130), (1000, 80), 1000
        else:
            COV, COV_R, COV_T, LYR_X, LYR_W, CUR_Y = 190, 260, 110, 70, 940, 1020
            E_T, E_B, TW = (430, 170), (1730, 120), 690
    dur = float(max(6.0, min(40.0, dur)))
    N = int(FPS * dur)

    img = cv2.imread(cover)
    if img is None:
        raise ValueError("не удалось прочитать обложку — нужна картинка JPG, PNG или WebP")
    ih, iw = img.shape[:2]
    side = min(ih, iw)
    y0, x0 = (ih - side) // 2, (iw - side) // 2
    cov_rgb = cv2.cvtColor(img[y0:y0 + side, x0:x0 + side], cv2.COLOR_BGR2RGB)
    accent = (_accent(cov_rgb) * 255).astype(np.float32)

    # ---------- фон: обложка на весь кадр, сильно размыта, насыщена и затемнена; чуть больше кадра — для дрейфа ----------
    BW, BH = int(W * 1.25), int(H * 1.25)
    big = cv2.resize(cov_rgb, (BH, BH), interpolation=cv2.INTER_AREA)[:, (BH - BW) // 2:(BH - BW) // 2 + BW] \
        if BH >= BW else cv2.resize(cov_rgb, (BW, BW))[(BW - BH) // 2:(BW - BH) // 2 + BH]
    small = cv2.resize(big, (BW // 8, BH // 8), interpolation=cv2.INTER_AREA)
    small = cv2.GaussianBlur(small, (0, 0), 9)
    hsv = cv2.cvtColor(small, cv2.COLOR_RGB2HSV).astype(np.float32)
    hsv[..., 1] = np.clip(hsv[..., 1] * 1.55, 0, 255)
    hsv[..., 2] = np.clip(hsv[..., 2] * 0.62, 0, 255)
    bg = cv2.cvtColor(hsv.astype(np.uint8), cv2.COLOR_HSV2RGB)
    bg = cv2.resize(bg, (BW, BH), interpolation=cv2.INTER_CUBIC)
    yy, xx = np.mgrid[0:BH, 0:BW].astype(np.float32)
    vig = np.clip(1.15 - 0.9 * (((xx / BW - .5) * 1.5) ** 2 + ((yy / BH - .42) * 1.1) ** 2), 0.25, 1)[..., None]
    low = np.clip((yy / BH - 0.55) / 0.45, 0, 1)[..., None]          # низ темнее: под строками чище
    bg = (bg.astype(np.float32) * vig * (1 - 0.55 * low)).astype(np.uint8)

    # ---------- обложка со скруглением и свечение ----------
    card = cv2.resize(cov_rgb, (COV, COV), interpolation=cv2.INTER_AREA)
    cmask = _rounded_mask(COV, 26)
    pad = 260
    halo = np.zeros((COV + 2 * pad, COV + 2 * pad), np.float32)
    halo[pad:pad + COV, pad:pad + COV] = 1
    halo = cv2.GaussianBlur(halo, (0, 0), 85)[..., None]
    cx, cy = COV_R - COV // 2, COV_T + COV // 2

    # ---------- подписи ----------
    title = (fields.get("title") or "").strip()
    artist = (fields.get("artist") or "").strip()
    def _fit(text, size, lo, **kw):       # одна строка: уменьшаем шрифт, пока влезает; в крайнем случае многоточие
        for sz in range(size, lo - 1, -2):
            f = _font(font_path, sz, **kw)
            if f.getlength(text) <= TW - 12:
                return f, text
        while len(text) > 1 and f.getlength(text + "…") > TW - 12:
            text = text[:-1].rstrip()
        return f, text + "…"
    if title:
        f_t, title = _fit(title, 46, 26)
    if artist:
        f_a, artist = _fit(artist, 32, 20, bold=False)
    talign = "left" if bigl else "right"
    m_title = _mask([title], f_t, talign, TW) if title else None
    m_art = _mask([artist], f_a, talign, TW) if artist else None
    f_s = _font(None, 20, bold=False)
    bar_x0, bar_x1, bar_y = COV_R - COV, COV_R, COV_T + COV + 190
    if bigl:
        bar_x0, bar_x1, bar_y = LYR_X, LYR_X + LYR_W, H - (90 if land else 100)
    lbl_l = [_mask([_mmss(s)], f_s, "left", 120) for s in range(int(dur) + 2)]
    lbl_r = [_mask(["-" + _mmss(dur - s)], f_s, "right", 120) for s in range(int(dur) + 2)]

    # ---------- строки ----------
    L = [{"s": float(l["start"]) - start, "e": float(l["end"]) - start, "t": str(l["text"]).strip()}
         for l in lines if float(l["end"]) > start and float(l["start"]) < start + dur and str(l["text"]).strip()]
    ref = "Также хочется влюбляться"                  # широкий шрифт (Unbounded и т.п.) ужимаем, чтобы строки занимали столько же места, как Inter
    f_ref, f_try = _font(None, 64), _font(font_path, 64)
    base = (104 if not land else 112) if bigl else 64
    f_ref, f_try = _font(None, base), _font(font_path, base)
    sz = max(40, min(base, int(base * f_ref.getlength(ref) / max(1.0, f_try.getlength(ref)))))
    f_l = _font(font_path, sz)
    masks, cen, y = [], [], 0.0
    for l in L:
        m = _mask(_wrap(l["t"], f_l, LYR_W), f_l, "left", LYR_W)
        masks.append(m)
        cen.append(y + m.shape[0] / 2)
        y += m.shape[0] + GAP

    def pos(t: float) -> float:
        """Дробный номер строки «в фокусе»: следующая встаёт ровно в момент начала (смена за ~0,3 с)."""
        if not L:
            return 0.0
        p = 0.0
        for i in range(len(L) - 1):
            a = L[i + 1]["s"] - 0.05
            if t >= a + 0.3:
                p = i + 1.0
            elif t > a:
                p = i + _smooth((t - a) / 0.3)
                break
            else:
                break
        return p

    def frame(i: int) -> np.ndarray:
        t = i / FPS
        # дрейф фона: очень медленно ползёт и чуть масштабируется
        dx, dy = 40 * math.sin(t * 0.35), 55 * math.cos(t * 0.27)
        sc = 1.0 + 0.012 * math.sin(t * 0.5)
        Mx = np.float32([[sc, 0, (W - BW * sc) / 2 + dx], [0, sc, (H - BH * sc) / 2 + dy]])
        f = cv2.warpAffine(bg, Mx, (W, H), flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REFLECT)

        # обложка дышит: ±1,6 % за ~3,6 с, свечение пульсирует в противофазе чуть сильнее
        br = math.sin(t * TAU_3_6)
        k = 1.0 + 0.016 * br
        gl = 0.75 + 0.22 * br
        hy0, hx0 = cy - halo.shape[0] // 2, cx - halo.shape[1] // 2
        ys0, ys1, xs0, xs1 = max(0, hy0), min(H, hy0 + halo.shape[0]), max(0, hx0), min(W, hx0 + halo.shape[1])
        hh = halo[ys0 - hy0:ys1 - hy0, xs0 - hx0:xs1 - hx0] * gl
        reg = f[ys0:ys1, xs0:xs1].astype(np.float32)
        f[ys0:ys1, xs0:xs1] = np.clip(reg * (1 - hh * 0.5) + accent * hh * 0.9, 0, 255).astype(np.uint8)
        s = int(COV * k)
        c_img = cv2.resize(card, (s, s), interpolation=cv2.INTER_LINEAR)
        c_msk = cv2.resize(cmask[..., 0], (s, s), interpolation=cv2.INTER_LINEAR)
        px, py = cx - s // 2, cy - s // 2
        reg = f[py:py + s, px:px + s].astype(np.float32)
        m3 = c_msk[..., None]
        f[py:py + s, px:px + s] = (reg * (1 - m3) + c_img.astype(np.float32) * m3).astype(np.uint8)

        # название, артист, полоска времени
        ty = COV_T + COV + 52
        tx = COV_R - TW
        if bigl:
            tx, ty = COV_R + 36, COV_T + (COV - 110) // 2 - 6
        if m_title is not None:
            _blit(f, m_title, tx, ty, 1.0)
        if m_art is not None:
            _blit(f, m_art, tx, ty + 70, 0.62)
        by = bar_y
        trk = np.zeros((6, bar_x1 - bar_x0), np.float32); trk[:] = 1
        _blit(f, trk, bar_x0, by, 0.28)
        done = int((bar_x1 - bar_x0) * min(1.0, t / dur))
        if done > 0:
            _blit(f, np.ones((6, done), np.float32), bar_x0, by, 0.92)
        cv2.circle(f, (bar_x0 + done, by + 3), 9, (255, 255, 255), -1, cv2.LINE_AA)
        _blit(f, lbl_l[min(int(t), len(lbl_l) - 1)], bar_x0, by + 22, 0.55)
        _blit(f, lbl_r[min(int(t), len(lbl_r) - 1)], bar_x1 - 120, by + 22, 0.55)

        # строки
        p = pos(t)
        shown = _smooth((t - (L[0]['s'] - 0.05)) / 0.3) if L else 0.0     # пока вокала нет, строк на экране нет
        if L and shown > 0:
            i0 = int(math.floor(p))
            fr = p - i0
            yc = cen[i0] + (cen[min(i0 + 1, len(L) - 1)] - cen[i0]) * fr
            for j in range(max(0, i0 - 3), min(len(L), i0 + 5)):
                d = abs(j - p)
                a = max(0.0, 1 - 0.46 * d) ** 1.6
                if j > p + 0.001:
                    a *= 1.0
                top = int(CUR_Y + cen[j] - yc - masks[j].shape[0] / 2)
                edge = _smooth((top - E_T[0]) / E_T[1]) * (1 - _smooth((top + masks[j].shape[0] - E_B[0]) / E_B[1]))
                # при смене строки текущая слегка «стареет» в серый, новая белеет (a уже плавно меняется с p)
                _blit(f, masks[j], LYR_X, top + int(14 * (1 - shown)), a * edge * shown)
        # вход и выход
        if t < 0.5:
            f = (f.astype(np.float32) * (0.35 + 0.65 * _smooth(t / 0.5))).astype(np.uint8)
        if t > dur - 0.8:
            f = (f.astype(np.float32) * (1 - 0.9 * _smooth((t - (dur - 0.8)) / 0.8))).astype(np.uint8)
        return f

    cmd = ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
           "-i", "-", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", audio, "-map", "0:v", "-map", "1:a",
           "-af", f"afade=t=in:d=0.15,afade=t=out:st={dur - 0.8:.3f}:d=0.8", "-c:a", "aac", "-b:a", "192k",
           "-shortest", "-c:v", "libx264", "-preset", "veryfast", "-crf", "22", "-maxrate", "6M", "-bufsize", "12M",
           "-pix_fmt", "yuv420p", "-movflags", "+faststart", out]
    if NICE:
        cmd = ["nice", "-n", str(NICE)] + cmd
    ff = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        for i in range(N):
            ff.stdin.write(frame(i).tobytes())
        ff.stdin.close()
    except BrokenPipeError:
        pass
    if ff.wait() != 0:
        raise RuntimeError("ffmpeg: " + ff.stderr.read().decode()[-800:])


TAU_3_6 = 2 * math.pi / 3.6


if __name__ == "__main__":
    # python -m server.engine.cover_karaoke cover.jpg out.mp4 --title "30" --artist "RAIM TRIGER" --audio a.mp3 --start 12 --dur 20
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("cover"); ap.add_argument("out")
    ap.add_argument("--title", default=""); ap.add_argument("--artist", default="")
    ap.add_argument("--audio", default=""); ap.add_argument("--start", type=float, default=0)
    ap.add_argument("--dur", type=float, default=15); ap.add_argument("--font", default=None)
    ap.add_argument("--lines", default="", help="текст: каждая строка 'старт|конец|текст' в секундах трека")
    a = ap.parse_args()
    ls = []
    if a.lines:
        for row in open(a.lines, encoding="utf-8"):
            s, e, t = row.rstrip("\n").split("|", 2)
            ls.append({"start": float(s), "end": float(e), "text": t})
    audio = a.audio
    if not audio:
        audio = a.out + ".silence.wav"
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100:cl=mono", "-t", str(a.dur + 1), audio], check=True)
    render(cover=a.cover, audio=audio, out=a.out, start=a.start, dur=a.dur, font_path=a.font, fmt={}, fields={"title": a.title, "artist": a.artist}, lines=ls)
