"""LUDUS EDITS — сервер мини-аппки.

Запуск: uvicorn server.main:app --host 0.0.0.0 --port 8444 --ssl-keyfile ... --ssl-certfile ...
Настройки — в /opt/edits/.env (см. deploy/env.example).
"""
from __future__ import annotations

import datetime
import json
import logging
import tempfile
import os
from urllib.parse import urlsplit
import random
import re
import shutil
import sqlite3
import asyncio
import subprocess
import threading
import time
import uuid
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, Header, HTTPException, UploadFile, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from .engine import align, render
from .engine import cover_styles
from . import ranks, billing, pay
from .tg import Bot

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("edits")
logging.getLogger("httpx").setLevel(logging.WARNING)  # не писать токен бота в лог

ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("EDITS_DATA", ROOT / "data"))
FOOTAGE = Path(os.environ.get("EDITS_FOOTAGE", ROOT / "footage"))
WEB = Path(os.environ.get("EDITS_WEB", ROOT))
BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "")
OWNER_IDS = {int(x) for x in os.environ.get("OWNER_IDS", "").replace(" ", "").split(",") if x}
FREE_EDITS = int(os.environ.get("FREE_EDITS", "3"))
PRO_DAILY = 20          # безлимитный доступ: не больше стольких роликов в сутки


def is_pro(u) -> bool:
    try:
        return bool(u["plan_until"]) and u["plan_until"] > time.time()
    except (KeyError, IndexError):
        return False
# страница может открываться с GitHub Pages (из России Cloudflare обрезает большие ответы),
# тогда API вызывается с другого адреса. Список адресов страницы через запятую.
CORS_ORIGINS = [o.strip().rstrip("/") for o in os.environ.get("CORS_ORIGINS", "https://raimtriger.github.io").split(",") if o.strip()]
DEV =os.environ.get("EDITS_DEV") == "1"            # локальные тесты без Telegram
AUTO_ASR = os.environ.get("EDITS_AUTO_ASR") == "1"  # авто-распознавание текста при загрузке; по умолчанию выключено: строки берём из текста, время ставит артист тапами
FAKE_ASR = os.environ.get("EDITS_FAKE_ASR") == "1"  # тесты без модели распознавания
MAX_MP3 = 20            # треков mp3 (и прочих сжатых) на пользователя, кроме основателя: сервер маленький
MAX_WAV = 5             # wav тяжёлые, их меньше
MONTH_CAP = 100         # роликов в месяц на аккаунт (кроме основателя): эдиты, анимации, караоке
REF_NEED = 1            # приглашённый засчитывается после стольких готовых эдитов
REF_MIN_SEC = 8         # ...если ролик не короче стольких секунд
REF_DAY_MAX = 10        # не больше стольких засчитанных друзей в сутки на одного пригласившего (защита от накрутки)
LEGAL_URL = os.environ.get("LEGAL_URL", "https://raimtriger.github.io/edits/legal").rstrip("/")


def month_start() -> float:
    n = datetime.datetime.now()
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
MAX_UPLOAD = 80 * 1024 * 1024
MAX_TRACK_SEC = 8 * 60

FONTS_DIR = ROOT / "fonts"
# ключ: (семейство в файле, множитель размера, подпись)
FONTS = {"inter": ("LE Inter", 1.0, "Inter Light"), "unbounded": ("LE Unbounded", 0.78, "Unbounded"),
         "cormorant": ("LE Cormorant", 1.22, "Cormorant"), "oswald": ("LE Oswald", 1.08, "Oswald"),
         "tenor": ("LE Tenor", 0.95, "Tenor Sans"),
         "amatic": ("LE Amatic SC", 1.5, "Amatic SC"),
         "avante": ("LE Avante", 1.0, "Avante"),
         "days": ("LE Days", 0.91, "Days"),
         "dsnarrow": ("LE DS Narrow", 1.5, "DS Narrow"),
         "dsposter": ("LE DS Poster", 0.72, "DS Poster"),
         "verbundene": ("LE Verbundene", 1.0, "Verbundene"),
         "neucha": ("LE Neucha", 1.27, "Neucha"),
         "vga": ("LE Px VGA", 1.08, "Px VGA"),
         "rubica": ("LE Rubica", 1.13, "Rubica"),
         "rubikmono": ("LE Rubik Mono", 0.76, "Rubik Mono"),
         "seymour": ("LE Seymour One", 0.69, "Seymour One"),
         "typewriter_b": ("LE Typewriter Bold", 1.14, "Typewriter Bold"),
         "typewriter": ("LE Typewriter", 1.14, "Typewriter"),
         "victor": ("LE Victor Mono", 1.02, "Victor Mono"),
         "bebas": ("LE Bebas Neue", 1.35, "Bebas Neue"),
         "benzin": ("LE Benzin ExtraBold", 0.68, "Benzin ExtraBold"),
         "soyuz": ("LE Soyuz Grotesk", 1.05, "Soyuz Grotesk"),
         "beware": ("LE Beware", 0.9, "Beware"),
         "ukij": ("LE UKIJ Tor", 0.98, "UKIJ Tor"),
         "kreadon": ("LE Kreadon Bold", 1.0, "Kreadon Bold")}
FONT_EXT = {".ttf", ".otf"}
MAX_FONT = 8 * 1024 * 1024
IMG_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic"}
MAX_COVER = 15 * 1024 * 1024
for d in (DATA / "tracks", DATA / "edits", DATA / "covers", DATA / "fonts"):
    d.mkdir(parents=True, exist_ok=True)
FOOTAGE.mkdir(parents=True, exist_ok=True)

FOOTAGE_NAMES = {"city": "Город", "road": "Дорога", "night": "Ночной город", "love": "Девушки и пары", "nature": "Природа",
                 "bokeh": "Боке и огни", "cinema": "Кино · чистые права", "stock": "Стоки",
                 "mix": "Микс (всё)"}

# ---------------- база ----------------
try:        # страховка: копия базы раз в сутки перед работой (хранятся 7 последних), треки и тексты лежат в data/ и не трогаются обновлениями
    import shutil as _sh
    _db = DATA / "edits.db"
    if _db.exists():
        _bk = DATA / f"edits.db.bak-{time.strftime('%Y%m%d')}"
        if not _bk.exists():
            _sh.copy2(_db, _bk)
        for _old in sorted(DATA.glob("edits.db.bak-*"))[:-7]:
            _old.unlink(missing_ok=True)
except Exception as _e:
    print("db backup failed:", _e)
