"""Ранги LUDUS EDITS. Всё считает сервер: аппка ранг только показывает.

Ранг = максимум из трёх: заработанный (ролики + друзья + активные дни, все сразу), купленный/выданный
вручную (users.rank_paid) и ранг владельца. Заработанный не падает.
"""
import time

KEYS = ["newbie", "artist", "author", "star", "producer", "founder"]
NAMES = {"newbie": "Начинающий", "artist": "Артист", "author": "Автор", "star": "Звезда", "producer": "Продюсер", "founder": "Основатель"}

# порог роста: ролики (готовые), приглашённые (засчитанные), активные дни. Все три сразу.
NEED = {"artist": (5, 1, 3), "author": (30, 5, 14), "star": (90, 20, 45), "producer": (200, 100, 100)}

# лимиты в месяц; None = без лимита по рангу. Начинающий живёт на free_left (3 + бонусы), без анимаций и караоке.
CAPS = {
    "newbie":   {"edits": None, "anim": 0, "karaoke": 0, "fonts": False, "presets": ["classic", "bw"], "no_wm": False},
    "artist":   {"edits": 10, "anim": 1, "karaoke": 1, "fonts": False, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "author":   {"edits": 30, "anim": 5, "karaoke": 5, "fonts": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "star":     {"edits": 90, "anim": 3, "karaoke": 3, "fonts": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "producer": {"edits": None, "anim": None, "karaoke": None, "fonts": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "founder":  {"edits": None, "anim": None, "karaoke": None, "fonts": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
}
MONTH_CAP = {"producer": 200}      # общий потолок роликов в месяц; у остальных (кроме основателя) 100, у основателя нет


def idx(key: str) -> int:
    return KEYS.index(key) if key in KEYS else 0


def stats(q, uid: int) -> dict:
    v = q("SELECT COUNT(*) c FROM edits WHERE user_id=? AND status='done'", (uid,), one=True)["c"]
    inv = q("SELECT COUNT(*) c FROM users WHERE ref_by=? AND ref_done=1", (uid,), one=True)["c"]
    days = q("""SELECT COUNT(*) c FROM (SELECT date(ts,'unixepoch','localtime') d FROM events WHERE user_id=?
                UNION SELECT date(created,'unixepoch','localtime') FROM edits WHERE user_id=?
                UNION SELECT date(created,'unixepoch','localtime') FROM tracks WHERE user_id=?)""", (uid, uid, uid), one=True)["c"]
    return {"videos": v, "invited": inv, "days": days}


def earned_key(st: dict) -> str:
    key = "newbie"
    for k in ("artist", "author", "star", "producer"):
        a, b, c = NEED[k]
        if st["videos"] >= a and st["invited"] >= b and st["days"] >= c:
            key = k
    return key


def effective(u, st: dict, pro: bool) -> str:
    """итоговый ранг пользователя"""
    if u["is_owner"]:
        return "founder"
    best = max(idx(earned_key(st)), idx(u["rank_earned"] or "newbie"), idx(u["rank_paid"] or "newbie"))
    if pro:                      # безлимит по /pro: не ниже Звезды
        best = max(best, idx("star"))
    return KEYS[best]


def progress(key: str, st: dict) -> dict | None:
    """шкала до следующей ступени. Дни и точные пороги прячем: наружу идут процент и два критерия"""
    i = idx(key)
    if i >= idx("producer"):
        return None
    nk = KEYS[i + 1]
    a, b, c = NEED[nk]
    r = [min(1.0, st["videos"] / a), min(1.0, st["invited"] / b), min(1.0, st["days"] / c)]
    return {"next": nk, "next_name": NAMES[nk], "pct": round(sum(r) / 3 * 100),
            "videos": [min(st["videos"], a), a], "invited": [min(st["invited"], b), b]}

TRACKS = {"newbie": 3, "artist": 5, "author": 10, "star": 20, "producer": 20, "founder": None}   # треков mp3; wav отдельно (5)
