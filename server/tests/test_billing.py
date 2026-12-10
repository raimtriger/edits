"""python3 -m server.tests.test_billing  (из корня репозитория)"""
import sqlite3, threading, time
from server import billing, ranks

db = sqlite3.connect(":memory:", check_same_thread=False); db.row_factory = sqlite3.Row
L = threading.Lock()
def q(sql, args=(), one=False):
    with L:
        cur = db.execute(sql, args); db.commit(); rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows

db.executescript("""CREATE TABLE users(id INTEGER PRIMARY KEY, tg_id INTEGER, name TEXT, username TEXT, is_owner INTEGER DEFAULT 0,
 free_left INTEGER, rank_earned TEXT, rank_paid TEXT, ref_by INTEGER, ref_done INTEGER DEFAULT 0, created REAL);
CREATE TABLE edits(id TEXT, user_id INTEGER, status TEXT);
CREATE TABLE rank_log(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, user_id INTEGER, old TEXT, new TEXT, why TEXT);""")
billing.init(q)

def user(i, bal=3, ref_by=None, done=0):
    q("INSERT INTO users(id,tg_id,name,free_left,ref_by,ref_done,created) VALUES(?,?,?,?,?,?,?)", (i, i, f"u{i}", bal, ref_by, done, time.time()))
def friends(inviter, n, start):
    for k in range(n): user(start + k, ref_by=inviter, done=1)
def rank(i):
    u = q("SELECT * FROM users WHERE id=?", (i,), one=True)
    return ranks.effective(u, ranks.stats(q, i), False)
def pay(i, sku):
    p = billing.new_payment(q, i, sku, rank(i), "a@b.ru"); return p, billing.apply_paid(q, p["id"])

# цены и скидки
assert billing.price_for("p100", "newbie") == (5990, 5990)
assert billing.price_for("p100", "artist") == (5990, 5391)
assert billing.price_for("p30", "author") == (2190, 1752)
assert billing.price_for("p100", "star") == (5990, 4193)
assert billing.price_for("founder", "star") == (49990, 49990)

# покупка без друга: баланс растёт, ранг нет
user(1)
p, r = pay(1, "p10"); assert r["ok"] and not r["already"]
assert billing.balance(q, 1) == 13 and rank(1) == "newbie"
assert billing.apply_paid(q, p["id"])["already"] and billing.balance(q, 1) == 13       # двойной вебхук не начисляет дважды
# друг без эдита не считается, с эдитом считается
user(2, ref_by=1, done=0); assert ranks.stats(q, 1)["invited"] == 0
q("UPDATE users SET ref_done=1 WHERE id=2")
out = billing.refresh(q, 1); assert out["reached"] == ["artist"] and out["bonus"] == [("artist", 5)]
assert billing.balance(q, 1) == 18 and rank(1) == "artist"
assert billing.refresh(q, 1)["bonus"] == []                                              # бонус один раз
# Автор: покупки 3000+ и 5 друзей
pay(1, "p30"); pay(1, "p30"); pay(1, "p30")                                              # 890 + 3*2190 = 7460, по прайсу
assert ranks.stats(q, 1)["bought"] == 7460
friends(1, 3, 10); assert billing.refresh(q, 1)["reached"] == []                         # друзей 4 из 5
friends(1, 1, 20); out = billing.refresh(q, 1)
assert out["reached"] == ["author"] and out["bonus"] == [("author", 10)] and rank(1) == "author"
# Звезда: 10000 и 20 друзей, + бонус; Продюсер сам не выдаётся
pay(1, "p100"); friends(1, 15, 100); out = billing.refresh(q, 1)
assert out["reached"] == ["star"] and out["bonus"] == [("star", 20)], out
assert not out["producer_ready"]
pay(1, "p100"); pay(1, "p100"); friends(1, 30, 200)
out = billing.refresh(q, 1)
assert out["producer_ready"] and rank(1) == "star"                                       # ждёт ручной проверки
# прыжок сразу: покупки и друзья на Звезду без промежуточных рангов — бонусы за все три
user(5, bal=0); pay(5, "p100"); pay(5, "p100")
friends(5, 20, 400)
assert ranks.stats(q, 5)["bought"] == 11980
out = billing.refresh(q, 5); assert out["reached"] == ["star"] and sorted(k for k, _ in out["bonus"]) == ["artist", "author", "star"]
assert billing.balance(q, 5) == 200 + 35
# списание
user(6, bal=3)
assert billing.spend(q, 6, 3) and not billing.spend(q, 6, 1) and billing.balance(q, 6) == 0
billing.credit(q, 6, 3); assert billing.balance(q, 6) == 3
# Founder: места и ранг, без эдитов на баланс
user(7, bal=3); p, r = pay(7, "founder"); assert rank(7) == "producer" and billing.balance(q, 7) == 3
assert billing.founder_left(q) == 29
for i in range(30, 60):
    user(i)
    if billing.founder_left(q) > 0: pay(i, "founder")
try: billing.new_payment(q, 8, "founder", "newbie", "x@y.ru"); raise SystemExit("места должны кончиться")
except ValueError: pass
# возврат: доля эдитов снимается не ниже нуля, Founder снимается
user(9, bal=0); p, _ = pay(9, "p10"); billing.spend(q, 9, 4); assert billing.balance(q, 9) == 6
billing.apply_refund(q, p["id"], 890); assert billing.balance(q, 9) == 0 and ranks.stats(q, 9)["bought"] == 0
fp = q("SELECT id FROM payments WHERE sku='founder' LIMIT 1", one=True)["id"]
uid = q("SELECT user_id FROM payments WHERE id=?", (fp,), one=True)["user_id"]
billing.apply_refund(q, fp, 49990); assert q("SELECT rank_paid FROM users WHERE id=?", (uid,), one=True)["rank_paid"] is None
# возврат после чужого статуса и повтор вебхука
assert billing.apply_paid(q, p["id"])["ok"] is False
# промокоды МьюзАп
user(1011, bal=0); c = billing.promo_create(q, "star", 100, uses=1)
r = billing.promo_redeem(q, 1011, c); assert r["ok"] and rank(1011) == "star" and billing.balance(q, 1011) == 100
assert not billing.promo_redeem(q, 1011, c)["ok"]
user(1012); assert billing.promo_redeem(q, 1012, c)["why"] == "Код уже использован"
assert billing.promo_redeem(q, 1012, "нет")["why"] == "Такого кода нет"
c2 = billing.promo_create(q, "artist", 10, uses=5); user(1013, bal=0); user(1014, bal=0)
billing.promo_redeem(q, 1013, c2); billing.promo_redeem(q, 1014, c2)
assert rank(1013) == "artist" and billing.balance(q, 1013) == 10
# промо не понижает ранг
c3 = billing.promo_create(q, "artist", 10); billing.promo_redeem(q, 1011, c3); assert rank(1011) == "star"
# магазин для интерфейса
s = billing.shop(q, "star"); assert [p["price"] for p in s["packs"]] == [623, 1533, 4193], s
print("OK, billing: все проверки прошли")