db = sqlite3.connect(DATA / "edits.db", check_same_thread=False)
db.row_factory = sqlite3.Row
lock = threading.Lock()
with lock:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, tg_id INTEGER UNIQUE, name TEXT,
        is_owner INTEGER DEFAULT 0, free_left INTEGER, created REAL);
    CREATE TABLE IF NOT EXISTS tracks(id TEXT PRIMARY KEY, user_id INTEGER, title TEXT, audio TEXT, lyrics TEXT,
        lines TEXT, frag_start REAL, frag_end REAL, duration REAL, status TEXT, error TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS fonts(id TEXT PRIMARY KEY, user_id INTEGER, family TEXT, path TEXT, created REAL);
    CREATE TABLE IF NOT EXISTS edits(id TEXT PRIMARY KEY, user_id INTEGER, track_id TEXT, params TEXT,
        status TEXT, video TEXT, error TEXT, created REAL);
    """)
    cols = [r[1] for r in db.execute("PRAGMA table_info(tracks)")]
    if "cover" not in cols:
        db.execute("ALTER TABLE tracks ADD COLUMN cover TEXT")  # обложка трека
    if "artist" not in cols:
        db.execute("ALTER TABLE tracks ADD COLUMN artist TEXT DEFAULT ''")  # имя артиста
    if "instrumental" not in cols:
        db.execute("ALTER TABLE tracks ADD COLUMN instrumental INTEGER DEFAULT 0")  # композиция без слов
    db.execute("CREATE TABLE IF NOT EXISTS invites(code TEXT PRIMARY KEY, created REAL, used_by INTEGER, used_at REAL)")
    ucols = [r[1] for r in db.execute("PRAGMA table_info(users)")]
    if "username" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN username TEXT")                 # @ник без собаки, нижний регистр
    if "plan_until" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN plan_until REAL")               # безлимит до этой даты (не более PRO_DAILY роликов в сутки)
    if "rank_earned" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN rank_earned TEXT")             # заработанный ранг (не падает)
    if "rank_paid" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN rank_paid TEXT")               # купленный или выданный вручную
    db.execute("CREATE TABLE IF NOT EXISTS rank_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, user_id INTEGER, old TEXT, new TEXT, why TEXT)")
    if "ref_code" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN ref_code TEXT")                # личный код приглашения
    if "ref_by" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN ref_by INTEGER")               # кто пригласил (users.id)
    if "ref_done" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN ref_done INTEGER DEFAULT 0")   # 1 = приглашённый уже засчитан
    db.execute("CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, user_id INTEGER, name TEXT, meta TEXT)")
    db.execute("CREATE INDEX IF NOT EXISTS ev_name ON events(name, ts)")
    db.execute("CREATE TABLE IF NOT EXISTS pending(username TEXT PRIMARY KEY, created REAL)")
    if "plan_days" not in [r[1] for r in db.execute("PRAGMA table_info(pending)")]:
        db.execute("ALTER TABLE pending ADD COLUMN plan_days INTEGER")   # выдано по @нику, человек ещё не заходил
    if "allowed" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN allowed INTEGER DEFAULT 0")     # доступ в аппку (владелец — всегда)
        db.execute("UPDATE users SET allowed=1 WHERE is_owner=1")
    if "daily" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN daily INTEGER DEFAULT 0")      # ежедневный эдит включён
    if "daily_last" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN daily_last TEXT")              # дата последнего ежедневного эдита (МСК)
    if "auto" not in ucols:
        db.execute("ALTER TABLE users ADD COLUMN auto TEXT")                    # настройки авто-режима (JSON)
    db.commit()


def q(sql: str, args=(), one=False):
    with lock:
        cur = db.execute(sql, args)
        db.commit()
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


billing.init(q)


def ev(uid, name: str, meta: str = ""):
    """метрика: событие в журнал (ошибки метрики не должны ломать работу)"""
    try:
        q("INSERT INTO events(ts,user_id,name,meta) VALUES(?,?,?,?)", (time.time(), uid, name[:40], meta[:200]))
    except Exception:
        pass


def ref_code_of(u) -> str:
    if u["ref_code"]:
        return u["ref_code"]
    code = uuid.uuid4().hex[:8]
    q("UPDATE users SET ref_code=? WHERE id=?", (code, u["id"]))
    return code


def ref_stats(u) -> dict:
    inv = q("SELECT COUNT(*) c FROM users WHERE ref_by=?", (u["id"],), one=True)["c"]
    ok = q("SELECT COUNT(*) c FROM users WHERE ref_by=? AND ref_done=1", (u["id"],), one=True)["c"]
    return {"invited": inv, "counted": ok}


def _notify_owners(text: str):
    if not bot:
        return
    for oid in OWNER_IDS:
        try:
            bot.send_message(oid, text)
        except Exception:
            pass


def user_rank(u) -> tuple[str, dict]:
    """текущий ранг и статистика; рост заработанного ранга сохраняем, начисляем бонусы и сообщаем человеку"""
    res = billing.refresh(q, u["id"])
    u2 = q("SELECT * FROM users WHERE id=?", (u["id"],), one=True) or u
    key = ranks.effective(u2, res["st"], is_pro(u2))
    if not u2["is_owner"]:
        if bot and (res["reached"] or res["bonus"]):
            top = res["reached"][-1] if res["reached"] else None
            gift = sum(n for _, n in res["bonus"])
            msg = (f"Новый ранг: {ranks.NAMES[top]} 🎉 " if top else "") + (f"Подарок: +{billing.ed(gift)} на баланс. " if gift else "") + "Открой профиль, там видно, что ранг даёт."
            try:
                bot.send_message(u2["tg_id"], msg)
            except Exception:
                pass
        if res["producer_ready"] and ranks.idx(key) < ranks.idx("producer") and not q("SELECT 1 FROM events WHERE user_id=? AND name='producer_ready'", (u2["id"],), one=True):
            ev(u2["id"], "producer_ready")
            who = ("@" + u2["username"]) if u2["username"] else u2["name"]
            _notify_owners(f"{who} выполнил условия Продюсера: покупки {res['st']['bought']} ₽, друзей {res['st']['invited']}. Проверь и выдай: /rank {who} producer")
    return key, res["st"]


def month_count(u, cat: str) -> int:
    """роликов за месяц по категории: edit / anim / karaoke"""
    like = {"edit": '%"kind": "edit"%', "anim": '%"kind": "cover"%', "karaoke": '%"style": "premiere_karaoke"%'}[cat]
    sql = "SELECT COUNT(*) c FROM edits WHERE user_id=? AND created>=? AND status!='error' AND params LIKE ?"
    n = q(sql, (u["id"], month_start(), like), one=True)["c"]
    if cat == "anim":      # анимации без караоке
        n -= month_count(u, "karaoke")
    return n


def _audio_hash(path: str) -> str:
    import hashlib
    try:
        return hashlib.sha1(Path(path).read_bytes()[:3_000_000]).hexdigest()
    except Exception:
        return ""


def check_referral(user_id: int):
    """После готового эдита: друг засчитывается пригласившему, если сделал настоящий ролик
    (REF_NEED эдитов, не короче REF_MIN_SEC; один и тот же файл у разных друзей одного человека не считается)."""
    u = q("SELECT * FROM users WHERE id=?", (user_id,), one=True)
    if not u or not u["ref_by"] or u["ref_done"]:
        return
    n = q("SELECT COUNT(*) c FROM edits WHERE user_id=? AND status='done'", (user_id,), one=True)["c"]
    if n < REF_NEED:
        return
    last = q("SELECT * FROM edits WHERE user_id=? AND status='done' ORDER BY created DESC LIMIT 1", (user_id,), one=True)
    t = q("SELECT * FROM tracks WHERE id=?", (last["track_id"],), one=True) if last else None
    if not t:
        return
    p = json.loads(last["params"])
    fr = p.get("frag") or [t["frag_start"] or 0, t["frag_end"] or 0]
    if (fr[1] - fr[0]) < REF_MIN_SEC and (t["duration"] or 0) < REF_MIN_SEC:
        return
    h = _audio_hash(t["audio"] or "")
    if h and q("SELECT 1 FROM events e JOIN users x ON x.id=e.user_id WHERE e.name='ref_hash' AND e.meta=? AND x.ref_by=? AND x.id!=?",
               (h, u["ref_by"], user_id), one=True):
        return                                                                  # тот же файл уже засчитан от другого друга этого человека
    if q("SELECT COUNT(*) c FROM events WHERE user_id=? AND name='ref_counted' AND ts>=?", (u["ref_by"], time.time() - 86400), one=True)["c"] >= REF_DAY_MAX:
        return                                                                  # суточный потолок, засчитаем после следующего эдита
    inviter = q("SELECT * FROM users WHERE id=?", (u["ref_by"],), one=True)
    q("UPDATE users SET ref_done=1 WHERE id=?", (user_id,))
    ev(user_id, "ref_hash", h)
    if not inviter:
        return
    ev(inviter["id"], "ref_counted", str(user_id))
    cnt = ref_stats(inviter)["counted"]
    if bot:
        try:
            bot.send_message(inviter["tg_id"], f"Твой друг {u['name']} сделал эдит. Засчитано приглашение №{cnt}.")
        except Exception:
            pass
    user_rank(inviter)                                                          # возможно, это открыло новый ранг


def upsert_user(tg: dict) -> sqlite3.Row:
    name = " ".join(x for x in (tg.get("first_name"), tg.get("last_name")) if x) or tg.get("username") or "Артист"
    un = (tg.get("username") or "").lower() or None
    u = q("SELECT * FROM users WHERE tg_id=?", (tg["id"],), one=True)
    if u:
        if un and u["username"] != un:
            q("UPDATE users SET username=? WHERE tg_id=?", (un, tg["id"]))
        pr = q("SELECT * FROM pending WHERE username=?", (un,), one=True) if un else None
        if pr:
            q("UPDATE users SET allowed=1 WHERE tg_id=?", (tg["id"],))
            if pr["plan_days"]:
                q("UPDATE users SET plan_until=? WHERE tg_id=?", (time.time() + pr["plan_days"] * 86400, tg["id"]))
            q("DELETE FROM pending WHERE username=?", (un,))
        return q("SELECT * FROM users WHERE tg_id=?", (tg["id"],), one=True)
    first = q("SELECT COUNT(*) c FROM users", one=True)["c"] == 0
    owner = 1 if (tg["id"] in OWNER_IDS or (not OWNER_IDS and first)) else 0
    prow = q("SELECT * FROM pending WHERE username=?", (un,), one=True) if un else None
    pend = bool(prow)
    q("INSERT INTO users(tg_id,name,is_owner,free_left,created,allowed,username,plan_until) VALUES(?,?,?,?,?,?,?,?)",
      (tg["id"], name, owner, FREE_EDITS, time.time(), 1 if (owner or pend) else 0, un,
       time.time() + prow["plan_days"] * 86400 if (prow and prow["plan_days"]) else None))
    if pend:
        q("DELETE FROM pending WHERE username=?", (un,))
    return q("SELECT * FROM users WHERE tg_id=?", (tg["id"],), one=True)


# ---------------- Telegram ----------------
# метка версии в адресе аппки: после обновления Telegram обязан загрузить свежий index.html, а не копию из кэша
BUILD = time.strftime("%m%d-%H%M", time.localtime((WEB / "index.html").stat().st_mtime)) if (WEB / "index.html").exists() else "dev"
APP_URL = (WEBAPP_URL + ("&" if "?" in WEBAPP_URL else "?") + "v=" + BUILD) if WEBAPP_URL else ""
bot = Bot(BOT_TOKEN, APP_URL) if BOT_TOKEN else None


def _is_owner_tg(tg_id: int) -> bool:
    u = q("SELECT is_owner FROM users WHERE tg_id=?", (tg_id,), one=True)
    return bool(u and u["is_owner"]) or tg_id in OWNER_IDS


def _on_start(tg_user: dict, text: str = "/start"):
    u = upsert_user(tg_user)
    parts = text.split(maxsplit=1)
    code = parts[1].strip() if len(parts) > 1 else ""
    if code.startswith("ref_"):                                              # ссылка-приглашение от друга: вход открыт, +1 эдит новичку
        inviter = q("SELECT * FROM users WHERE ref_code=?", (code[4:],), one=True)
        fresh = (time.time() - (u["created"] or 0)) < 300 and not u["ref_by"]
        if inviter and fresh and inviter["id"] != u["id"] and (inviter["allowed"] or inviter["is_owner"]):
            q("UPDATE users SET ref_by=?, allowed=1, free_left=free_left+1 WHERE id=?", (inviter["id"], u["id"]))
            ev(u["id"], "ref_join", str(inviter["id"]))
            u = q("SELECT * FROM users WHERE tg_id=?", (tg_user["id"],), one=True)
    if code.startswith("inv_") and not (u["is_owner"] or u["allowed"]):     # личная ссылка-приглашение, одноразовая
        inv = q("SELECT * FROM invites WHERE code=? AND used_by IS NULL", (code[4:],), one=True)
        if inv:
            q("UPDATE invites SET used_by=?, used_at=? WHERE code=?", (tg_user["id"], time.time(), inv["code"]))
            q("UPDATE users SET allowed=1 WHERE tg_id=?", (tg_user["id"],))
            u = q("SELECT * FROM users WHERE tg_id=?", (tg_user["id"],), one=True)
        else:
            bot.send_message(tg_user["id"], "Эта ссылка уже использована или неверная. Попроси новую.")
            return
    if not (u["is_owner"] or u["allowed"]):
        bot.send_message(tg_user["id"], "Доступ пока закрыт. Если у тебя есть ссылка-приглашение, открой её.")
        return
    owner = " У тебя доступ «Основатель» — всё бесплатно." if u["is_owner"] else ""
    bot.send_message(tg_user["id"], "Привет! Здесь эдиты на твои треки: грузишь трек — получаешь готовые видео." + owner,
                     with_app_button=True)


def _on_command(tg_user: dict, text: str):
    """Команды владельца: /invite, /grant <id>, /revoke <id>, /users."""
    if not _is_owner_tg(tg_user["id"]):
        return
    me_id = tg_user["id"]
    cmd, _, arg = text.partition(" ")
    cmd, arg = cmd.split("@")[0].lower(), arg.strip()
    if cmd == "/invite":
        code = uuid.uuid4().hex[:10]
        q("INSERT INTO invites(code, created) VALUES(?,?)", (code, time.time()))
        bot.send_message(me_id, f"Одноразовая ссылка: https://t.me/{bot.username()}?start=inv_{code}\nПерешли человеку. После первого входа ссылка сгорит, доступ останется.")
    elif cmd in ("/grant", "/revoke") and arg:
        who = arg.split()[0]
        if who.lstrip("-").isdigit():
            row = q("SELECT * FROM users WHERE tg_id=?", (int(who),), one=True)
            un, tid = None, int(who)
        else:
            un = who.lstrip("@").lower()
            row = q("SELECT * FROM users WHERE username=?", (un,), one=True)
            tid = row["tg_id"] if row else None
        label = ("@" + un) if un else who
        if cmd == "/grant":
            if row:
                q("UPDATE users SET allowed=1 WHERE tg_id=?", (row["tg_id"],))
                bot.send_message(me_id, f"Доступ выдан: {label}")
                bot.send_message(row["tg_id"], "Тебе открыли доступ. Жми /start, чтобы войти.")
            elif un:      # человек ещё не писал боту: доступ сработает сам, когда он зайдёт с этим ником
                q("INSERT OR REPLACE INTO pending(username, created) VALUES(?,?)", (un, time.time()))
                bot.send_message(me_id, f"{label} ещё не заходил. Как только откроет бота или аппку с этим ником, доступ включится сам. Скажи ему написать боту /start.")
            else:
                q("INSERT INTO users(tg_id,name,is_owner,free_left,created,allowed) VALUES(?,?,?,?,?,1)", (tid, "Гость", 0, FREE_EDITS, time.time()))
                bot.send_message(me_id, f"Доступ выдан: {label}")
                bot.send_message(tid, "Тебе открыли доступ. Жми /start, чтобы войти.")
        else:
            if un:
                q("DELETE FROM pending WHERE username=?", (un,))
            if row:
                q("UPDATE users SET allowed=0 WHERE tg_id=? AND is_owner=0", (row["tg_id"],))
            bot.send_message(me_id, f"Доступ закрыт: {label}" if (row or un) else f"Не нашёл {label}")
    elif cmd == "/pro" and arg:        # /stats — метрика, /refs — приглашения, /pro @ник [дней] — безлимит на срок (по умолчанию 30 дней), до 20 роликов в сутки
        parts = arg.split()
        who = parts[0]; days = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 30
        days = max(1, min(days, 365))
        if who.lstrip("-").isdigit():
            row = q("SELECT * FROM users WHERE tg_id=?", (int(who),), one=True); un = None
        else:
            un = who.lstrip("@").lower(); row = q("SELECT * FROM users WHERE username=?", (un,), one=True)
        label = ("@" + un) if un else who
        if row:
            base = max(time.time(), row["plan_until"] or 0)               # продление идёт от конца текущего срока
            until = base + days * 86400
            q("UPDATE users SET allowed=1, plan_until=? WHERE tg_id=?", (until, row["tg_id"]))
            when = datetime.datetime.fromtimestamp(until).strftime("%d.%m.%Y")
            bot.send_message(me_id, f"Безлимит для {label} до {when} (до {PRO_DAILY} роликов в день)")
            bot.send_message(row["tg_id"], f"Тебе открыт безлимитный доступ до {when}: до {PRO_DAILY} роликов в день. Жми /start.")
        elif un:
            q("INSERT OR REPLACE INTO pending(username, created, plan_days) VALUES(?,?,?)", (un, time.time(), days))
            bot.send_message(me_id, f"{label} ещё не заходил. Безлимит на {days} дн. включится сам, когда он откроет бота или аппку с этим ником.")
        else:
            bot.send_message(me_id, f"Не нашёл {label}. Укажи @ник")
    elif cmd == "/rank" and arg:        # /rank @ник ключ  — выдать ранг (artist, author, star, producer) или newbie, чтобы снять
        parts = arg.split()
        who = parts[0]; key = parts[1].lower() if len(parts) > 1 else ""
        if key not in ranks.KEYS or key == "founder":
            bot.send_message(me_id, "Ранги: newbie, artist, author, star, producer. Пример: /rank @ник star")
        else:
            if who.lstrip("-").isdigit():
                row = q("SELECT * FROM users WHERE tg_id=?", (int(who),), one=True)
            else:
                row = q("SELECT * FROM users WHERE username=?", (who.lstrip("@").lower(),), one=True)
            if not row:
                bot.send_message(me_id, f"Не нашёл {who}")
            else:
                q("UPDATE users SET rank_paid=? WHERE id=?", (None if key == "newbie" else key, row["id"]))
                q("INSERT INTO rank_log(ts,user_id,old,new,why) VALUES(?,?,?,?,?)", (time.time(), row["id"], row["rank_paid"] or "", key, "вручную"))
                bot.send_message(me_id, f"{row['name']}: выдан ранг {ranks.NAMES[key]}")
                if key != "newbie":
                    bot.send_message(row["tg_id"], f"Тебе выдан ранг {ranks.NAMES[key]}. Открой профиль.")
    elif cmd == "/credit" and arg:      # /credit @ник 10 — вручную добавить эдитов на баланс (минус — списать)
        parts = arg.split()
        who = parts[0]
        try:
            n = int(parts[1])
        except (IndexError, ValueError):
            bot.send_message(me_id, "Пример: /credit @ник 10")
            return
        row = q("SELECT * FROM users WHERE tg_id=?", (int(who),), one=True) if who.lstrip("-").isdigit() else q("SELECT * FROM users WHERE username=?", (who.lstrip("@").lower(),), one=True)
        if not row:
            bot.send_message(me_id, f"Не нашёл {who}")
        else:
            billing.credit(q, row["id"], n)
            bot.send_message(me_id, f"{row['name']}: баланс {billing.ed(billing.balance(q, row['id']))}")
            if n > 0:
                bot.send_message(row["tg_id"], f"Тебе начислено {billing.ed(n)}. Баланс: {billing.balance(q, row['id'])}.")
    elif cmd == "/promo":        # /promo artist 10 [сколько_раз] [заметка] — код для участника МьюзАп
        parts = arg.split()
        try:
            rk, cr = parts[0].lower(), int(parts[1])
            uses = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 1
            note = " ".join(parts[3:] if len(parts) > 2 and parts[2].isdigit() else parts[2:])
            code = billing.promo_create(q, rk, cr, uses, note)
            bot.send_message(me_id, f"Код: {code}\nДаёт ранг {ranks.NAMES[rk]} и {billing.ed(cr)}, использований: {uses}.\nУчастник вводит его в профиле, в поле «Промокод».")
        except Exception:
            bot.send_message(me_id, "Пример: /promo artist 10 — код на ранг Артист и 10 эдитов. Для МьюзАп: artist 10, author 30, star 100. Третьим числом можно задать число использований.")
    elif cmd == "/money":        # деньги: оплаты за 30 дней
        since = time.time() - 30 * 86400
        rows = q("SELECT sku, COUNT(*) n, SUM(amount) s FROM payments WHERE status IN ('paid','partial') AND paid_at>=? GROUP BY sku", (since,))
        tot = sum(r["s"] or 0 for r in rows)
        bot.send_message(me_id, "Оплаты за 30 дней:\n" + ("\n".join(f"{r['sku']}: {r['n']} шт., {r['s']} ₽" for r in rows) or "пока нет") + f"\nИтого: {tot} ₽ · Founder осталось мест: {billing.founder_left(q)}")
    elif cmd == "/stats":        # метрика: воронка за 7 дней
        since = time.time() - 7 * 86400
        rows = q("SELECT name, COUNT(*) n, COUNT(DISTINCT user_id) u FROM events WHERE ts>=? GROUP BY name ORDER BY n DESC", (since,))
        tot = q("SELECT COUNT(*) c FROM users", one=True)["c"]
        done = q("SELECT COUNT(*) c FROM edits WHERE status='done' AND created>=?", (since,), one=True)["c"]
        err = q("SELECT COUNT(*) c FROM edits WHERE status='error' AND created>=?", (since,), one=True)["c"]
        txt = f"За 7 дней\nПользователей всего: {tot}\nГотовых роликов: {done}, ошибок: {err}\n\n" + "\n".join(f"{r['name']}: {r['n']} ({r['u']} чел.)" for r in rows)
        bot.send_message(me_id, txt[:3800])
    elif cmd == "/refs":         # кто кого пригласил
        rows = q("SELECT a.name an, a.username au, b.name bn, b.ref_done d FROM users b JOIN users a ON a.id=b.ref_by ORDER BY b.created DESC LIMIT 40")
        bot.send_message(me_id, "\n".join(f"{'✅' if r['d'] else '…'} {r['bn']} ← {r['an']}" + (f" (@{r['au']})" if r["au"] else "") for r in rows) or "Приглашений пока нет")
    elif cmd == "/users":
        rows = q("SELECT tg_id,name,username,is_owner,allowed,plan_until FROM users ORDER BY created")
        bot.send_message(me_id, "\n".join(f"{'👑' if r['is_owner'] else ('⭐' if is_pro(r) else ('✅' if r['allowed'] else '⛔'))} {r['name']} · " + (("@" + r["username"]) if r["username"] else str(r["tg_id"])) for r in rows) or "Пока никого")
    else:
        bot.send_message(me_id, "Команды: /invite — личная ссылка, /grant @ник — выдать доступ, /revoke @ник — закрыть, /pro @ник [дней] — безлимит на 30 дней (до 20 роликов в день), /users — список, /rank @ник producer — выдать ранг, /credit @ник 10 — начислить эдиты, /promo artist 10 — промокод, /money — оплаты (вместо @ника можно ID)")


if bot:
    bot.on_start = _on_start
    bot.on_command = _on_command


def current_user(x_init_data: str = Header(default=""), x_dev_user: str = Header(default="")) -> sqlite3.Row:
    if DEV and x_dev_user:
        return upsert_user({"id": int(x_dev_user), "first_name": "Dev"})
    if not bot:
        raise HTTPException(401, "бот не настроен")
    tg = bot.verify_init_data(x_init_data)
    if not tg:
        raise HTTPException(401, "открой аппку из Telegram")
    u = upsert_user(tg)
    if not (u["is_owner"] or u["allowed"]):
        raise HTTPException(403, "Доступ закрыт")
    return u


# ---------------- API ----------------
app = FastAPI(title="LUDUS EDITS")
# вход по подписи Telegram в заголовке X-Init-Data, куки не используются — credentials не нужны
app.add_middleware(CORSMiddleware, allow_origins=CORS_ORIGINS, allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
                   allow_headers=["*"], max_age=86400)


def track_json(t: sqlite3.Row) -> dict:
    return {"id": t["id"], "title": t["title"], "artist": t["artist"] or "", "status": t["status"], "error": t["error"],
            "duration": t["duration"], "frag_start": t["frag_start"], "frag_end": t["frag_end"],
            "lines": json.loads(t["lines"]) if t["lines"] else [],
            "instrumental": bool(t["instrumental"]),
            "needs_tap": bool(t["lines"]) and any(l.get("fb") for l in json.loads(t["lines"])),
            "cover_url": f"api/tracks/{t['id']}/cover?v={int(Path(t['cover']).stat().st_mtime)}"
            if t["cover"] and Path(t["cover"]).exists() else None}


def edit_json(e: sqlite3.Row) -> dict:
    out = {"id": e["id"], "track_id": e["track_id"], "status": e["status"], "error": e["error"],
           "params": json.loads(e["params"]), "url": f"media/{e['id']}.mp4" if e["status"] == "done" else None,
           "created": e["created"]}
    if e["status"] in ("queued", "rendering"):
        # сколько заявок впереди и примерное ожидание: анимация обложки ~6 мин, обычный эдит ~3 мин
        ahead = q("SELECT params FROM edits WHERE status IN ('queued','rendering') AND created<? AND id!=?",
                  (e["created"], e["id"]))
        sec = sum(360 if '"kind": "cover"' in a["params"] else 180 for a in ahead)
        own = 360 if out["params"].get("kind") == "cover" else 180
        out["queue"] = {"ahead": len(ahead), "eta_min": max(1, round((sec + own) / 60))}
    return out


@app.get("/api/me")
def me(u=Depends(current_user)):
    return {"name": u["name"], "owner": bool(u["is_owner"]), "free_left": u["free_left"], "balance": u["free_left"], "pro_until": u["plan_until"] if is_pro(u) else None, "pro_daily": PRO_DAILY, "daily": bool(u["daily"]), "auto": auto_cfg(u),
            "rank": rank_json(u),
            "month_used": month_used(u), "month_cap": None if u["is_owner"] else MONTH_CAP,
            "ref": {"link": (f"https://t.me/{bot.username()}?start=ref_{ref_code_of(u)}" if bot else ""), **ref_stats(u), "need": REF_NEED},
            "queue": {"now": q("SELECT COUNT(*) c FROM edits WHERE status='rendering'", one=True)["c"], "waiting": q("SELECT COUNT(*) c FROM edits WHERE status='queued'", one=True)["c"]}}


def day_used(u) -> int:
    day0 = datetime.datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    return q("SELECT COUNT(*) c FROM edits WHERE user_id=? AND created>=? AND status!='error'", (u["id"], day0), one=True)["c"]


def day_cap_of(key: str, u) -> int | None:
    if key == "founder":
        return None
    if is_pro(u) and key not in ranks.UNLIMITED:
        return PRO_DAILY
    return ranks.DAY_CAP.get(key, ranks.DAY_CAP_DEFAULT)


def rank_json(u) -> dict:
    key, st = user_rank(u)
    cp = ranks.CAPS[key]
    caps = {k: cp[k] for k in ("anim", "fonts", "auto", "presets")}
    caps["no_wm"] = bool(cp["no_wm"] or st["bought"] > 0 or is_pro(u))
    return {"key": key, "name": ranks.NAMES[key], "caps": caps, "discount": ranks.DISCOUNT.get(key, 0),
            "unlimited": key in ranks.UNLIMITED or is_pro(u), "bought": st["bought"], "invited": st["invited"],
            "tracks": ranks.TRACKS.get(key), "progress": ranks.progress(key, st),
            "month_total": None if key == "founder" else ranks.MONTH_CAP.get(key, MONTH_CAP),
            "day_cap": day_cap_of(key, u), "day_used": day_used(u), "costs": billing.COST}


ANIM_WEIGHT = 2        # анимация и караоке считаются в месячном потолке за 2 ролика: рендер в 5-7 раз тяжелее эдита


def month_used(u) -> int:
    return q("SELECT COALESCE(SUM(CASE WHEN params LIKE '%\"kind\": \"cover\"%' THEN ? ELSE 1 END),0) c FROM edits "
             "WHERE user_id=? AND created>=? AND status!='error'", (ANIM_WEIGHT, u["id"], month_start()), one=True)["c"]


class EvIn(BaseModel):
    name: str
    meta: str = ""


@app.post("/api/ev")
def api_ev(body: EvIn, u=Depends(current_user)):
    if body.name in ("app_open", "start_go", "upload_open", "tap_open", "tap_start", "tap_done", "studio_open", "lip_open", "profile_open", "invite_copy"):
        ev(u["id"], body.name, body.meta)
    return {"ok": True}


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class PayIn(BaseModel):
    sku: str
    email: str


class PromoIn(BaseModel):
    code: str


@app.get("/api/shop")
def api_shop(u=Depends(current_user)):
    key, st = ("founder", {"bought": 0}) if u["is_owner"] else user_rank(u)
    return {**billing.shop(q, key), "rank": key, "balance": billing.balance(q, u["id"]), "bought": st["bought"],
            "pay_on": pay.configured(), "legal": {"offer": LEGAL_URL + "/oferta.html", "refund": LEGAL_URL + "/refund.html",
                                                  "privacy": LEGAL_URL + "/privacy.html", "contacts": LEGAL_URL + "/contacts.html"}}


@app.post("/api/pay")
def api_pay(body: PayIn, u=Depends(current_user)):
    if not pay.configured():
        raise HTTPException(503, "Оплата ещё не подключена")
    email = body.email.strip()[:120]
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Укажи email, на него придёт чек")
    if q("SELECT COUNT(*) c FROM payments WHERE user_id=? AND status='pending' AND created>=?", (u["id"], time.time() - 600), one=True)["c"] >= 5:
        raise HTTPException(429, "Слишком много попыток оплаты, подожди несколько минут")
    key = "founder" if u["is_owner"] else user_rank(u)[0]
    try:
        p = billing.new_payment(q, u["id"], body.sku, key, email)
    except ValueError as ex:
        raise HTTPException(400, str(ex))
    back = os.environ.get("YK_RETURN_URL") or (f"https://t.me/{bot.username()}" if bot else WEBAPP_URL or "https://t.me")
    try:
        yk = pay.create_payment(p["id"], p["amount"], p["title"], email, back)
        url = yk["confirmation"]["confirmation_url"]
    except Exception:
        log.exception("yookassa create")
        billing.cancel_payment(q, p["id"])
        raise HTTPException(502, "ЮKassa сейчас не отвечает, попробуй чуть позже")
    q("UPDATE payments SET yk_id=? WHERE id=?", (yk["id"], p["id"]))
    ev(u["id"], "pay_start", body.sku)
    return {"id": p["id"], "url": url, "amount": p["amount"]}


def _after_paid(res: dict):
    """платёж зачислен: сообщаем человеку и владельцу, пересчитываем ранг"""
    if not res.get("ok") or res.get("already"):
        return
    u = q("SELECT * FROM users WHERE id=?", (res["user_id"],), one=True)
    if not u:
        return
    ev(u["id"], "pay_done", res["sku"])
    p = billing.sku_info(res["sku"])
    if bot:
        txt = "Оплата прошла. Ты теперь Продюсер 👑 Открой профиль." if res["sku"] == "founder" else f"Оплата прошла: +{billing.ed(res['edits'])}. Баланс: {billing.balance(q, u['id'])}."
        try:
            bot.send_message(u["tg_id"], txt)
        except Exception:
            pass
    who = ("@" + u["username"]) if u["username"] else u["name"]
    _notify_owners(f"💰 {who}: {p['title']}")
    user_rank(u)


def _sync_payment(row) -> dict:
    """сверить платёж с ЮKassa (нельзя верить телефону или внешнему вызову на слово)"""
    if row["status"] != "pending" or not row["yk_id"] or not pay.configured():
        return {"status": row["status"]}
    yk = pay.get_payment(row["yk_id"])
    if (yk.get("metadata") or {}).get("pid") != row["id"]:
        return {"status": row["status"]}
    if yk.get("status") == "succeeded" and abs(float(yk["amount"]["value"]) - float(row["amount"])) < 0.5:
        _after_paid(billing.apply_paid(q, row["id"], yk["id"]))
        return {"status": "paid"}
    if yk.get("status") == "canceled":
        billing.cancel_payment(q, row["id"])
        return {"status": "canceled"}
    return {"status": "pending"}


@app.get("/api/pay/{pid}")
def api_pay_check(pid: str, u=Depends(current_user)):
    row = q("SELECT * FROM payments WHERE id=? AND user_id=?", (pid, u["id"]), one=True)
    if not row:
        raise HTTPException(404)
    out = _sync_payment(row)
    return {**out, "balance": billing.balance(q, u["id"])}


@app.post("/api/yk/hook")
def yk_hook(data: dict = Body(default={})):
    """Уведомления ЮKassa. Подписи у них нет, поэтому событие только подсказка: статус всегда перепроверяем запросом в ЮKassa."""
    kind = data.get("event", "")
    obj = data.get("object") or {}
    if not pay.configured() or not obj.get("id"):
        return {"ok": True}
    if kind in ("payment.succeeded", "payment.canceled"):
        row = q("SELECT * FROM payments WHERE yk_id=?", (obj["id"],), one=True)
        if row:
            _sync_payment(row)
    elif kind == "refund.succeeded":
        rf = pay.get_refund(obj["id"])
        row = q("SELECT * FROM payments WHERE yk_id=?", (rf.get("payment_id"),), one=True)
        if row and rf.get("status") == "succeeded":
            if q("SELECT 1 FROM events WHERE name='refund_done' AND meta=?", (rf["id"],), one=True):
                return {"ok": True}                    # этот возврат уже учтён
            ev(row["user_id"], "refund_done", rf["id"])
            r = billing.apply_refund(q, row["id"], float(rf["amount"]["value"]))
            who = q("SELECT * FROM users WHERE id=?", (row["user_id"],), one=True)
            _notify_owners(f"↩️ Возврат {rf['amount']['value']} ₽: {who['name'] if who else row['user_id']}")
            if who:
                user_rank(who)
    return {"ok": True}


@app.post("/api/promo")
def api_promo(body: PromoIn, u=Depends(current_user)):
    r = billing.promo_redeem(q, u["id"], body.code)
    if not r["ok"]:
        raise HTTPException(400, r["why"])
    ev(u["id"], "promo", body.code.strip().upper())
    user_rank(u)
    return {**r, "balance": billing.balance(q, u["id"]), "rank_name": ranks.NAMES[r["rank"]]}


@app.get("/api/refs")
def api_refs(u=Depends(current_user)):
    return {"link": (f"https://t.me/{bot.username()}?start=ref_{ref_code_of(u)}" if bot else ""), **ref_stats(u),
            "list": billing.invited_list(q, u["id"])}


AUTO_DEFAULT = {"on": False, "time": "10:00", "days": [0, 1, 2, 3, 4, 5, 6], "tracks": [], "style": "last"}


def auto_cfg(u) -> dict:
    try:
        c = {**AUTO_DEFAULT, **json.loads(u["auto"] or "{}")}
    except Exception:
        c = dict(AUTO_DEFAULT)
    if not (u["auto"]) and u["daily"]:        # старый «Ежедневный эдит» → авто-режим по умолчанию
        c["on"] = True
    return c


class AutoIn(BaseModel):
    on: bool = False
    time: str = "10:00"            # ЧЧ:ММ по Москве
    days: list[int] = [0, 1, 2, 3, 4, 5, 6]   # 0 = понедельник
    tracks: list[str] = []         # пусто = по кругу все готовые треки
    style: str = "last"            # "last" — как в последнем эдите, "random" — каждый раз по-разному


@app.post("/api/auto")
def set_auto(body: AutoIn, u=Depends(current_user)):
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", body.time):
        raise HTTPException(400, "время в формате ЧЧ:ММ")
    if body.on and not (u["is_owner"] or is_pro(u) or ranks.CAPS[user_rank(u)[0]]["auto"]):
        raise HTTPException(403, "Авто-режим открывается с ранга Звезда")
    days = sorted({d for d in body.days if 0 <= d <= 6}) or list(range(7))
    mine = {r["id"] for r in q("SELECT id FROM tracks WHERE user_id=?", (u["id"],))}
    cfg = {"on": body.on, "time": body.time, "days": days, "tracks": [t for t in body.tracks if t in mine][:3],
           "style": body.style if body.style in ("last", "random") else "last"}
    q("UPDATE users SET auto=?, daily=? WHERE id=?", (json.dumps(cfg), 1 if body.on else 0, u["id"]))
    return cfg


class DailyIn(BaseModel):
    on: bool


@app.post("/api/daily")
def set_daily(body: DailyIn, u=Depends(current_user)):
    q("UPDATE users SET daily=? WHERE id=?", (1 if body.on else 0, u["id"]))
    return {"daily": body.on}


@app.get("/api/footage")
def footage_list(u=Depends(current_user)):
    out = []
    for key, name in FOOTAGE_NAMES.items():
        n = len(render.list_footage(FOOTAGE / key)) if key != "mix" else len(render.list_footage(FOOTAGE))
        if n:
            out.append({"key": key, "name": name, "count": n})
    return out


_clip_idx = {"t": 0.0, "map": {}}


def clip_index() -> dict:
    """id клипа (sha1 относительного пути) -> Path. Кэш на 60 с, чтобы не обходить папку на каждый запрос."""
    if time.time() - _clip_idx["t"] > 60:
        import hashlib
        _clip_idx["map"] = {hashlib.sha1(str(c.relative_to(FOOTAGE)).encode()).hexdigest()[:12]: c
                            for c in render.list_footage(FOOTAGE)}
        _clip_idx["t"] = time.time()
    return _clip_idx["map"]


@app.get("/api/footage/{key}/clips")
def footage_clips(key: str, u=Depends(current_user)):
    folder = FOOTAGE if key == "mix" else FOOTAGE / key
    if key != "mix" and (key not in FOOTAGE_NAMES or not folder.is_dir()):
        raise HTTPException(404)
    inv = {v: k for k, v in clip_index().items()}
    return [{"id": inv[c], "name": c.stem[:40]} for c in render.list_footage(folder) if c in inv][:400]


@app.get("/api/footage/thumb/{cid}")
def footage_thumb(cid: str):
    src = clip_index().get(cid)
    if not src:
        raise HTTPException(404)
    th = DATA / "thumbs" / f"{cid}.jpg"
    if not th.exists():
        th.parent.mkdir(parents=True, exist_ok=True)
        tmp = th.with_suffix(".tmp.jpg")
        r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", "1", "-i", str(src), "-frames:v", "1",
                            "-vf", "scale=-2:320", "-q:v", "5", str(tmp)], capture_output=True, timeout=30)
        if r.returncode != 0 or not tmp.exists():
            raise HTTPException(404)
        tmp.replace(th)
    return FileResponse(th, headers={"Cache-Control": "max-age=604800"})


_pv_lock = threading.Lock()   # превью делаем по одному: 1 vCPU


@app.get("/api/footage/preview/{cid}.mp4")
def footage_preview(cid: str):
    """Короткая лёгкая версия кадра (6 с, 360x640, без звука) для просмотра в выборе кадров."""
    src = clip_index().get(cid)
    if not src:
        raise HTTPException(404)
    pv = DATA / "thumbs" / f"{cid}.mp4"
    if not pv.exists():
        pv.parent.mkdir(parents=True, exist_ok=True)
        with _pv_lock:
            if not pv.exists():
                tmp = pv.with_suffix(".tmp.mp4")
                r = subprocess.run(["nice", "-n", "15", "ffmpeg", "-v", "error", "-y", "-ss", "0.5", "-i", str(src), "-t", "4", "-an",
                                    "-vf", "scale=270:480:force_original_aspect_ratio=increase,crop=270:480,fps=20",
                                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "32", "-pix_fmt", "yuv420p",
                                    "-movflags", "+faststart", str(tmp)], capture_output=True, timeout=120)
                if r.returncode != 0 or not tmp.exists():
                    raise HTTPException(404)
                tmp.replace(pv)
    return FileResponse(pv, media_type="video/mp4", headers={"Cache-Control": "max-age=604800"})


def user_font(u_id: int, key: str):
    if not key.startswith("u:"):
        return None
    return q("SELECT * FROM fonts WHERE id=? AND user_id=?", (key[2:], u_id), one=True)


@app.get("/api/fonts")
def fonts(u=Depends(current_user)):
    out = [{"key": k, "name": v[2], "url": f"fonts/{k}.ttf", "own": False} for k, v in FONTS.items() if (FONTS_DIR / f"{k}.ttf").exists()]
    out += [{"key": "u:" + f["id"], "name": f["family"], "url": f"api/fonts/{f['id']}/file", "own": True}
            for f in q("SELECT * FROM fonts WHERE user_id=? ORDER BY created", (u["id"],))]
    return out


@app.post("/api/lip/save")
async def lip_save(video: UploadFile = File(...), u=Depends(current_user)):
    """Липсинг: ролик с субтитрами собран на телефоне, сервер только пересылает его в бот (ничего не кодирует)."""
    ext = (Path(video.filename or "v.mp4").suffix or ".mp4").lower()
    if ext not in (".mp4", ".webm", ".mov"):
        raise HTTPException(400, "нужен mp4 или webm")
    tmp = DATA / "edits" / f"lip_{uuid.uuid4().hex}{ext}"
    size = 0
    with open(tmp, "wb") as f:
        while chunk := await video.read(1 << 20):
            size += len(chunk)
            if size > 120 * 1024 * 1024:
                f.close(); tmp.unlink(missing_ok=True)
                raise HTTPException(413, "ролик больше 120 МБ")
            f.write(chunk)
    try:
        if not bot:
            raise HTTPException(503, "бот не подключён")
        if ext == ".webm":
            bot.send_document(u["tg_id"], str(tmp), caption="Липсинг с субтитрами")
        else:
            bot.send_video(u["tg_id"], str(tmp), caption="Липсинг с субтитрами")
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True}


@app.post("/api/fonts")
async def upload_font(font: UploadFile = File(...), u=Depends(current_user)):
    if not u["is_owner"] and not is_pro(u) and not ranks.CAPS[user_rank(u)[0]]["fonts"]:
        raise HTTPException(403, "свои шрифты открываются с ранга Автор")
    ext = (Path(font.filename or "f.ttf").suffix or "").lower()
    if ext not in FONT_EXT:
        raise HTTPException(400, "нужен файл .ttf или .otf")
    data = await font.read(MAX_FONT + 1)
    if len(data) > MAX_FONT:
        raise HTTPException(413, "шрифт больше 8 МБ")
    try:
        import io
        from fontTools.ttLib import TTFont
        tt = TTFont(io.BytesIO(data))
        nm = tt["name"]
        family = (nm.getDebugName(16) or nm.getDebugName(1) or "").strip()
        has_cyr = any(0x0410 <= cp <= 0x044F for cp in tt.getBestCmap() or {})
    except Exception:
        raise HTTPException(400, "файл не похож на шрифт")
    if not family:
        raise HTTPException(400, "в шрифте нет названия")
    old = q("SELECT * FROM fonts WHERE user_id=? AND family=?", (u["id"], family), one=True)
    fid = old["id"] if old else uuid.uuid4().hex[:12]
    path = DATA / "fonts" / f"{fid}{ext}"
    path.write_bytes(data)
    if not old:
        q("INSERT INTO fonts(id,user_id,family,path,created) VALUES(?,?,?,?,?)", (fid, u["id"], family, str(path), time.time()))
    return {"key": "u:" + fid, "name": family, "url": f"api/fonts/{fid}/file", "own": True, "cyrillic": has_cyr}


@app.delete("/api/fonts/{fid}")
def delete_font(fid: str, u=Depends(current_user)):
    f = q("SELECT * FROM fonts WHERE id=? AND user_id=?", (fid, u["id"]), one=True)
    if not f:
        raise HTTPException(404)
    Path(f["path"]).unlink(missing_ok=True)
    q("DELETE FROM fonts WHERE id=?", (fid,))
    return {"ok": True}


@app.get("/api/fonts/{fid}/file")
def font_file(fid: str):
    f = q("SELECT path FROM fonts WHERE id=?", (fid,), one=True)
    if not f or not Path(f["path"]).exists():
        raise HTTPException(404)
    return FileResponse(f["path"], media_type="font/ttf", headers={"Cache-Control": "max-age=604800"})


@app.get("/fonts/{key}.ttf")
def bundled_font(key: str):
    if key not in FONTS:
        raise HTTPException(404)
    return FileResponse(FONTS_DIR / f"{key}.ttf", media_type="font/ttf", headers={"Cache-Control": "max-age=604800"})


@app.get("/api/tracks")
def tracks(u=Depends(current_user)):
    return [track_json(t) for t in q("SELECT * FROM tracks WHERE user_id=? ORDER BY created DESC", (u["id"],))]


async def save_cover(tid: str, cover: UploadFile) -> str:
    ext = (Path(cover.filename or "c.jpg").suffix or ".jpg").lower()
    if ext not in IMG_EXT and not (cover.content_type or "").startswith("image/"):
        raise HTTPException(400, "обложка должна быть картинкой")
    if ext not in IMG_EXT:
        ext = ".jpg"
    for old in (DATA / "covers").glob(f"{tid}.*"):
        old.unlink(missing_ok=True)
    path = DATA / "covers" / f"{tid}{ext}"
    data = await cover.read(MAX_COVER + 1)
    if len(data) > MAX_COVER:
        raise HTTPException(413, "обложка больше 15 МБ")
    path.write_bytes(data)
    return str(path)


def clean_title(t: str) -> str:
    """Имена файлов из скачиваний: «Ivan_Dorn_-_Sinimi_61450226» -> «Ivan Dorn - Sinimi»."""
    t = re.sub(r"[_]+", " ", t)
    t = re.sub(r"\s*[\[(]?\d{6,}[\])]?\s*$", "", t)
    return re.sub(r"\s+", " ", t).strip() or t


def guess_artist(audio: Path, title: str) -> tuple[str, str]:
    """Артист не указан: берём из тегов файла, иначе делим «Артист - Название» (так часто называют файлы)."""
    try:
        r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format_tags=artist,title", "-of", "json", str(audio)], capture_output=True, text=True, timeout=20)
        tags = {k.lower(): v for k, v in (json.loads(r.stdout or "{}").get("format", {}).get("tags") or {}).items()}
        if tags.get("artist"):
            return tags["artist"].strip(), title
    except Exception:
        pass
    m = re.match(r"^\s*(.{1,40}?)\s+[-–—]\s+(.+)$", title)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return "", title


def embedded_cover(audio: Path, tid: str) -> str | None:
    """Обложка, вшитая в mp3/m4a/flac (ID3 APIC) — та самая, что Telegram показывает у вышедших треков."""
    out = DATA / "covers" / f"{tid}.jpg"
    try:
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(audio), "-an", "-map", "0:v:0", "-frames:v", "1", "-vf", "scale='min(1600,iw)':-2", "-q:v", "3", str(out)],
                           capture_output=True, timeout=30)
        if r.returncode == 0 and out.exists() and out.stat().st_size > 2000:
            return str(out)
    except Exception:
        pass
    out.unlink(missing_ok=True)
    return None


def _upload_part(u, uid: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16,32}", uid or ""):
        raise HTTPException(400, "bad upload id")
    d = DATA / "uploads"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{u['id']}_{uid}.part"


@app.get("/api/uploads/{uid}")
def upload_state(uid: str, u=Depends(current_user)):
    part = _upload_part(u, uid)
    return {"size": part.stat().st_size if part.exists() else 0}


@app.post("/api/uploads/{uid}")
async def upload_chunk(uid: str, request: Request, offset: int = 0, u=Depends(current_user)):
    """Загрузка файла кусками: если связь оборвалась (свернули аппку), клиент спрашивает размер и дописывает с того же места."""
    part = _upload_part(u, uid)
    cur = part.stat().st_size if part.exists() else 0
    if offset != cur:
        return JSONResponse({"size": cur}, status_code=200 if offset < cur else 409)
    body = await request.body()
    if cur + len(body) > MAX_UPLOAD:
        part.unlink(missing_ok=True)
        raise HTTPException(413, "файл больше 80 МБ")
    with open(part, "ab") as f:
        f.write(body)
    return {"size": cur + len(body)}


@app.post("/api/tracks")
async def upload_track(audio: UploadFile | None = File(None), upload_id: str = Form(""), filename: str = Form(""),
                       title: str = Form(""), lyrics: str = Form(""),
                       instrumental: bool = Form(False), artist: str = Form(""),
                       cover: UploadFile | None = File(None), u=Depends(current_user)):
    if upload_id:
        again = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (upload_id[:12], u["id"]), one=True)
        if again:                            # повторная отправка той же загрузки (ответ потерялся) — отдаём уже созданный трек
            return track_json(again)
    src_name = filename or (audio.filename if audio else "") or "a.mp3"
    if not u["is_owner"]:
        own = [Path(r["audio"] or "").suffix.lower() for r in q("SELECT audio FROM tracks WHERE user_id=?", (u["id"],))]
        want_wav = Path(src_name).suffix.lower() in (".wav", ".wave")
        if want_wav and own.count(".wav") + own.count(".wave") >= MAX_WAV:
            raise HTTPException(409, f"Можно держать до {MAX_WAV} wav. Удали старый wav или загрузи mp3.")
        cap_mp3 = min(MAX_MP3, ranks.TRACKS.get(user_rank(u)[0]) or MAX_MP3)
        if not want_wav and len([x for x in own if x not in (".wav", ".wave")]) >= cap_mp3:
            raise HTTPException(409, f"На твоём ранге можно держать до {cap_mp3} треков. Удали ненужный или поднимись выше.")
    tid = upload_id[:12] if upload_id else uuid.uuid4().hex[:12]
    ext = (Path(src_name).suffix or ".mp3").lower()[:6]
    path = DATA / "tracks" / f"{tid}{ext}"
    if upload_id:
        part = _upload_part(u, upload_id)
        if not part.exists():
            raise HTTPException(400, "файл не дошёл — загрузи ещё раз")
        shutil.move(str(part), str(path))
    elif audio is not None:
        size = 0
        with open(path, "wb") as f:
            while chunk := await audio.read(1 << 20):
                size += len(chunk)
                if size > MAX_UPLOAD:
                    f.close()
                    path.unlink(missing_ok=True)
                    raise HTTPException(413, "файл больше 80 МБ")
                f.write(chunk)
    else:
        raise HTTPException(400, "нет файла")
    try:
        dur = render.probe_duration(path)
    except Exception:
        path.unlink(missing_ok=True)
        raise HTTPException(400, "не получилось прочитать аудио — пришли mp3, wav или m4a")
    if dur > MAX_TRACK_SEC:
        path.unlink(missing_ok=True)
        raise HTTPException(400, f"трек длиннее {MAX_TRACK_SEC // 60} минут — загрузи сам трек, не сет")
    if not instrumental:                     # песня со словами: только полный трек и полный текст (иначе строки не встанут на звук)
        if dur < 60:
            path.unlink(missing_ok=True)
            raise HTTPException(400, "загрузи трек целиком, не отрезок — фрагмент для эдита выберешь потом")
        if len(lyrics.split()) < 8:
            path.unlink(missing_ok=True)
            raise HTTPException(400, "вставь текст песни целиком — он обязателен")
    title = clean_title(title.strip() or Path(src_name or "Трек").stem)
    artist = artist.strip()
    if not artist:
        artist, title = await asyncio.to_thread(guess_artist, path, title)
    q("INSERT INTO tracks(id,user_id,title,artist,audio,lyrics,status,duration,created) VALUES(?,?,?,?,?,?,?,?,?)",
      (tid, u["id"], title[:80], artist[:60], str(path), lyrics.strip(), "queued", dur, time.time()))
    if instrumental:
        q("UPDATE tracks SET instrumental=1, lyrics='' WHERE id=?", (tid,))
    if cover is not None and cover.filename:
        q("UPDATE tracks SET cover=? WHERE id=?", (await save_cover(tid, cover), tid))
    else:                                    # обложку не выбрали — берём ту, что вшита в файл трека (если трек уже на площадках, она там есть)
        emb = await asyncio.to_thread(embedded_cover, path, tid)
        if emb:
            q("UPDATE tracks SET cover=? WHERE id=?", (emb, tid))
    wake.set()
    return track_json(q("SELECT * FROM tracks WHERE id=?", (tid,), one=True))


@app.get("/api/tracks/{tid}")
def track(tid: str, u=Depends(current_user)):
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (tid, u["id"]), one=True)
    if not t:
        raise HTTPException(404)
    return track_json(t)


@app.post("/api/tracks/{tid}/cover")
async def upload_cover(tid: str, cover: UploadFile = File(...), u=Depends(current_user)):
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (tid, u["id"]), one=True)
    if not t:
        raise HTTPException(404)
    q("UPDATE tracks SET cover=? WHERE id=?", (await save_cover(tid, cover), tid))
    return track_json(q("SELECT * FROM tracks WHERE id=?", (tid,), one=True))


@app.get("/api/tracks/{tid}/cover")
def track_cover(tid: str, s: int = 0):
    t = q("SELECT cover FROM tracks WHERE id=?", (tid,), one=True)
    if not t or not t["cover"] or not Path(t["cover"]).exists():
        raise HTTPException(404)
    if s:
        th = Path(t["cover"]).with_suffix(".s.jpg")
        if not th.exists() or th.stat().st_mtime < Path(t["cover"]).stat().st_mtime:
            from PIL import Image
            im = Image.open(t["cover"]).convert("RGB")
            w, h = im.size; k = min(w, h)
            im = im.crop(((w - k) // 2, (h - k) // 2, (w + k) // 2, (h + k) // 2)).resize((160, 160))
            im.save(th, "JPEG", quality=70)
        return FileResponse(th, headers={"Cache-Control": "max-age=86400"})
    return FileResponse(t["cover"], headers={"Cache-Control": "max-age=86400"})


@app.get("/api/tracks/{tid}/peaks")
def track_peaks(tid: str, n: int = 240, u=Depends(current_user)):
    """Волна трека для выбора фрагмента: n значений 0..1 (кэшируется рядом с треком)."""
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (tid, u["id"]), one=True)
    if not t:
        raise HTTPException(404)
    n = max(50, min(600, n))
    cache = Path(t["audio"]).with_suffix(f".peaks{n}.json")
    if cache.exists():
        return json.loads(cache.read_text())
    import array
    import subprocess
    pr = subprocess.run(["ffmpeg", "-v", "error", "-i", t["audio"], "-ac", "1", "-ar", "4000", "-f", "s16le", "-"],
                        capture_output=True)
    raw = pr.stdout
    if not raw:
        log.warning("peaks: ffmpeg вернул пусто для %s: %s", tid, pr.stderr[-300:])
        raise HTTPException(500, "не удалось прочитать звук трека")
    a = array.array("h"); a.frombytes(raw[: len(raw) // 2 * 2])
    step = max(1, len(a) // n)
    peaks = [max((abs(x) for x in a[i:i + step]), default=0) for i in range(0, step * n, step)]
    top = max(peaks) or 1
    out = {"duration": len(a) / 4000, "peaks": [round(p / top, 3) for p in peaks]}
    cache.write_text(json.dumps(out))
    return out


@app.delete("/api/tracks/{tid}")
def delete_track(tid: str, u=Depends(current_user)):
    """Удаляет трек, его обложку, кэш волны и все эдиты по нему (если не монтируются прямо сейчас)."""
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (tid, u["id"]), one=True)
    if not t:
        raise HTTPException(404)
    if t["status"] == "processing" or q("SELECT 1 FROM edits WHERE track_id=? AND status='rendering'", (tid,), one=True):
        raise HTTPException(409, "трек сейчас в работе — удалить можно после монтажа")
    for e in q("SELECT video FROM edits WHERE track_id=?", (tid,)):
        if e["video"]:
            Path(e["video"]).unlink(missing_ok=True)
    audio = Path(t["audio"])
    for f in audio.parent.glob(audio.stem + "*"):
        f.unlink(missing_ok=True)
    if t["cover"]:
        Path(t["cover"]).unlink(missing_ok=True)
    q("DELETE FROM edits WHERE track_id=?", (tid,))
    q("DELETE FROM tracks WHERE id=?", (tid,))
    return {"ok": True}


@app.get("/api/tracks/{tid}/audio")
def track_audio(tid: str):
    t = q("SELECT * FROM tracks WHERE id=?", (tid,), one=True)
    if not t:
        raise HTTPException(404)
    return FileResponse(t["audio"])


class LinesIn(BaseModel):
    lines: list[dict]
    frag_start: float | None = None
    frag_end: float | None = None


@app.put("/api/tracks/{tid}/lines")
def save_lines(tid: str, body: LinesIn, u=Depends(current_user)):
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (tid, u["id"]), one=True)
    if not t:
        raise HTTPException(404)
    clean = [{"text": str(l["text"])[:200], "start": float(l["start"]), "end": float(l["end"]),
              "chorus": bool(l.get("chorus"))} for l in body.lines]
    fs, fe = body.frag_start, body.frag_end
    if fs is not None and fe is not None:   # фрагмент 3–60 с в пределах трека
        dur = t["duration"] or fe
        fs = max(0.0, min(float(fs), dur - 3))
        fe = max(fs + 3, min(float(fe), dur, fs + 60))
    q("UPDATE tracks SET lines=?, frag_start=COALESCE(?,frag_start), frag_end=COALESCE(?,frag_end) WHERE id=?",
      (json.dumps(clean, ensure_ascii=False), fs, fe, tid))
    return track_json(q("SELECT * FROM tracks WHERE id=?", (tid,), one=True))


class EditIn(BaseModel):
    track_id: str
    mode: str = "line"
    bw: bool = False
    color: str = "FFFFFF"     # цвет текста эдита, hex RRGGBB
    anim: str = "blur"        # появление текста
    invert: bool = False      # инверсия цвета под текстом
    grade: str = ""           # "" / "cyan"
    case: str = ""            # "upper" / "lower" / "" — регистр текста эдита
    footage: str = "mix"
    clips: list[str] = []      # свой выбор кадров (id из /api/footage/{key}/clips); пусто — случайные из категории
    font: str = "inter"
    kind: str = "edit"        # edit — эдит на футажах, cover — анимация обложки
    caption: str = "ПРЕМЬЕРА"  # надпись (старый путь; новые клиенты шлют её же в fields)
    style: str = cover_styles.DEFAULT_STYLE    # стиль анимации обложки, см. engine/cover_styles.py
    format: str = cover_styles.DEFAULT_FORMAT  # формат видео: 9x16 / 16x9 / 1x1
    fields: dict = {}                          # поля стиля: caption, artist, title, date
    start: float | None = None                 # секунда трека, с которой играет ролик (None — отрывок трека, обычно припев)
    length: float | None = None                # длина ролика, сек


@app.post("/api/edits")
def make_edit(body: EditIn, u=Depends(current_user)):
    t = q("SELECT * FROM tracks WHERE id=? AND user_id=?", (body.track_id, u["id"]), one=True)
    if not t or t["status"] != "ready":
        raise HTTPException(400, "трек ещё не готов")
    if t["lines"] and any(l.get("fb") for l in json.loads(t["lines"])):
        raise HTTPException(400, "сначала расставь строки тапами: открой трек и нажми «Расставить строки тапами»")
    frag = None
    if body.start is not None:
        dur = float(t["duration"] or 0) or (t["frag_end"] or 30)
        fs0 = max(0.0, min(float(body.start), max(0.0, dur - 3)))
        ln0 = max(5.0, min(float(body.length or ((t["frag_end"] or 0) - (t["frag_start"] or 0)) or 28), 60.0))
        frag = [round(fs0, 2), round(min(dur, fs0 + ln0), 2)]
    cover_params = {}
    if body.kind == "cover":
        if not (t["cover"] and Path(t["cover"]).exists()):
            raise HTTPException(400, "сначала добавь обложку трека")
        err = cover_styles.check_request(body.style, body.format)      # до списания бесплатного эдита
        if err:
            raise HTTPException(400, err)
        raw = dict(body.fields or {})
        raw.setdefault("caption", body.caption)
        cover_params = {"style": body.style, "format": body.format,
                        "fields": cover_styles.clean_fields(body.style, raw, t["title"], t["artist"] or "")}
    if q("SELECT 1 FROM edits WHERE user_id=? AND status IN ('queued','rendering')", (u["id"],), one=True):     # пока монтируется один ролик, второй не принимаем — для всех, включая владельца
        raise HTTPException(429, "один ролик уже монтируется — дождись его, видео придёт в бот")
    rk, ust = ("founder", {"bought": 0}) if u["is_owner"] else user_rank(u)
    cat = "edit" if body.kind != "cover" else ("karaoke" if body.style == "premiere_karaoke" else "anim")
    cost = 0
    if not u["is_owner"]:
        cap_total = ranks.MONTH_CAP.get(rk, MONTH_CAP)
        if month_used(u) + (ANIM_WEIGHT if cat != "edit" else 1) > cap_total:
            raise HTTPException(429, f"в этом месяце лимит исчерпан: {cap_total} (анимация и караоке считаются за {ANIM_WEIGHT}). С первого числа счётчик обнулится")
        if q("SELECT COUNT(*) c FROM edits WHERE status IN ('queued','rendering')", one=True)["c"] >= QUEUE_MAX:
            raise HTTPException(503, "сейчас много заявок — попробуй через несколько минут")
        dcap = day_cap_of(rk, u)
        if dcap is not None and day_used(u) >= dcap:
            raise HTTPException(429, f"на сегодня лимит {dcap} роликов, завтра снова")
        if cat != "edit" and not (is_pro(u) or ranks.CAPS[rk]["anim"]):
            raise HTTPException(403, "анимации и караоке открываются с ранга Автор")
        cost = 0 if (is_pro(u) or rk in ranks.UNLIMITED) else billing.COST[cat]
        if cost and not billing.spend(q, u["id"], cost):
            have = billing.balance(q, u["id"])
            raise HTTPException(402, f"не хватает эдитов: нужно {cost}, на балансе {have}. Пополни баланс в разделе «Пакеты»")
    eid = uuid.uuid4().hex
    font = body.font if (body.font in FONTS or user_font(u["id"], body.font)) else "inter"
    params = {"mode": "line", "bw": body.bw, "anim": body.anim if body.anim in ("fade", "pop", "rise", "blur", "spread", "drop", "glitch", "slide", "type", "letters", "stretch", "wipe", "flash", "smooth", "pulse", "alarm", "zoomin", "wobble", "mix") else "blur",
              "invert": bool(body.invert), "grade": "cyan" if body.grade == "cyan" else "", "case": body.case if body.case in ("upper", "lower") else "",
              "color": body.color if re.fullmatch(r"[0-9A-Fa-f]{6}", body.color or "") else "FFFFFF",
              "footage": body.footage, "clips": [c for c in body.clips if c in clip_index()][:30], "font": font, "watermark": not (u["is_owner"] or is_pro(u) or ranks.CAPS[rk]["no_wm"] or ust["bought"] > 0), "cost": cost,
              "kind": "cover" if body.kind == "cover" else "edit", "caption": body.caption.strip().upper()[:24],
              **({"frag": frag} if frag else {}), **cover_params}
    q("INSERT INTO edits(id,user_id,track_id,params,status,created) VALUES(?,?,?,?,?,?)",
      (eid, u["id"], t["id"], json.dumps(params), "queued", time.time()))
    ev(u["id"], "edit_make", params.get("kind", "edit"))
    wake.set()
    return edit_json(q("SELECT * FROM edits WHERE id=?", (eid,), one=True))


@app.get("/api/cover/styles")
def cover_registry():
    """Форматы, стили и поля анимации обложки: аппка строит экран «Обложка» из этого ответа."""
    return cover_styles.public_registry()


@app.get("/api/edits")
def edits(u=Depends(current_user)):
    return [edit_json(e) for e in q("SELECT * FROM edits WHERE user_id=? ORDER BY created DESC LIMIT 30", (u["id"],))]


@app.get("/media/{eid}.mp4")
def media(eid: str):
    e = q("SELECT * FROM edits WHERE id=?", (eid,), one=True)
    if not e or not e["video"] or not Path(e["video"]).exists():
        raise HTTPException(404)
    return FileResponse(e["video"], media_type="video/mp4")


HOME_LOOP = DATA / "home-loop.mp4"
INTRO_LOOP = DATA / "intro-loop.mp4"


def range_video(path: Path, request: Request):
    """Беззвучный цикл целиком в память + Range (iOS без 206 видео не играет)."""
    from fastapi.responses import Response
    if not path.exists():
        raise HTTPException(404)
    data = path.read_bytes()
    n = len(data)
    h = {"Accept-Ranges": "bytes", "Cache-Control": "max-age=3600", "Content-Type": "video/mp4"}
    rng = request.headers.get("range", "")
    if rng.startswith("bytes="):
        try:
            s, _, e = rng[6:].partition("-")
            start = int(s) if s else max(0, n - int(e))
            end = min(int(e), n - 1) if (e and s) else n - 1
            if start > end or start >= n:
                return Response(status_code=416, headers={"Content-Range": f"bytes */{n}"})
            h["Content-Range"] = f"bytes {start}-{end}/{n}"
            return Response(data[start:end + 1], status_code=206, headers=h)
        except ValueError:
            pass
    return Response(data, headers=h)


@app.get("/api/home-loop.mp4")
def home_loop(request: Request):
    return range_video(HOME_LOOP, request)


@app.get("/api/intro-loop.mp4")
def intro_loop(request: Request):
    """Стартовый цикл первого экрана (собирает server/tools/make_intro_loop.py)."""
    return range_video(INTRO_LOOP, request)


@app.get("/api/health")
def health():
    return {"ok": True, "build": BUILD, "queue": q("SELECT COUNT(*) c FROM edits WHERE status IN ('queued','rendering')", one=True)["c"]}


# ---------------- фоновая очередь ----------------
wake = threading.Event()
QUEUE_MAX = 15          # больше заявок в очереди не берём
KEEP_VIDEO_DAYS = 3     # готовые видео уже в боте — файлы старше удаляем


def fail_edit(e: sqlite3.Row, msg: str):
    """Ошибка монтажа: помечаем заявку и возвращаем списанный бесплатный эдит."""
    q("UPDATE edits SET status='error', error=? WHERE id=?", (msg[:300], e["id"]))
    try:
        cost = int(json.loads(e["params"]).get("cost", 0))
    except Exception:
        cost = 0
    if cost:
        billing.credit(q, e["user_id"], cost)


def tg_of(user_id: int) -> int | None:
    r = q("SELECT tg_id FROM users WHERE id=?", (user_id,), one=True)
    return r["tg_id"] if r else None


def run_job(cmd: str, args: dict, timeout: int = 5400, nice: int = 15) -> dict:
    """Тяжёлая работа — в отдельном процессе с низким приоритетом: сервер аппки не тормозит."""
    import subprocess
    import sys
    try:
        p = subprocess.run(["nice", "-n", str(nice), sys.executable, "-m", "server.engine.job", cmd, json.dumps(args, ensure_ascii=False)],
                           cwd=str(ROOT), capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        log.warning("job %s: таймаут %s с", cmd, timeout)
        raise RuntimeError("не уложились по времени: сервер занят. Удали трек и загрузи его снова через несколько минут")
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()[-1:] or ["неизвестная ошибка"]
        log.warning("job %s failed: %s", cmd, (p.stderr or "")[-1500:])
        raise RuntimeError(tail[0][:200])
    return json.loads(p.stdout.strip().splitlines()[-1])


def loudest_fragment(audio: str, dur: float, length: float = 20.0) -> tuple[float, float]:
    """Для композиции без слов: самый громкий/насыщенный кусок (обычно кульминация), не с самого начала."""
    import array
    import subprocess
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", audio, "-ac", "1", "-ar", "4000", "-f", "s16le", "-"],
                         capture_output=True).stdout
    a = array.array("h"); a.frombytes(raw[: len(raw) // 2 * 2])
    sec = [sum(x * x for x in a[i:i + 4000]) / 4000 for i in range(0, len(a) - 4000, 4000)]
    length = min(length, max(3.0, dur - 1))
    n = int(length)
    if len(sec) <= n:
        return (0.0, round(min(dur, length), 2))
    best, best_i = -1.0, 0
    lo = int(len(sec) * 0.1)
    for i in range(lo, len(sec) - n):
        v = sum(sec[i:i + n])
        if v > best:
            best, best_i = v, i
    return (float(best_i), float(best_i + n))


def process_track(t: sqlite3.Row):
    q("UPDATE tracks SET status='processing' WHERE id=?", (t["id"],))
    dur = render.probe_duration(Path(t["audio"]))
    if t["instrumental"]:
        fs, fe = loudest_fragment(t["audio"], dur)
        q("UPDATE tracks SET lines='[]', frag_start=?, frag_end=?, duration=?, status='ready' WHERE id=?",
          (fs, fe, dur, t["id"]))
        chat = tg_of(t["user_id"])
        if bot and chat:
            bot.send_message(chat, f"«{t['title']}» готов: композиция без слов, выбрали самый яркий кусок "
                                   f"({fs:.0f}–{fe:.0f} с). Можно сдвинуть рамку и монтировать.", with_app_button=True)
        return
    lyr = [l.strip() for l in (t["lyrics"] or "").splitlines() if l.strip()]
    if lyr and not AUTO_ASR and not FAKE_ASR:
        # без распознавания: строки = текст артиста, времена-заглушки (fb), расставляются тапами в аппке
        lines = [{"text": x[:200], "start": round(i * 3.0, 2), "end": round(i * 3.0 + 2.5, 2), "chorus": False, "fb": True}
                 for i, x in enumerate(lyr)]
        chl = align.find_chorus_lyrics(lines)
        if chl:
            a, b, occ = chl
            n = b - a + 1
            for i, l in enumerate(lines):
                l["chorus"] = any(o <= i < o + n for o in occ)
        fs, fe = 0.0, min(dur, 28.0)
        q("UPDATE tracks SET lines=?, frag_start=?, frag_end=?, duration=?, status='ready' WHERE id=?",
          (json.dumps(lines, ensure_ascii=False), fs, fe, dur, t["id"]))
        chat = tg_of(t["user_id"])
        if bot and chat:
            bot.send_message(chat, f"«{t['title']}» загружен. Открой трек в аппке и расставь строки тапами: слушаешь и жмёшь, когда строка началась. Это минута, после этого можно монтировать.", with_app_button=True)
        return
    if FAKE_ASR:
        words, segs = align.fake_transcribe(t["lyrics"] or "ля ля ля", dur)
    else:
        r = run_job("transcribe", {"audio": t["audio"], "lyrics": t["lyrics"]}, nice=5)   # nice 15 голодал рядом с рендерами автопостинга и не укладывался в полчаса
        words = [align.Word(w, s, e) for w, s, e in r["words"]]
        segs = [tuple(x) for x in r["segs"]]
    lines = align.align_lines(lyr, words, dur) if lyr else align.lines_from_segments(segs)
    if not lines:
        raise RuntimeError("не удалось распознать текст — добавь текст вручную")
    chl = align.find_chorus_lyrics(lines) if lyr else None
    ch = align.find_chorus_words(words, dur)
    if chl:    # есть текст артиста: припев = повторяющийся блок строк текста, время берём из выровненных строк
        a, b, occ = chl
        n = b - a + 1
        for i, l in enumerate(lines):
            l["chorus"] = any(o <= i < o + n for o in occ)
        fs, fe = align.pick_fragment_from(lines, lines[a]["start"])
    elif ch:   # припев по словам — точнее, работает и без текста артиста
        align.mark_chorus_by_time(lines, *ch)
        fs, fe = align.pick_fragment_from(lines, ch[0])
    else:
        a, b = align.find_chorus(lines)
        for i, l in enumerate(lines):
            l["chorus"] = a <= i <= b
        fs, fe = align.pick_fragment(lines)
    q("UPDATE tracks SET lines=?, frag_start=?, frag_end=?, duration=?, status='ready' WHERE id=?",
      (json.dumps(lines, ensure_ascii=False), fs, fe, dur, t["id"]))
    chat = tg_of(t["user_id"])
    try:                                     # отчёт «что услышало распознавание и куда встали строки» — владельцу в личку, для разбора промахов
        if not FAKE_ASR and q("SELECT is_owner FROM users WHERE id=?", (t["user_id"],), one=True)["is_owner"] and bot and chat:
            rep = DATA / "asr" / f"{t['id']}.txt"
            rep.parent.mkdir(exist_ok=True)
            rep.write_text(
                f"{t['title']} · {dur:.0f} с · фрагмент {fs:.1f}-{fe:.1f}\n\nСТРОКИ:\n" +
                "\n".join(f'{l["start"]:7.1f} {l["end"]:7.1f} {"*" if l.get("chorus") else " "} {l["text"]}' for l in lines) +
                "\n\nЧТО СЛЫШИТ РАСПОЗНАВАНИЕ:\n" + " ".join(f"{w.text}[{w.start:.0f}]" for w in words), encoding="utf-8")
            bot.send_document(chat, str(rep), "Отчёт по выравниванию (для разбора)")
    except Exception as e:
        log.warning("asr report failed: %s", e)
    if bot and chat:
        guess = any(l.get("fb") for l in lines)
        bot.send_message(chat, (f"«{t['title']}»: слова на записи не поймались, времена примерные. В аппке открой трек и нажми «Расставить строки тапами», это минута."
                                if guess else f"«{t['title']}»: текст расставлен, припев найден ({fs:.0f}–{fe:.0f} с). Проверь строки в аппке и жми «Смонтировать»."), with_app_button=True)


def process_cover(e: sqlite3.Row, t: sqlite3.Row, p: dict):
    fkey = p.get("font", "inter")
    font_path = None                     # по умолчанию — широкий жирный Unbounded
    if fkey.startswith("u:"):
        uf = user_font(e["user_id"], fkey)
        font_path = uf["path"] if uf else None
    elif fkey in FONTS and fkey not in ("inter",):
        font_path = str(FONTS_DIR / f"{fkey}.ttf")
    out = DATA / "edits" / f"{e['id']}.mp4"
    t0 = time.time()
    style = p.get("style") or cover_styles.DEFAULT_STYLE                     # старые заявки без style — классика 9:16
    fmt = p.get("format") or cover_styles.DEFAULT_FORMAT
    fields = p.get("fields") or {"caption": p.get("caption") or "ПРЕМЬЕРА"}
    lines = []
    if cover_styles.STYLE_BY_ID.get(style, {}).get("needs_lines"):
        lines = [{"start": l["start"], "end": l["end"], "text": l["text"]} for l in json.loads(t["lines"]) if not l.get("guess")]
    run_job("cover", {"style": style, "format": fmt, "fields": fields, "lines": lines,
                      "cover": t["cover"], "audio": t["audio"], "out": str(out), "start": (p.get("frag") or [t["frag_start"], t["frag_end"]])[0],
                      "dur": (p.get("frag") or [t["frag_start"], t["frag_end"]])[1] - (p.get("frag") or [t["frag_start"], t["frag_end"]])[0], "font_path": font_path}, timeout=1200)
    q("UPDATE edits SET status='done', video=? WHERE id=?", (str(out), e["id"]))
    ev(e["user_id"], "edit_done", f"{time.time() - t0:.0f}s")
    try:
        check_referral(e["user_id"])
        ru = q("SELECT * FROM users WHERE id=?", (e["user_id"],), one=True)
        if ru:
            user_rank(ru)
    except Exception:
        log.exception("referral")
    chat = tg_of(e["user_id"])
    if bot and chat:
        bot.send_video(chat, str(out), caption=f"Анимация обложки «{t['title']}» · монтаж {time.time() - t0:.0f} с")


def process_edit(e: sqlite3.Row):
    q("UPDATE edits SET status='rendering' WHERE id=?", (e["id"],))
    t = q("SELECT * FROM tracks WHERE id=?", (e["track_id"],), one=True)
    p = json.loads(e["params"])
    if p.get("kind") == "cover":
        return process_cover(e, t, p)
    folder = FOOTAGE / p["footage"] if p["footage"] != "mix" else FOOTAGE
    clips = render.list_footage(folder) or render.list_footage(FOOTAGE)
    picked = [clip_index()[c] for c in (p.get("clips") or []) if c in clip_index()]
    if picked:      # выбранные идут первыми, остальные из библиотеки добивают хронометраж; ни один клип не повторяется
        clips = picked + [c for c in clips if c not in picked]
    if not clips:
        raise RuntimeError("в библиотеке нет футажей — положи видео в /opt/edits/footage/")
    lines = [render.Line(l["start"], l["end"], l["text"], l.get("wt")) for l in json.loads(t["lines"]) if not l.get("guess")]
    fs, fe = p.get("frag") or (t["frag_start"], t["frag_end"])
    frag = [l for l in lines if l.end > fs and l.start < fe]
    out = DATA / "edits" / f"{e['id']}.mp4"
    # шрифты для libass: комплект + шрифт артиста, если выбран
    fkey = p.get("font", "inter")
    family, scale = FONTS["inter"][0], 1.0
    tmp_fonts = tempfile.TemporaryDirectory()
    for k in FONTS:
        os.symlink(FONTS_DIR / f"{k}.ttf", Path(tmp_fonts.name) / f"{k}.ttf")
    if fkey in FONTS:
        family, scale = FONTS[fkey][0], FONTS[fkey][1]
    else:
        uf = user_font(e["user_id"], fkey)
        if uf and Path(uf["path"]).exists():
            os.symlink(uf["path"], Path(tmp_fonts.name) / ("user" + Path(uf["path"]).suffix))
            family = uf["family"]
    st = render.Style(mode=p["mode"], bw=p["bw"], color=p.get("color", "FFFFFF"), seed=random.randint(1, 10**9), font=family,
                      letter_case=p.get("case", ""), anim=p.get("anim", "blur"), invert=bool(p.get("invert")), grade=p.get("grade", ""), font_size=int(72 * 0.75 * scale), fonts_dir=tmp_fonts.name,
                      watermark="LUDUS EDITS" if p.get("watermark") else None)
    t0 = time.time()
    try:
        render.render_edit(render.EditJob(audio=Path(t["audio"]), lines=frag or lines, footage=clips, priority=picked, out=out,
                                          start=fs, duration=fe - fs, style=st))
    finally:
        tmp_fonts.cleanup()
    q("UPDATE edits SET status='done', video=? WHERE id=?", (str(out), e["id"]))
    chat = tg_of(e["user_id"])
    if bot and chat:
        bot.send_video(chat, str(out), caption=f"Эдит на «{t['title']}» · монтаж {time.time() - t0:.0f} с")


def worker():
    while True:
        wake.wait(5)
        wake.clear()
        while True:
            t = q("SELECT * FROM tracks WHERE status='queued' ORDER BY created LIMIT 1", one=True)
            if t:
                try:
                    process_track(t)
                except Exception as ex:
                    log.exception("track %s", t["id"])
                    q("UPDATE tracks SET status='error', error=? WHERE id=?", (str(ex)[:300], t["id"]))
                continue
            e = q("SELECT e.* FROM edits e JOIN users u ON u.id=e.user_id WHERE e.status='queued' ORDER BY (u.rank_paid='producer') DESC, e.created LIMIT 1", one=True)
            if e:
                try:
                    process_edit(e)
                except Exception as ex:
                    log.exception("edit %s", e["id"])
                    fail_edit(e, str(ex))
                continue
            break


def daily_tick():
    """Раз в сутки (после 10:00 МСК) ставим в очередь новый эдит тем, кто включил «Ежедневный эдит»."""
    from zoneinfo import ZoneInfo
    now = datetime.datetime.now(ZoneInfo("Europe/Moscow"))
    today = now.strftime("%Y-%m-%d")
    for u in q("SELECT * FROM users WHERE daily=1 AND (allowed=1 OR is_owner=1) AND (daily_last IS NULL OR daily_last!=?)", (today,)):
        cfg = auto_cfg(u)
        try:
            hh, mm = cfg["time"].split(":")
            start_min = int(hh) * 60 + int(mm) + (u["id"] * 7) % 45       # у каждого свой сдвиг до 45 минут, чтобы рендеры не вставали разом
        except Exception:
            start_min = 600
        if now.weekday() not in cfg["days"] or now.hour * 60 + now.minute < start_min:
            continue                                                    # не тот день или ещё рано
        if q("SELECT 1 FROM edits WHERE user_id=? AND status IN ('queued','rendering')", (u["id"],), one=True):
            continue                                                    # дождёмся, пока закончится текущий
        if not u["is_owner"] and not is_pro(u) and ranks.idx(user_rank(u)[0]) < ranks.idx("star"):
            q("UPDATE users SET daily_last=? WHERE id=?", (today, u["id"]))      # ежедневный эдит с ранга Звезда
            continue
        rk_auto = "founder" if u["is_owner"] else user_rank(u)[0]
        cost = 0 if (u["is_owner"] or is_pro(u) or rk_auto in ranks.UNLIMITED) else billing.COST["edit"]
        if not u["is_owner"] and month_used(u) >= ranks.MONTH_CAP.get(rk_auto, MONTH_CAP):
            q("UPDATE users SET daily_last=? WHERE id=?", (today, u["id"]))
            continue
        if cost and not billing.spend(q, u["id"], cost):                 # авто-режим не уходит в минус: нет эдитов — пауза
            q("UPDATE users SET daily_last=? WHERE id=?", (today, u["id"]))
            if bot and not q("SELECT 1 FROM events WHERE user_id=? AND name='auto_paused' AND ts>=?", (u["id"], time.time() - 6 * 86400), one=True):
                ev(u["id"], "auto_paused")
                try:
                    bot.send_message(u["tg_id"], "Авто-режим на паузе: на балансе нет эдитов. Пополни в разделе «Пакеты», и он поедет дальше.")
                except Exception:
                    pass
            continue
        # трек, на который эдитов меньше всего (чтобы по кругу шли разные), среди готовых
        sel = cfg["tracks"]
        marks = ",".join("?" * len(sel))
        t = q(f"""SELECT t.* FROM tracks t WHERE t.user_id=? AND t.status='ready' AND COALESCE(t.lines,'') NOT LIKE '%"fb": true%' {"AND t.id IN (" + marks + ")" if sel else ""}
                 ORDER BY (SELECT COUNT(*) FROM edits e WHERE e.track_id=t.id), t.created DESC LIMIT 1""", (u["id"], *sel), one=True)
        if not t:
            billing.credit(q, u["id"], cost)
            continue
        last = q("SELECT params FROM edits WHERE user_id=? AND status='done' AND params LIKE '%\"kind\": \"edit\"%' ORDER BY created DESC LIMIT 1", (u["id"],), one=True)
        lp = json.loads(last["params"]) if last else {}
        if cfg["style"] == "last" and lp:      # стиль берём из последнего эдита артиста, чтобы лента выглядела цельно
            params = {"mode": "line", **{k: lp[k] for k in ("bw", "footage", "font", "color", "case", "pos") if k in lp}}
            params.update({"watermark": False, "kind": "edit", "caption": "", "daily": True})
        else:
            params = {"mode": "line", "bw": random.random() < 0.2, "footage": "mix",
                      "font": lp.get("font") or "inter", "watermark": False, "kind": "edit", "caption": "", "daily": True}
        params["cost"] = cost
        q("INSERT INTO edits(id,user_id,track_id,params,status,created) VALUES(?,?,?,?,?,?)",
          (uuid.uuid4().hex, u["id"], t["id"], json.dumps(params), "queued", time.time()))
        q("UPDATE users SET daily_last=? WHERE id=?", (today, u["id"]))
        wake.set()
        log.info("ежедневный эдит: user %s, трек %s", u["id"], t["id"])


def cleanup_videos():
    cutoff = time.time() - KEEP_VIDEO_DAYS * 86400
    n = 0
    for p in (DATA / "edits").glob("*.mp4"):
        try:
            if p.stat().st_mtime < cutoff:
                p.unlink(); n += 1
        except OSError:
            pass
    if n:
        log.info("удалено старых видео: %d", n)


def housekeeping():
    last_clean = 0.0
    while True:
        try:
            daily_tick()
            if time.time() - last_clean > 3600:
                cleanup_videos(); last_clean = time.time()
        except Exception:
            log.exception("housekeeping")
        time.sleep(60)


@app.on_event("startup")
def _startup():
    # задачи, прерванные перезапуском, — обратно в очередь
    q("UPDATE tracks SET status='queued' WHERE status='processing'")
    # монтаж, прерванный перезапуском (например, не хватило памяти), не повторяем по кругу
    for e in q("SELECT * FROM edits WHERE status='rendering'"):
        fail_edit(e, "прервано — попробуй ещё раз")
    threading.Thread(target=worker, daemon=True, name="worker").start()
    threading.Thread(target=refresh_tgjs, daemon=True, name="tgjs").start()
    threading.Thread(target=housekeeping, daemon=True, name="housekeeping").start()
    if bot:
        bot.setup_menu_button()
        bot.start_polling()
    log.info("LUDUS EDITS started · dev=%s · fake_asr=%s · bot=%s", DEV, FAKE_ASR, bool(bot))


# скрипт Telegram Mini Apps отдаём со СВОЕГО адреса: telegram.org из России часто недоступен,
# и тогда страница висит на загрузке
TGJS = DATA / "telegram-web-app.js"
TGJS_URL = "https://telegram.org/js/telegram-web-app.js"


def refresh_tgjs():
    try:
        if TGJS.exists() and time.time() - TGJS.stat().st_mtime < 86400:
            return
        import httpx
        r = httpx.get(TGJS_URL, timeout=20, follow_redirects=True)
        if r.status_code == 200 and b"Telegram" in r.content and len(r.content) > 5000:
            tmp = TGJS.with_suffix(".tmp"); tmp.write_bytes(r.content); tmp.replace(TGJS)
            log.info("telegram-web-app.js обновлён (%d байт)", len(r.content))
    except Exception as e:
        log.warning("не скачал telegram-web-app.js: %s", e)


@app.get("/tg.js")
def tgjs():
    if TGJS.exists():
        return FileResponse(TGJS, media_type="application/javascript", headers={"Cache-Control": "max-age=86400"})
    return RedirectResponse(TGJS_URL)


# фронтенд: отдаём ТОЛЬКО index.html (никаких статик-папок — рядом лежат .env и база)
@app.get("/")
def index(request: Request):
    # Старые кнопки и меню в клиентах Telegram помнят адрес сервера, а с него большая страница из России обрывается
    # (вечная загрузка). Поэтому отправляем на GitHub Pages; кусок после # с подписью Telegram браузер переносит сам.
    # PAGES_REDIRECT=0 в .env — отключить; ?local=1 — открыть страницу с сервера для проверки.
    if WEBAPP_URL and os.environ.get("PAGES_REDIRECT", "1") != "0" and "local" not in request.query_params:
        target = urlsplit(WEBAPP_URL)
        if target.netloc and target.netloc != request.headers.get("host", ""):     # защита от петли
            qs = request.url.query
            return RedirectResponse(WEBAPP_URL + ((("&" if "?" in WEBAPP_URL else "?") + qs) if qs else ""),
                                    status_code=302, headers={"Cache-Control": "no-store"})
    return FileResponse(WEB / "index.html", media_type="text/html",
                        headers={"Cache-Control": "no-store, max-age=0", "Pragma": "no-cache"})
