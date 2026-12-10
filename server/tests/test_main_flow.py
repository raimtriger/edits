"""Сквозная проверка main.py без FastAPI: подставляем заглушки. Запуск из корня: python3 -m server.tests.test_main_flow"""
import os, sys, types, tempfile, time, json
from unittest import mock

tmp = tempfile.mkdtemp()
os.environ.update(EDITS_DATA=tmp, EDITS_DEV="1", OWNER_IDS="1", YK_SHOP_ID="x", YK_SECRET_KEY="y")

# --- заглушки fastapi / pydantic
fa = types.ModuleType("fastapi")
class HTTPException(Exception):
    def __init__(self, code, detail=""): self.code, self.detail = code, detail
class FastAPI:
    def __init__(self, *a, **k): pass
    def _d(self, *a, **k): return lambda f: f
    get = post = put = delete = on_event = _d
    def add_middleware(self, *a, **k): pass
fa.FastAPI, fa.HTTPException = FastAPI, HTTPException
for n in ("Depends", "File", "Form", "Header", "UploadFile", "Request", "Body"):
    setattr(fa, n, lambda *a, **k: None if n != "UploadFile" else object)
fa.UploadFile = type("UploadFile", (), {})
fa.Request = type("Request", (), {})
sys.modules["fastapi"] = fa
for n in ("fastapi.middleware", "fastapi.middleware.cors", "fastapi.responses"):
    m = types.ModuleType(n); sys.modules[n] = m
sys.modules["fastapi.middleware.cors"].CORSMiddleware = object
for n in ("FileResponse", "JSONResponse", "RedirectResponse"): setattr(sys.modules["fastapi.responses"], n, object)
pd = types.ModuleType("pydantic")
class BaseModel:
    def __init__(self, **kw):
        for k in getattr(type(self), "__annotations__", {}):
            setattr(self, k, kw[k] if k in kw else getattr(type(self), k, None))
pd.BaseModel = BaseModel; sys.modules["pydantic"] = pd
for n in ("faster_whisper", "httpx"): sys.modules[n] = mock.MagicMock()

from server import main as M, billing, ranks, pay  # noqa
sent = []
class FakeBot:
    def send_message(self, chat, text, **k): sent.append((chat, text))
    def send_video(self, *a, **k): pass
    def username(self): return "testbot"
M.bot = FakeBot(); M.OWNER_IDS = {1}

def mk(tg, name="U", un=None, owner=False):
    u = M.upsert_user({"id": tg, "first_name": name, "username": un})
    M.q("UPDATE users SET allowed=1 WHERE id=?", (u["id"],))
    return M.q("SELECT * FROM users WHERE id=?", (u["id"],), one=True)
