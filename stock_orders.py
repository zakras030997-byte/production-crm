"""Локальные заказы на пополнение склада и приёмка в отдельную закупку."""
from datetime import date
from decimal import Decimal
from html import escape
from uuid import uuid4
from unicodedata import normalize

from warehouse import positive_quantity

STAGES = ("Заказать", "В пути", "Ожидает приёмки")


def waybill_key(value):
    return "".join(normalize("NFC", value).split()).casefold()


def migrate(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS stock_orders(
            id INTEGER PRIMARY KEY, request_key TEXT NOT NULL UNIQUE,
            source_item INTEGER NOT NULL REFERENCES items(id),
            supplier_id INTEGER NOT NULL REFERENCES organizations(id),
            item_id INTEGER NOT NULL UNIQUE REFERENCES items(id),
            stage INTEGER NOT NULL DEFAULT 0 CHECK(stage BETWEEN 0 AND 2))""")
        db.execute("""CREATE TABLE IF NOT EXISTS stock_order_deliveries(
            order_id INTEGER NOT NULL REFERENCES stock_orders(id),
            waybill TEXT NOT NULL, receipt_id INTEGER NOT NULL UNIQUE REFERENCES receipts(id),
            PRIMARY KEY(order_id,waybill))""")

        if "waybill_key" not in {row[1] for row in db.execute("PRAGMA table_info(stock_order_deliveries)")}:
            db.execute("ALTER TABLE stock_order_deliveries ADD COLUMN waybill_key TEXT NOT NULL DEFAULT ''")
            rows = db.execute("""SELECT d.order_id,d.waybill,d.receipt_id
                FROM stock_order_deliveries d ORDER BY d.order_id,d.receipt_id""").fetchall()
            seen = set()
            for order, original, receipt in rows:
                number = original
                if "/" in original or chr(92) in original:
                    kinds = db.execute("""SELECT DISTINCT doc.kind FROM stock_orders s JOIN items i ON i.id=s.item_id
                        JOIN documents doc ON doc.purchase_id=i.purchase_id AND doc.relative_path=?
                        WHERE s.id=?""", (original, order)).fetchall()
                    numbers = {kind.split("№",1)[1].strip() for kind, in kinds
                               if kind.startswith(("Учебная накладная №","Накладная №"))}
                    if len(numbers) != 1:
                        raise ValueError(f"Не удалось восстановить номер накладной для приёмки {receipt}.")
                    number = numbers.pop()
                key = waybill_key(number)
                if not key or (order,key) in seen:
                    raise ValueError(f"Проверьте совпадение номера накладной в заказе {order}, приёмка {receipt}.")
                seen.add((order,key))
                db.execute("UPDATE stock_order_deliveries SET waybill_key=? WHERE receipt_id=?", (key,receipt))
        db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS stock_delivery_by_number
            ON stock_order_deliveries(order_id,waybill_key)""")
        for action in ("INSERT","UPDATE"):
            db.execute(f"""CREATE TRIGGER IF NOT EXISTS stock_delivery_key_{action} BEFORE {action} ON stock_order_deliveries
                WHEN NEW.waybill_key='' BEGIN SELECT RAISE(ABORT,'Не указан ключ накладной'); END""")


def qty(value):
    amount = positive_quantity(value)
    if amount > 10**12 or Decimal(str(float(amount))) != amount:
        raise ValueError("Количество выходит за пределы точности учёта.")
    return amount


