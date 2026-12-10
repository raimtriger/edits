"""Клиент ЮKassa (REST). Без зависимостей: urllib. Ключи берутся из окружения сервера, в код и в чат не кладём.

YK_SHOP_ID, YK_SECRET_KEY    — из кабинета ЮKassa (для теста используй тестовый магазин)
YK_VAT_CODE                  — код НДС в чеке; по умолчанию 1 («без НДС», упрощёнка/патент). Если у ИП другое — поменять
YK_TAX_SYSTEM                — необязательно: код системы налогообложения (1 общая, 2 УСН доход, 3 УСН доход−расход, 4 ЕНВД, 5 ЕСХН, 6 патент)
"""
import base64
import json
import os
import urllib.error
import urllib.request
import uuid

API = "https://api.yookassa.ru/v3"


def configured() -> bool:
    return bool(os.environ.get("YK_SHOP_ID") and os.environ.get("YK_SECRET_KEY"))


def _call(method: str, path: str, body: dict | None = None, idem: str | None = None) -> dict:
    tok = base64.b64encode(f"{os.environ['YK_SHOP_ID']}:{os.environ['YK_SECRET_KEY']}".encode()).decode()
    h = {"Authorization": "Basic " + tok, "Content-Type": "application/json"}
    if method == "POST":
        h["Idempotence-Key"] = idem or uuid.uuid4().hex
    req = urllib.request.Request(API + path, data=json.dumps(body).encode() if body is not None else None, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"ЮKassa {e.code}: {e.read().decode()[:300]}")


def create_payment(pid: str, amount: int, description: str, email: str, return_url: str) -> dict:
    item = {"description": description[:128], "quantity": "1.00", "amount": {"value": f"{amount}.00", "currency": "RUB"},
            "vat_code": int(os.environ.get("YK_VAT_CODE", "1")), "payment_mode": "full_payment", "payment_subject": "service"}
    receipt = {"customer": {"email": email}, "items": [item]}
    if os.environ.get("YK_TAX_SYSTEM"):
        receipt["tax_system_code"] = int(os.environ["YK_TAX_SYSTEM"])
    body = {"amount": {"value": f"{amount}.00", "currency": "RUB"}, "capture": True, "description": description[:128],
            "confirmation": {"type": "redirect", "return_url": return_url}, "metadata": {"pid": pid}, "receipt": receipt}
    return _call("POST", "/payments", body, idem=pid)          # ключ идемпотентности = наш id: повторный запрос не создаст второй платёж


def get_payment(yk_id: str) -> dict:
    return _call("GET", "/payments/" + yk_id)


def get_refund(refund_id: str) -> dict:
    return _call("GET", "/refunds/" + refund_id)
