"""Именные операторы локальной CRM. Подключения без удостоверенного оператора не проводят операции."""
import base64
from datetime import date
from getpass import getpass
from html import escape
from hashlib import scrypt
from hmac import compare_digest
from secrets import token_bytes
from business_accounts import reference_key
import purchase_lifecycle

RIGHTS = {
    "owner": {"receive", "verify", "pay", "manage"},
    "warehouse": {"receive"},
    "accountant": {"verify", "pay"},
    "agent": set(),
}
AUDITED = {
    "receipts": ("receive", "id"),
    "stock_issues": ("receive", "reference"),
    "stock_returns": ("receive", "reference"),
    "stock_orders": ("receive", "id"),
    "payments": ("pay", "id"),
    "account_movements": ("pay", "id"),
    "payment_references": ("pay", "payment_id"),
    "business_accounts": ("manage", "id"),
}
PENDING_RECEIPT = "Ожидает подтверждения кладовщиком."


def active(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_operators'").fetchone())


def admin_only(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_single_admin'").fetchone() is not None


def enable_admin_only(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not active(db) or db.execute("SELECT count(*) FROM crm_operators WHERE role='owner'").fetchone()!=(1,):
            raise ValueError("Для единой админки нужен ровно один существующий владелец.")
        if not admin_only(db):
            db.execute("CREATE TABLE crm_single_admin(id INTEGER PRIMARY KEY CHECK(id=1))")
            db.execute("UPDATE crm_revision SET revision=revision+1")


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS crm_operators(
        name TEXT PRIMARY KEY, role TEXT NOT NULL CHECK(role IN ('owner','warehouse','accountant')),
        salt BLOB NOT NULL, digest BLOB NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS crm_operator_audit(
        id INTEGER PRIMARY KEY, recorded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        actor TEXT NOT NULL, channel TEXT NOT NULL, action TEXT NOT NULL, entity TEXT NOT NULL)""")
    for table,(right,key) in AUDITED.items():
        for action in ("INSERT","UPDATE","DELETE"):
            install_guard(db,table,action,right,key)
    install_guard(db,"documents","UPDATE","verify","id","OLD.checked IS NOT NEW.checked")
    install_guard(db,"documents","INSERT","verify","id","NEW.checked=1")


def install_guard(db,table,action,right,key,condition="1"):
    record = "OLD" if action=="DELETE" else "NEW"
    db.execute(f"""CREATE TRIGGER IF NOT EXISTS operator_{table}_{action.lower()} AFTER {action} ON {table}
       WHEN {condition} BEGIN
       INSERT INTO crm_operator_audit(actor,channel,action,entity)
       VALUES(crm_authorize('{right}'),crm_channel(),'{table}.{action.lower()}',CAST({record}.{key} AS TEXT));
       END""")


def attach(db,actor,role,channel):
    def authorize(right):
        return actor if right in RIGHTS[role] else None
    db.create_function("crm_authorize",1,authorize)
    db.create_function("crm_channel",0,lambda:channel)


def digest(password,salt):
    return scrypt(password.encode(),salt=salt,n=2**14,r=8,p=1,dklen=32)


def identity(db,header):
    scheme,_,value=(header or "").partition(" ")
    if scheme.lower()!="basic" or len(value)>1024:
        return None
    try:
        name,colon,password=base64.b64decode(value,validate=True).decode().partition(":")
        row=db.execute("SELECT role,salt,digest FROM crm_operators WHERE name=?",(name,)).fetchone()
        if colon and row and (not admin_only(db) or row[0]=="owner") and compare_digest(row[2],digest(password,row[1])):
            return name,row[0]
    except ValueError:
        pass
    return None


def add(db,name,role,password):
    if not name or ":" in name or role not in {"owner","warehouse","accountant"} or len(password)<12:
        raise ValueError("Укажите имя без двоеточия, рабочую роль и пароль от 12 символов.")
    salt=token_bytes(16)
    db.execute("INSERT INTO crm_operators VALUES (?,?,?,?)",(name,role,salt,digest(password,salt)))


def check_document(db, purchase, document):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("""SELECT d.checked FROM documents d JOIN crm_document_files f ON f.document_id=d.id
            JOIN purchase_evidence e ON e.document_id=d.id AND e.sha256=f.sha256
            WHERE d.purchase_id=? AND d.id=? AND e.receipt_id IS NOT NULL""",(purchase,document)).fetchone()
        if not row:
            raise ValueError("Приложите файл к приёмке этого заказа перед сверкой.")
        if not row[0]:
            db.execute("UPDATE documents SET checked=1 WHERE id=?",(document,))


def suppliers(db,purchase):
    return db.execute("""SELECT DISTINCT o.id,o.name FROM organizations o WHERE o.id IN (
        SELECT r.organization_id FROM receipts r JOIN items i ON i.id=r.item_id WHERE i.purchase_id=?
        UNION SELECT s.supplier_id FROM stock_orders s JOIN items i ON i.id=s.item_id WHERE i.purchase_id=?
        UNION SELECT org.id FROM supplier_cards c JOIN items i ON i.id=c.item_id
        JOIN organizations org ON org.name_key=c.name_key WHERE i.purchase_id=? AND c.selected=1
        ) ORDER BY o.name""",(purchase,)*3).fetchall()


def payment_form(db,purchase,role):
    if role not in ("owner","accountant"):
        return ""
    options="".join(f'<option value="{ident}">{escape(name)}</option>' for ident,name in suppliers(db,purchase))
    if not options:
        return ""
    account=""
    if purchase_lifecycle.ready(db):
        accounts="".join(f'<option value="{i}">{escape(name)}</option>' for i,name in db.execute("SELECT id,name FROM business_accounts ORDER BY name"))
        if not accounts:
            return '<section data-pane="payments"><p>Добавьте счёт списания во вкладке «Счета».</p></section>'
        account=f'<label>Счёт списания <select name="source" required>{accounts}</select></label>'
    return f'''<section data-pane="payments"><details><summary>Подтвердить состоявшуюся оплату</summary>
        <form method="post" action="/operator/pay">
        <input type="hidden" name="purchase" value="{purchase}">
        <label>Поставщик <select name="supplier" required>{options}</select></label>{account}
        <label>Номер банковской операции <input name="reference" maxlength="150" required></label>
        <label>Дата списания <input name="day" type="date" required></label>
        <label>Сумма, ₽ <input name="amount" type="number" step="0.01" min="0.01" required></label>
        <button>Подтвердить факт оплаты</button></form></details></section>'''


def record_payment(db,purchase,fields):
    reference=fields["reference"].strip()
    supplier=int(fields["supplier"])
    day=date.fromisoformat(fields["day"]).isoformat()
    amount=purchase_lifecycle.minor(fields["amount"])
    key=reference_key(reference)
    if not key or len(reference)>150:
        raise ValueError("Укажите номер банковской операции.")
    args=(purchase,amount,supplier,day)
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        connected=purchase_lifecycle.ready(db)
        src=int(fields["source"]) if connected and fields.get("source") else None
        db.create_function("crm_reference_key",1,reference_key,deterministic=True)
        previous=db.execute("""SELECT p.purchase_id,p.amount_minor,p.organization_id,p.operation_date,m.source_account
            FROM payments p JOIN payment_references r ON r.payment_id=p.id
            LEFT JOIN account_movements m ON m.payment_id=p.id WHERE crm_reference_key(r.reference)=?""",(key,)).fetchall()
        if previous:
            if previous!=[(*args,src)]:
                raise ValueError("Этот номер банковской операции уже записан с другими данными.")
            return
        if connected:
            purchase_lifecycle.require_open(db,purchase)
            if not src or not db.execute("SELECT 1 FROM business_accounts WHERE id=?",(src,)).fetchone():
                raise ValueError("Укажите существующий счёт списания.")
            if db.execute("SELECT 1 FROM account_movements WHERE crm_reference_key(reference)=?",(key,)).fetchone():
                raise ValueError("Движение с этим номером уже есть. Сверьте его в журнале счетов.")
        if supplier not in dict(suppliers(db,purchase)):
            raise ValueError("Поставщик не связан с этой закупкой.")
        payment=db.execute("""INSERT INTO payments(purchase_id,amount_minor,organization_id,operation_date,confirmed)
            VALUES (?,?,?,?,1)""",args).lastrowid
        db.execute("INSERT INTO payment_references VALUES (?,?)",(reference,payment))
        if connected:
            db.execute("""INSERT INTO account_movements(reference,day,amount_minor,source_account,payment_id)
                VALUES(?,?,?,?,?)""",(reference,day,amount,src,payment))


def provision_team(db, names, passwords):
    roles=("owner","warehouse","accountant")
    if len(names)!=len(roles) or len(passwords)!=len(roles) or len(set(names))!=len(roles):
        raise ValueError("Нужны три разных имени оператора.")
    if len(set(passwords))!=len(roles):
        raise ValueError("Задайте разные пароли для каждой роли.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        if active(db):
            raise ValueError("Командный режим уже включён. Существующие записи сохранены.")
        setup(db)
        for name,role,password in zip(names,roles,passwords):
            add(db,name,role,password)


def local_password(name):
    password=getpass(f"Пароль для {name}: ")
    if password!=getpass("Повторите пароль: "):
        raise ValueError("Пароли различаются.")
    return password