def create(db, lot, amount, key):
    amount = qty(amount)
    key = key.strip()
    if not key:
        raise ValueError("Не указан номер запроса.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT COALESCE(parent.source_item,i.id),i.name,i.unit,p.project_id,r.organization_id
            FROM receipts r JOIN items i ON i.id=r.item_id
            JOIN purchases p ON p.id=i.purchase_id LEFT JOIN stock_orders parent ON parent.item_id=i.id
            WHERE r.id=? AND r.accepted=1 AND r.organization_id IS NOT NULL""", (lot,)).fetchone()
        if not row:
            raise ValueError("У партии отсутствует поставщик.")
        source, material, unit, project, supplier = row
        prior = db.execute("""SELECT s.source_item,s.supplier_id,i.ordered,s.id FROM stock_orders s
            JOIN items i ON i.id=s.item_id WHERE s.request_key=?""",(key,)).fetchone()
        if prior:
            if prior[:2] != (source,supplier) or Decimal(str(prior[2])) != amount:
                raise ValueError("Этот запрос уже сохранён с другими условиями.")
            return prior[3]
        purchase = db.execute("INSERT INTO purchases(project_id,name) VALUES(?,?)",
                              (project,"Пополнение склада · "+material)).lastrowid
        item = db.execute("INSERT INTO items(purchase_id,name,unit,ordered) VALUES(?,?,?,?)",
                          (purchase,material,unit,float(amount))).lastrowid
        return db.execute("INSERT INTO stock_orders(request_key,source_item,supplier_id,item_id) VALUES(?,?,?,?)",
                          (key,source,supplier,item)).lastrowid


def order_state(db, ident):
    row = db.execute("""SELECT s.item_id,s.supplier_id,s.stage,i.ordered,i.purchase_id,i.unit,o.name
        FROM stock_orders s JOIN items i ON i.id=s.item_id JOIN organizations o ON o.id=s.supplier_id
        WHERE s.id=?""",(ident,)).fetchone()
    if not row:
        raise ValueError("Заказ не найден.")
    item, org, stage, ordered, purchase, unit, supplier = row
    received = sum(Decimal(str(q)) for q, in db.execute(
        "SELECT quantity FROM receipts WHERE accepted=1 AND item_id=? AND organization_id=?", (item,org)))
    return item,org,stage,Decimal(str(ordered))-received,purchase,unit,supplier


def receipt_replay(db, ident, stage, left, key, amount, day):
    if not key:
        raise ValueError("Укажите номер накладной.")
    prior = db.execute("""SELECT r.quantity,r.operation_date FROM stock_order_deliveries d
        JOIN receipts r ON r.id=d.receipt_id WHERE d.order_id=? AND d.waybill_key=?""", (ident, key)).fetchone()
    if prior:
        if Decimal(str(prior[0])) != amount or prior[1] != day:
            raise ValueError("Накладная уже учтена с другими данными.")
        return True
    if stage != 2 or amount > left:
        raise ValueError("Проверьте статус и количество к приёмке.")
    return False


def update(db, ident, fields, expected_draft=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        item,org,stage,left,purchase,unit,supplier = order_state(db,ident)
        if expected_draft is not None:
            from operator_access import PENDING_RECEIPT
            state=db.execute("SELECT attempted,feedback FROM crm_card_inputs WHERE purchase_id=?",(purchase,)).fetchone()
            if state!=(expected_draft,PENDING_RECEIPT):
                raise ValueError("Черновик изменился. Откройте карточку и проверьте данные снова.")
            # The acknowledgment and receipt commit together, including idempotent replays.
            db.execute("UPDATE crm_card_inputs SET feedback=? WHERE purchase_id=?",
                       (f"Приёмка по накладной {fields['waybill']} учтена.",purchase))
            db.execute("UPDATE crm_revision SET revision=revision+1")
            db.execute("INSERT OR REPLACE INTO crm_pending_cards SELECT ?,revision FROM crm_revision",(purchase,))
        if "next" in fields:
            target = int(fields["next"])
            if target not in (1,2) or target not in (stage,stage+1) or left <= 0:
                raise ValueError("Проверьте актуальный этап заказа.")
            db.execute("UPDATE stock_orders SET stage=? WHERE id=?",(target,ident))
        else:
            amount = qty(fields["amount"])
            day = date.fromisoformat(fields["day"]).isoformat()
            ref = fields["waybill"].strip()
            key = waybill_key(ref)
            if receipt_replay(db, ident, stage, left, key, amount, day):
                return purchase
            receipt = db.execute("""INSERT INTO receipts(item_id,quantity,accepted,organization_id,operation_date)
                VALUES(?,?,1,?,?)""",(item,float(amount),org,day)).lastrowid
            db.execute("INSERT INTO stock_order_deliveries(order_id,waybill,receipt_id,waybill_key) VALUES(?,?,?,?)",(ident,ref,receipt,key))
            # A registry reference records the number supplied at receiving; no attached file is implied.
            registry_ref = f"Реестр накладных № {receipt:03}"
            db.execute("""INSERT INTO documents(purchase_id,kind,relative_path,checked,organization_id,operation_date)
                VALUES(?,?,?,0,?,?)""",(purchase,"Накладная № "+ref,registry_ref,org,day))
            db.execute("INSERT INTO receipt_documents VALUES(?,?,?)",(item,registry_ref,receipt))
            db.execute("INSERT INTO stock_lots VALUES(?)",(receipt,))
        return purchase


def create_form(receipt, supplier, unit):
    return f"""<details class="stock-action"><summary>Заказать ещё</summary>
        <form method="post" action="/stock-order/create">
        <input type="hidden" name="receipt" value="{receipt}"><input type="hidden" name="key" value="{uuid4().hex}">
        <label>Количество, {escape(unit)}<input required name="amount" type="number" step="any" min="0.000000000001"></label>
        <button>Создать заказ · {escape(supplier)}</button></form></details>"""


def controls(db, ident, live, quantity):
    item,org,stage,left,purchase,unit,supplier = order_state(db,ident)
    if left <= 0:
        return ""
    material = db.execute("SELECT name FROM items WHERE id=?",(item,)).fetchone()[0]
    info = f'<b>{STAGES[stage]}</b> · к приёмке {quantity(left)} {escape(unit)} · {escape(supplier)}'
    action = ""
    if live:
        if stage < 2:
            label = ("Отметить отправку","Отметить прибытие")[stage]
            body = f'<button name="next" value="{stage+1}">{label}</button>'
        else:
            body = f"""<label>По накладной, {escape(unit)}<input required name="amount" type="number" step="any" min="0.000000000001" max="{left}"></label>
                <label>Накладная №<input required name="waybill"></label><label>Дата приёмки<input required name="day" type="date"></label>
                <button>Подтвердить приёмку</button>"""
        action = f'<form method="post" action="/stock-order/update"><input type="hidden" name="order" value="{ident}">{body}</form>'
    return f'<details class="stock-action"><summary>Заказ № {purchase:03} · {escape(material)} · {info}</summary>{action}</details>'
