"""Пакеты эдитов, баланс, скидки по рангам, бонусы, промокоды. Чистая логика на sqlite: без FastAPI, чтобы тестировать отдельно.

Баланс эдитов = users.free_left. Покупка пакета, бонус ранга и промокод его увеличивают, ролик списывает.
Продюсер и Основатель эдиты не тратят (только суточный/месячный потолок).
Все функции получают `q`: q(sql, args=(), one=False), как в main.py.
"""
import random
import threading
import time

from . import ranks

PACKS = {
    "p10":  {"edits": 10,  "price": 890,  "title": "Пакет 10 эдитов"},
    "p30":  {"edits": 30,  "price": 2190, "title": "Пакет 30 эдитов"},
    "p100": {"edits": 100, "price": 5990, "title": "Пакет 100 эдитов"},
}
FOUNDER = {"price": 49990, "seats": 30, "title": "Статус Продюсер (Founder)"}
COST = {"edit": 1, "anim": 1, "karaoke": 1}          # один ролик любого вида = 1 эдит

_lock = threading.Lock()


def ed(n: int) -> str:
    """1 эдит, 2 эдита, 5 эдитов"""
    m, k = abs(n) % 10, abs(n) % 100
    return f"{n} " + ("эдит" if m == 1 and k != 11 else "эдита" if 2 <= m <= 4 and not 12 <= k <= 14 else "эдитов")


def init(q):
    q("""CREATE TABLE IF NOT EXISTS payments(id TEXT PRIMARY KEY, user_id INTEGER, sku TEXT, list_price INTEGER, amount INTEGER,
         edits INTEGER, status TEXT, yk_id TEXT, email TEXT, created REAL, paid_at REAL, refunded INTEGER DEFAULT 0)""")
    q("CREATE INDEX IF NOT EXISTS pay_user ON payments(user_id, status)")
    q("CREATE TABLE IF NOT EXISTS rank_bonus(user_id INTEGER, rank TEXT, ts REAL, PRIMARY KEY(user_id, rank))")
    q("CREATE TABLE IF NOT EXISTS promos(code TEXT PRIMARY KEY, rank TEXT, credits INTEGER, uses_left INTEGER, note TEXT, created REAL)")
    q("CREATE TABLE IF NOT EXISTS promo_uses(code TEXT, user_id INTEGER, ts REAL, PRIMARY KEY(code, user_id))")


# ---------- цены ----------
def sku_info(sku: str) -> dict | None:
    if sku == "founder":
        return {"edits": 0, "price": FOUNDER["price"], "title": FOUNDER["title"]}
    return PACKS.get(sku)


def price_for(sku: str, rank_key: str) -> tuple[int, int]:
    """(цена по прайсу, к оплате). Скидка по рангу только на пакеты"""
    info = sku_info(sku)
    lp = info["price"]
    if sku == "founder":
        return lp, lp
    d = ranks.DISCOUNT.get(rank_key, 0)
    return lp, int(round(lp * (100 - d) / 100))


def founder_left(q) -> int:
    n = q("SELECT COUNT(*) c FROM payments WHERE sku='founder' AND status IN ('paid','partial')", one=True)["c"]
    return max(0, FOUNDER["seats"] - n)


def shop(q, rank_key: str) -> dict:
    out = []
    for sku, p in PACKS.items():
        lp, amount = price_for(sku, rank_key)
        out.append({"sku": sku, "title": p["title"], "edits": p["edits"], "list": lp, "price": amount,
                    "per": round(amount / p["edits"]), "discount": ranks.DISCOUNT.get(rank_key, 0)})
    return {"packs": out, "founder": {"price": FOUNDER["price"], "left": founder_left(q), "seats": FOUNDER["seats"]}, "cost": COST}


# ---------- баланс ----------
def balance(q, uid: int) -> int:
    r = q("SELECT free_left FROM users WHERE id=?", (uid,), one=True)
    return int(r["free_left"] or 0) if r else 0