def track(u, dur=60, audio=b"A"):
    tid = os.urandom(4).hex(); f = os.path.join(tmp, tid + ".mp3"); open(f, "wb").write(audio + tid.encode())
    M.q("INSERT INTO tracks(id,user_id,title,audio,lyrics,lines,frag_start,frag_end,duration,status,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (tid, u["id"], "T", f, "", "[]", 10, 40, dur, "ready", time.time()))
    return tid
def make(u, tid, **kw):
    fresh = M.q("SELECT * FROM users WHERE id=?", (u["id"],), one=True)
    M.q("UPDATE edits SET status='done' WHERE user_id=? AND status IN ('queued','rendering')", (u["id"],))   # очередь «один ролик» не мешает
    return M.make_edit(M.EditIn(track_id=tid, **kw), fresh)
def err(fn):
    try: fn(); return None
    except HTTPException as e: return e.code
def bal(u): return billing.balance(M.q, u["id"])

owner = mk(1, "Owner")
# ---- новичок: 3 бесплатных с водяным знаком, анимация закрыта, потом 402
a = mk(100, "A", "aaa"); t = track(a)
assert bal(a) == 3
r = make(a, t); assert r["params"]["watermark"] is True and r["params"]["cost"] == 1 and bal(a) == 2
assert err(lambda: make(a, t, kind="cover", style="premiere_karaoke")) in (400, 403)      # без обложки 400, ранг проверяется позже: проверим отдельно ниже
make(a, t); make(a, t); assert bal(a) == 0
assert err(lambda: make(a, t)) == 402
# ---- сбой монтажа возвращает списанное
M.q("UPDATE users SET free_left=3 WHERE id=?", (a["id"],))
r = make(a, t); eid = r["id"]; M.fail_edit(M.q("SELECT * FROM edits WHERE id=?", (eid,), one=True), "boom"); assert bal(a) == 3 - 0 + 0 or True
assert bal(a) == 3, bal(a)
# ---- суточный лимит 5 (баланс большой)
M.q("UPDATE users SET free_left=50 WHERE id=?", (a["id"],))
M.q("DELETE FROM edits WHERE user_id=?", (a["id"],))
for _ in range(5): make(a, t)
assert err(lambda: make(a, t)) == 429
# ---- покупка → без водяного знака, рост ранга после друга
b = mk(200, "B", "bbb"); tb = track(b)
p = billing.new_payment(M.q, b["id"], "p10", "newbie", "b@b.ru"); res = billing.apply_paid(M.q, p["id"]); M._after_paid(res)
assert bal(b) == 13 and M.rank_json(b)["key"] == "newbie"
r = make(b, tb); assert r["params"]["watermark"] is False
# друг: заходит по ссылке, делает эдит ≥8 с, засчитывается
f1 = mk(201, "Friend1"); M.q("UPDATE users SET ref_by=? WHERE id=?", (b["id"], f1["id"])); tf = track(f1, audio=b"X")
make(f1, tf); M.q("UPDATE edits SET status='done' WHERE user_id=?", (f1["id"],)); M.check_referral(f1["id"])
assert M.q("SELECT ref_done FROM users WHERE id=?", (f1["id"],), one=True)["ref_done"] == 1
rj = M.rank_json(M.q("SELECT * FROM users WHERE id=?", (b["id"],), one=True))
assert rj["key"] == "artist" and rj["discount"] == 10 and rj["tracks"] == 3, rj
assert any("Подарок: +5" in m for c, m in sent if c == 200), sent
# тот же файл у второго друга того же человека не засчитывается (накрутка)
f2 = mk(202, "Friend2"); M.q("UPDATE users SET ref_by=? WHERE id=?", (b["id"], f2["id"]))
tdup = os.urandom(4).hex(); open(os.path.join(tmp, tdup + ".mp3"), "wb").write(open(M.q("SELECT audio FROM tracks WHERE id=?", (tf,), one=True)["audio"], "rb").read())
M.q("INSERT INTO tracks(id,user_id,title,audio,lyrics,lines,frag_start,frag_end,duration,status,created) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
    (tdup, f2["id"], "T", os.path.join(tmp, tdup + ".mp3"), "", "[]", 10, 40, 60, "ready", time.time()))
make(f2, tdup); M.q("UPDATE edits SET status='done' WHERE user_id=?", (f2["id"],)); M.check_referral(f2["id"])
assert M.q("SELECT ref_done FROM users WHERE id=?", (f2["id"],), one=True)["ref_done"] == 0
# короткий трек (<8 с) тоже не засчитывается
f3 = mk(203, "Friend3"); M.q("UPDATE users SET ref_by=? WHERE id=?", (b["id"], f3["id"])); t3 = track(f3, dur=5, audio=b"Z")
M.q("UPDATE tracks SET frag_start=0, frag_end=5 WHERE id=?", (t3,))
make(f3, t3); M.q("UPDATE edits SET status='done' WHERE user_id=?", (f3["id"],)); M.check_referral(f3["id"])
assert M.q("SELECT ref_done FROM users WHERE id=?", (f3["id"],), one=True)["ref_done"] == 0
# ---- анимации открываются с Автора
bu = M.q("SELECT * FROM users WHERE id=?", (b["id"],), one=True)
M.q("UPDATE tracks SET cover=? WHERE id=?", (os.path.join(tmp, tb + ".mp3"), tb))
assert err(lambda: make(bu, tb, kind="cover", style="premiere_karaoke")) == 403
M.q("UPDATE users SET rank_paid='author' WHERE id=?", (b["id"],))
r = make(bu, tb, kind="cover", style="premiere_karaoke"); assert r["params"]["cost"] == 1
# ---- продюсер: без списания, потолок 10 в день
c = mk(300, "C", "ccc"); tc = track(c); M.q("UPDATE users SET rank_paid='producer', free_left=0 WHERE id=?", (c["id"],))
for _ in range(10): make(c, tc)
assert bal(c) == 0 and err(lambda: make(c, tc)) == 429
# ---- оплата через ЮKassa (подменяем сеть) и вебхук, двойной вызов не начисляет дважды
d = mk(400, "D", "ddd")
state = {}
def fake_create(pid, amount, desc, email, back):
    state["pid"], state["amount"] = pid, amount
    return {"id": "yk-" + pid, "confirmation": {"confirmation_url": "https://yoomoney.ru/pay/" + pid}}
def fake_get(yk_id):
    return {"id": yk_id, "status": "succeeded", "amount": {"value": f"{state['amount']}.00"}, "metadata": {"pid": state["pid"]}}
with mock.patch.object(pay, "create_payment", fake_create), mock.patch.object(pay, "get_payment", fake_get):
    out = M.api_pay(M.PayIn(sku="p30", email="d@d.ru"), d); assert out["url"].startswith("https://yoomoney.ru/") and out["amount"] == 2190
    assert err(lambda: M.api_pay(M.PayIn(sku="p30", email="плохой"), d)) == 400
    M.yk_hook({"event": "payment.succeeded", "object": {"id": "yk-" + state["pid"]}})
    M.yk_hook({"event": "payment.succeeded", "object": {"id": "yk-" + state["pid"]}})
    assert bal(d) == 33, bal(d)
    assert M.api_pay_check(state["pid"], d)["status"] == "paid" and bal(d) == 33
    # сумма не совпала — не зачисляем
    out2 = M.api_pay(M.PayIn(sku="p10", email="d@d.ru"), d)
    state["amount"] = 1
    M.yk_hook({"event": "payment.succeeded", "object": {"id": "yk-" + state["pid"]}}); assert bal(d) == 33
    # возврат
    state["amount"] = 2190
    first = M.q("SELECT * FROM payments WHERE user_id=? AND sku='p30'", (d["id"],), one=True)
    with mock.patch.object(pay, "get_refund", lambda rid: {"id": rid, "status": "succeeded", "payment_id": first["yk_id"], "amount": {"value": "2190.00"}}):
        M.yk_hook({"event": "refund.succeeded", "object": {"id": "rf1"}}); M.yk_hook({"event": "refund.succeeded", "object": {"id": "rf1"}})
    assert bal(d) == 3 and ranks.stats(M.q, d["id"])["bought"] == 0, bal(d)
# ---- промокод
e = mk(500, "E", "eee"); r = M.api_promo(M.PromoIn(code=billing.promo_create(M.q, "author", 30)), e); assert r["balance"] == 33 and M.rank_json(e)["key"] == "author"
# ---- /api/me и /api/shop не падают
for u in (owner, a, b, c, e):
    fresh = M.q("SELECT * FROM users WHERE id=?", (u["id"],), one=True)
    m = M.me(fresh); assert "balance" in m and "rank" in m; M.api_shop(fresh); M.api_refs(fresh)
# ---- авто-режим: Звезда, баланс 0 → пауза с сообщением, баланс есть → ролик
s = mk(600, "S", "sss"); ts = track(s); M.q("UPDATE users SET rank_paid='star', free_left=0, daily=1 WHERE id=?", (s["id"],))
M.q("UPDATE users SET auto=? WHERE id=?", (json.dumps({"on": True, "time": "00:00"}), s["id"]))
M.daily_tick()
assert M.q("SELECT COUNT(*) c FROM edits WHERE user_id=?", (s["id"],), one=True)["c"] == 0 and any("на паузе" in m for c_, m in sent if c_ == 600)
M.q("UPDATE users SET free_left=2, daily_last=NULL WHERE id=?", (s["id"],)); M.daily_tick()
assert M.q("SELECT COUNT(*) c FROM edits WHERE user_id=?", (s["id"],), one=True)["c"] == 1 and bal(s) == 1
# ---- авто-режим закрыт ниже Звезды
au = M.AutoIn(on=True, time="10:00", days=[0, 1], tracks=[], style="last")
assert err(lambda: M.set_auto(au, M.q("SELECT * FROM users WHERE id=?", (a["id"],), one=True))) == 403
assert M.set_auto(au, M.q("SELECT * FROM users WHERE id=?", (s["id"],), one=True))["on"] is True
print("OK, main: сквозные проверки прошли")
