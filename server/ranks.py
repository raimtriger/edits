"""Ранги LUDUS EDITS. Всё считает сервер: аппка ранг только показывает.

Ранг растёт от двух вещей сразу: сумма покупок пакетов (по прайсу, до скидки) и друзья, которые сделали
хотя бы один эдит. Продюсер по условиям — только после ручной проверки (/rank @ник producer) или покупка Founder.
Заработанный ранг не падает (кроме возврата денег: тогда пересчитываем).
Ранг даёт: скидку на пакеты, число треков, доступ к анимациям/караоке, свои шрифты, готовые стили, авто-режим.
Сами эдиты живут на балансе (users.free_left), а не в рангах.
"""

KEYS = ["newbie", "artist", "author", "star", "producer", "founder"]
NAMES = {"newbie": "Начинающий", "artist": "Артист", "author": "Автор", "star": "Звезда", "producer": "Продюсер", "founder": "Основатель"}

# порог: (покупки по прайсу, ₽; засчитанные друзья). Артист: любая покупка + один друг.
NEED = {"artist": (1, 1), "author": (3000, 5), "star": (10000, 20), "producer": (20000, 50)}
AUTO_TOP = "star"          # выше этого ранга сам рост не ведёт: Продюсера выдаёт владелец вручную

DISCOUNT = {"newbie": 0, "artist": 10, "author": 20, "star": 30, "producer": 30, "founder": 0}
BONUS = {"artist": 5, "author": 10, "star": 20}      # бесплатные эдиты при достижении ранга (один раз)

CAPS = {
    "newbie":   {"anim": False, "fonts": False, "auto": False, "presets": ["classic", "bw"], "no_wm": False},
    "artist":   {"anim": False, "fonts": False, "auto": False, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "author":   {"anim": True, "fonts": True, "auto": False, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "star":     {"anim": True, "fonts": True, "auto": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "producer": {"anim": True, "fonts": True, "auto": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
    "founder":  {"anim": True, "fonts": True, "auto": True, "presets": ["classic", "cyan", "invert", "bw"], "no_wm": True},
}
UNLIMITED = ("producer", "founder")                  # эдиты не списываются с баланса, только суточный и месячный потолок
DAY_CAP = {"producer": 10}                           # роликов в сутки; у остальных DAY_CAP_DEFAULT
DAY_CAP_DEFAULT = 5
MONTH_CAP = {"producer": 200}                        # потолок в месяц; у остальных 100 (main.MONTH_CAP), у основателя нет
TRACKS = {"newbie": 1, "artist": 3, "author": 7, "star": 10, "producer": 15, "founder": None}   # треков mp3; wav отдельно (5)


def idx(key: str) -> int:
    return KEYS.index(key) if key in KEYS else 0


def stats(q, uid: int) -> dict:
    bought = q("SELECT COALESCE(SUM(list_price),0) s FROM payments WHERE user_id=? AND sku!='founder' AND status IN ('paid','partial')", (uid,), one=True)["s"]
    inv = q("SELECT COUNT(*) c FROM users WHERE ref_by=? AND ref_done=1", (uid,), one=True)["c"]
    v = q("SELECT COUNT(*) c FROM edits WHERE user_id=? AND status='done'", (uid,), one=True)["c"]
    return {"bought": int(bought), "invited": inv, "videos": v}


def earned_key(st: dict) -> str:
    key = "newbie"
    for k in ("artist", "author", "star"):
        a, b = NEED[k]
        if st["bought"] >= a and st["invited"] >= b:
            key = k
    return key


def producer_ready(st: dict) -> bool:
    a, b = NEED["producer"]
    return st["bought"] >= a and st["invited"] >= b


def effective(u, st: dict, pro: bool) -> str:
    """итоговый ранг пользователя"""
    if u["is_owner"]:
        return "founder"
    best = max(idx(earned_key(st)), idx(u["rank_earned"] or "newbie"), idx(u["rank_paid"] or "newbie"))
    if pro:                      # безлимит от владельца (/pro): не ниже Звезды
        best = max(best, idx("star"))
    return KEYS[best]


def progress(key: str, st: dict) -> dict | None:
    """шкала до следующей ступени: покупки и друзья"""
    i = idx(key)
    if i >= idx("producer"):
        return None
    nk = KEYS[i + 1]
    a, b = NEED[nk]
    r = [min(1.0, st["bought"] / a), min(1.0, st["invited"] / b)]
    return {"next": nk, "next_name": NAMES[nk], "pct": round(sum(r) / 2 * 100),
            "bought": [min(st["bought"], a), a], "invited": [min(st["invited"], b), b], "manual": nk == "producer"}