def credit(q, uid: int, n: int):
    if n:
        q("UPDATE users SET free_left=COALESCE(free_left,0)+? WHERE id=?", (n, uid))


def spend(q, uid: int, n: int) -> bool:
    """списать n эдитов; False, если не хватает"""
    with _lock:
        if balance(q, uid) < n:
            return False
        q("UPDATE users SET free_left=free_left-? WHERE id=?", (n, uid))
        return True


# ---------- платежи ----------
def new_payment(q, uid: int, sku: str, rank_key: str, email: str) -> dict:
    info = sku_info(sku)
    if not info:
        raise ValueError("нет такого пакета")
    if sku == "founder" and founder_left(q) <= 0:
        raise ValueError("места Founder закончились")
    lp, amount = price_for(sku, rank_key)
    pid = "".join(random.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(16))
    q("INSERT INTO payments(id,user_id,sku,list_price,amount,edits,status,email,created) VALUES(?,?,?,?,?,?,?,?,?)",
      (pid, uid, sku, lp, amount, info["edits"], "pending", email, time.time()))
    return {"id": pid, "sku": sku, "list": lp, "amount": amount, "edits": info["edits"], "title": info["title"]}


def apply_paid(q, pid: str, yk_id: str | None = None) -> dict:
    """Платёж прошёл: начисляем пакет. Безопасно вызывать много раз (вебхук + проверка с телефона)."""
    with _lock:
        p = q("SELECT * FROM payments WHERE id=?", (pid,), one=True)
        if not p:
            return {"ok": False, "why": "нет платежа"}
        if p["status"] in ("paid", "partial"):
            return {"ok": True, "already": True, "user_id": p["user_id"], "sku": p["sku"], "edits": p["edits"]}
        if p["status"] == "refunded":
            return {"ok": False, "why": "возвращён"}
        q("UPDATE payments SET status='paid', paid_at=?, yk_id=COALESCE(?,yk_id) WHERE id=?", (time.time(), yk_id, pid))
        if p["sku"] == "founder":
            u = q("SELECT rank_paid FROM users WHERE id=?", (p["user_id"],), one=True)
            if ranks.idx(u["rank_paid"] or "newbie") < ranks.idx("producer"):
                q("UPDATE users SET rank_paid='producer' WHERE id=?", (p["user_id"],))
                q("INSERT INTO rank_log(ts,user_id,old,new,why) VALUES(?,?,?,?,?)", (time.time(), p["user_id"], u["rank_paid"] or "", "producer", "Founder"))
        else:
            credit(q, p["user_id"], p["edits"])
    return {"ok": True, "already": False, "user_id": p["user_id"], "sku": p["sku"], "edits": p["edits"]}


def cancel_payment(q, pid: str):
    q("UPDATE payments SET status='canceled' WHERE id=? AND status='pending'", (pid,))


def apply_refund(q, pid: str, refunded_rub: float) -> dict:
    """Возврат денег: списываем соответствующую долю эдитов из баланса (не ниже нуля), Founder снимаем при полном возврате."""
    with _lock:
        p = q("SELECT * FROM payments WHERE id=?", (pid,), one=True)
        if not p or p["status"] not in ("paid", "partial"):
            return {"ok": False}
        total_ref = min(float(p["amount"]), float(p["refunded"] or 0) + float(refunded_rub))
        full = total_ref >= float(p["amount"]) - 0.5
        if p["sku"] != "founder" and p["amount"]:
            take = int(round(p["edits"] * (total_ref - float(p["refunded"] or 0)) / p["amount"]))
            have = balance(q, p["user_id"])
            credit(q, p["user_id"], -min(take, have))
        q("UPDATE payments SET refunded=?, status=? WHERE id=?", (int(total_ref), "refunded" if full else "partial", pid))
        if full and p["sku"] == "founder":
            q("UPDATE users SET rank_paid=NULL WHERE id=? AND rank_paid='producer'", (p["user_id"],))
        q("UPDATE users SET rank_earned=NULL WHERE id=?", (p["user_id"],))        # ранг пересчитается по оставшимся покупкам
    return {"ok": True, "user_id": p["user_id"], "full": full}


