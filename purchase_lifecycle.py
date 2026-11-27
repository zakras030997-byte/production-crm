"""Состояние закупки и основания закрытия."""
from decimal import Decimal, InvalidOperation
from html import escape


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS crm_purchase_status_log(
        id INTEGER PRIMARY KEY,purchase_id INTEGER NOT NULL REFERENCES purchases(id),
        actor TEXT NOT NULL, status TEXT NOT NULL, reason TEXT NOT NULL,
        agreed_minor INTEGER, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    guards=(
        ("receipts","INSERT","SELECT purchase_id FROM items WHERE id=NEW.item_id","1"),
        ("receipts","UPDATE","SELECT purchase_id FROM items WHERE id=NEW.item_id",
         "OLD.quantity IS NOT NEW.quantity OR OLD.accepted IS NOT NEW.accepted OR OLD.item_id IS NOT NEW.item_id"),
        ("payments","INSERT","SELECT NEW.purchase_id","1"),
        ("payments","UPDATE","SELECT NEW.purchase_id",
         "OLD.amount_minor IS NOT NEW.amount_minor OR OLD.confirmed IS NOT NEW.confirmed OR OLD.purchase_id IS NOT NEW.purchase_id"),
        ("documents","INSERT","SELECT NEW.purchase_id","1"),
    )
    for table,action,purchase,condition in guards:
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS crm_closed_{table}_{action.lower()} BEFORE {action} ON {table}
            WHEN ({condition}) AND EXISTS(SELECT 1 FROM purchases WHERE status='Закрыта' AND id IN ({purchase}))
            BEGIN SELECT RAISE(ABORT,'Закупка закрыта. Сначала переоткройте её в админке.'); END""")


def ready(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_purchase_status_log'").fetchone() is not None


def minor(value,allow_zero=False):
    try:
        amount=Decimal(str(value).replace(",","."))
        if not amount.is_finite() or not 0<=amount<=10**12 or (not amount and not allow_zero):
            raise ValueError
        raw=amount*100
        if raw!=raw.to_integral_value():
            raise ValueError
        return int(raw)
    except (InvalidOperation,ValueError):
        raise ValueError("Укажите сумму в рублях с точностью до копейки.") from None


def require_open(db,purchase):
    row=db.execute("SELECT status FROM purchases WHERE id=?",(purchase,)).fetchone()
    if not row:
        raise ValueError("Закупка не найдена.")
    if row[0]!="Открыта":
        raise ValueError("Закупка закрыта. Сначала переоткройте её в админке.")


def close_checks(db,purchase,total):
    positions=db.execute("SELECT id,ordered FROM items WHERE purchase_id=?",(purchase,)).fetchall()
    if not positions:
        raise ValueError("Добавьте позиции закупки.")
    for item,ordered in positions:
        received=sum((Decimal(str(q)) for q, in db.execute(
            "SELECT quantity FROM receipts WHERE item_id=? AND accepted=1",(item,))),Decimal(0))
        if received!=Decimal(str(ordered)):
            raise ValueError("Проверьте принятое количество по всем позициям закупки.")
    if db.execute("SELECT 1 FROM documents WHERE purchase_id=? AND checked=0",(purchase,)).fetchone():
        raise ValueError("Сначала сверьте документы закупки.")
    if db.execute("""SELECT 1 FROM receipts r JOIN items i ON i.id=r.item_id
        WHERE i.purchase_id=? AND r.accepted=1 AND NOT EXISTS (
          SELECT 1 FROM receipt_documents rd JOIN documents d
          ON d.relative_path=rd.document AND d.purchase_id=i.purchase_id AND d.checked=1
          WHERE rd.receipt_id=r.id
        ) AND NOT EXISTS (
          SELECT 1 FROM purchase_evidence e JOIN documents d ON d.id=e.document_id
          WHERE e.receipt_id=r.id AND d.purchase_id=i.purchase_id AND d.checked=1
        )""",(purchase,)).fetchone():
        raise ValueError("К каждой принятой партии нужна сверенная накладная.")
    paid,unreconciled=db.execute("""SELECT COALESCE(sum(p.amount_minor),0),
        count(CASE WHEN m.id IS NULL THEN 1 END) FROM payments p
        LEFT JOIN account_movements m ON m.payment_id=p.id WHERE p.purchase_id=? AND p.confirmed=1""",
        (purchase,)).fetchone()
    if paid!=total:
        raise ValueError("Сумма подтверждённых оплат отличается от согласованной.")
    if unreconciled or db.execute("SELECT 1 FROM payments WHERE purchase_id=? AND confirmed=0",(purchase,)).fetchone():
        raise ValueError("Сверьте оплаты и укажите счета списания.")


def change(db,purchase,actor,action,fields):
    with db:
        db.execute("BEGIN IMMEDIATE")
        state=db.execute("SELECT status FROM purchases WHERE id=?",(purchase,)).fetchone()
        if not state:
            raise ValueError("Закупка не найдена.")
        current=state[0]
        if action=="close":
            total=minor(fields["agreed"],allow_zero=True)
            if current=="Закрыта":
                last=db.execute("""SELECT agreed_minor FROM crm_purchase_status_log WHERE purchase_id=?
                    AND status='Закрыта' ORDER BY id DESC LIMIT 1""",(purchase,)).fetchone()
                if last==(total,):
                    return
                raise ValueError("Закупка уже закрыта.")
            close_checks(db,purchase,total)
            status,reason="Закрыта","Сверены поставки, накладные и оплаты"
        else:
            reason=fields["reason"].strip()
            if not reason or len(reason)>1000 or current!="Закрыта":
                raise ValueError("Укажите причину переоткрытия закрытой закупки.")
            status,total="Открыта",None
        db.execute("UPDATE purchases SET status=? WHERE id=?",(status,purchase))
        db.execute("INSERT INTO crm_purchase_status_log(purchase_id,actor,status,reason,agreed_minor) VALUES(?,?,?,?,?)",
                   (purchase,actor,status,reason,total))


def controls(db,purchase,status,role,live):
    if role!="owner" or not live or not ready(db):
        return ""
    if status=="Закрыта":
        mode,label,fields="reopen","Переоткрыть закупку",'<label>Причина <input name="reason" maxlength="1000" required></label>'
    else:
        mode,label,fields="close","Закрыть закупку",'<label>Согласованная сумма, ₽ <input name="agreed" type="number" step="0.01" min="0" required></label>'
    return f'''<details><summary>{label}</summary><form method="post" action="/operator/{mode}">
        <input type="hidden" name="purchase" value="{purchase}">{fields}<button>{label}</button></form></details>'''