# ---------- рост ранга и бонусы ----------
def refresh(q, uid: int) -> dict:
    """Пересчёт заработанного ранга. Возвращает новые ранги и выданные бонусы, чтобы бот мог поздравить."""
    with _lock:
        u = q("SELECT * FROM users WHERE id=?", (uid,), one=True)
        st = ranks.stats(q, uid)
        earned = ranks.earned_key(st)
        out = {"st": st, "reached": [], "bonus": [], "producer_ready": ranks.producer_ready(st)}
        if ranks.idx(earned) > ranks.idx(u["rank_earned"] or "newbie"):
            q("UPDATE users SET rank_earned=? WHERE id=?", (earned, uid))
            q("INSERT INTO rank_log(ts,user_id,old,new,why) VALUES(?,?,?,?,?)", (time.time(), uid, u["rank_earned"] or "newbie", earned, "рост"))
            out["reached"].append(earned)
        for k in ("artist", "author", "star"):
            if ranks.idx(k) <= ranks.idx(earned) and not q("SELECT 1 FROM rank_bonus WHERE user_id=? AND rank=?", (uid, k), one=True):
                q("INSERT INTO rank_bonus(user_id,rank,ts) VALUES(?,?,?)", (uid, k, time.time()))
                credit(q, uid, ranks.BONUS[k])
                out["bonus"].append((k, ranks.BONUS[k]))
        return out


# ---------- промокоды (МьюзАп и подарки) ----------
def promo_create(q, rank: str, credits: int, uses: int = 1, note: str = "", code: str | None = None) -> str:
    if rank not in ranks.KEYS or rank == "founder":
        raise ValueError("неизвестный ранг")
    code = (code or "MU-" + "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(6))).upper()
    q("INSERT INTO promos(code,rank,credits,uses_left,note,created) VALUES(?,?,?,?,?,?)", (code, rank, int(credits), int(uses), note[:80], time.time()))
    return code


def promo_redeem(q, uid: int, code: str) -> dict:
    code = (code or "").strip().upper()
    with _lock:
        p = q("SELECT * FROM promos WHERE code=?", (code,), one=True)
        if not p:
            return {"ok": False, "why": "Такого кода нет"}
        if q("SELECT 1 FROM promo_uses WHERE code=? AND user_id=?", (code, uid), one=True):
            return {"ok": False, "why": "Ты уже вводил этот код"}
        if p["uses_left"] <= 0:
            return {"ok": False, "why": "Код уже использован"}
        q("UPDATE promos SET uses_left=uses_left-1 WHERE code=?", (code,))
        q("INSERT INTO promo_uses(code,user_id,ts) VALUES(?,?,?)", (code, uid, time.time()))
        u = q("SELECT rank_paid FROM users WHERE id=?", (uid,), one=True)
        if ranks.idx(p["rank"]) > ranks.idx(u["rank_paid"] or "newbie"):
            q("UPDATE users SET rank_paid=? WHERE id=?", (p["rank"], uid))
            q("INSERT INTO rank_log(ts,user_id,old,new,why) VALUES(?,?,?,?,?)", (time.time(), uid, u["rank_paid"] or "", p["rank"], "промокод " + code))
        credit(q, uid, p["credits"])
    return {"ok": True, "rank": p["rank"], "credits": p["credits"]}


# ---------- друзья ----------
def invited_list(q, uid: int) -> list[dict]:
    rows = q("SELECT name, username, ref_done, created FROM users WHERE ref_by=? ORDER BY created DESC LIMIT 100", (uid,))
    return [{"name": r["name"], "username": r["username"] or "", "counted": bool(r["ref_done"])} for r in rows]
