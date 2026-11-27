"""Учёт проведённых рублёвых движений. Все суммы в SQLite — целые копейки."""
from datetime import date
from decimal import Decimal, InvalidOperation
from html import escape
from unicodedata import normalize


def setup(db):
    db.execute("CREATE TABLE business_accounts(id INTEGER PRIMARY KEY,name TEXT NOT NULL,name_key TEXT UNIQUE NOT NULL)")
    db.execute("""CREATE TABLE account_movements(id INTEGER PRIMARY KEY, reference TEXT NOT NULL UNIQUE,
        day TEXT NOT NULL, amount_minor INTEGER NOT NULL CHECK(amount_minor>0),source_account INTEGER REFERENCES business_accounts,
        target_account INTEGER REFERENCES business_accounts,payment_id INTEGER UNIQUE REFERENCES payments,
        CHECK(source_account IS NOT target_account),CHECK(payment_id IS NULL OR (source_account IS NOT NULL AND target_account IS NULL)))""")


def create(db,name):
    name=" ".join(name.split())
    if not name or len(name)>100: raise ValueError("Введите название счёта длиной до 100 символов.")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT INTO business_accounts(name,name_key) VALUES(?,?) ON CONFLICT(name_key) DO NOTHING",(name,name.casefold()))
        return db.execute("SELECT id FROM business_accounts WHERE name_key=?",(name.casefold(),)).fetchone()[0]


def reference_key(value):
    return "".join(normalize("NFC",value).split()).casefold()


def record(db,reference,day,amount,source_account=None,target_account=None,payment_id=None):
    reference=reference.strip()
    day=date.fromisoformat(day).isoformat()
    if not reference_key(reference) or len(reference)>150 or source_account==target_account:
        raise ValueError("Укажите уникальный номер движения и разные счета списания и зачисления.")
    try:
        value=Decimal(str(amount).replace(',','.'))
        if not value.is_finite() or not 0<value<=10**12 or value*100!=(value*100).to_integral_value():
            raise ValueError
        minor=int(value*100)
    except (InvalidOperation,ValueError):
        raise ValueError("Нужна положительная сумма в рублях с точностью до копейки.") from None
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        for account in (source_account,target_account):
            if account is not None and not db.execute("SELECT 1 FROM business_accounts WHERE id=?",(account,)).fetchone():
                raise ValueError("Счёт не найден.")
        args=(day,minor,source_account,target_account,payment_id)
        db.create_function("crm_reference_key",1,reference_key,deterministic=True)
        prev=db.execute("""SELECT id,day,amount_minor,source_account,target_account,payment_id
            FROM account_movements WHERE crm_reference_key(reference)=?""",(reference_key(reference),)).fetchall()
        if prev:
            if len(prev)!=1 or tuple(prev[0][1:])!=args:
                raise ValueError("С этим номером уже есть другое движение.")
            return prev[0][0]
        if payment_id is not None:
            paid=db.execute("SELECT amount_minor,confirmed FROM payments WHERE id=?",(payment_id,)).fetchone()
            if source_account is None or target_account is not None or not paid or tuple(paid)!=(minor,1):
                raise ValueError("Для привязки нужен расход на точную сумму подтверждённой оплаты.")
            if db.execute("SELECT 1 FROM account_movements WHERE payment_id=?",(payment_id,)).fetchone():
                raise ValueError("У этой оплаты уже указан источник списания.")
        return db.execute("""INSERT INTO account_movements(reference,day,amount_minor,source_account,target_account,payment_id)
            VALUES(?,?,?,?,?,?)""",(reference,*args)).lastrowid


def state(db):
    balances=[dict(id=i,name=n,net_minor=bal) for i,n,bal in db.execute("""SELECT a.id,a.name,
        COALESCE(sum(CASE WHEN m.target_account=a.id THEN m.amount_minor ELSE -m.amount_minor END),0)
        FROM business_accounts a LEFT JOIN account_movements m ON a.id IN(m.source_account,m.target_account) GROUP BY a.id ORDER BY a.id""")]
    moves=[dict(id=i,day=d,reference=r,amount_minor=a,source=s,target=t,payment_id=p,purchase_number=n)
           for i,d,r,a,s,t,p,n in db.execute("""SELECT m.id,m.day,m.reference,m.amount_minor,s.name,t.name,m.payment_id,p.purchase_id
           FROM account_movements m LEFT JOIN business_accounts s ON s.id=m.source_account LEFT JOIN business_accounts t ON t.id=m.target_account
           LEFT JOIN payments p ON p.id=m.payment_id ORDER BY m.day DESC,m.id DESC""")]
    return dict(accounts=balances,movements=moves)


def panel(db,purchase,live,money,table):
    data=state(db)
    accounts=data['accounts']
    moves=data['movements']
    summary=table(("Счёт","По внесённым движениям"),[(a['name'],money(a['net_minor'])) for a in accounts]) if accounts else "<p>Бизнес-счета пока не заведены.</p>"
    history=table(("Дата","Номер","Откуда","Куда","Сумма"),[(m['day'],m['reference'],m['source'] or 'Поступление',m['target'] or 'Расход',money(m['amount_minor'])) for m in moves]) if moves else ""
    forms=""
    if live:
        hidden=f'<input type="hidden" name="purchase" value="{purchase}">'
        forms=f'<details><summary>Добавить счёт</summary><form class="hub-form" action="/accounts/create" method="post">{hidden}<label>Название счёта<input required maxlength="100" name="name"></label><button>Добавить</button></form></details>'
        if accounts:
            opts=''.join(f'<option value="{a["id"]}">{escape(a["name"])}</option>' for a in accounts)
            payments=db.execute("""SELECT p.id,p.amount_minor FROM payments p LEFT JOIN account_movements m ON m.payment_id=p.id
                WHERE p.purchase_id=? AND p.confirmed=1 AND m.id IS NULL ORDER BY p.id""",(purchase,))
            choices=''.join(f'<option value="{i}">Оплата № {i} · {money(n)}</option>' for i,n in payments)
            forms+=f'''<details><summary>Записать движение</summary><form action="/accounts/record" method="post" class="hub-form">{hidden}
            <label>Списание<select name="source"><option value="">Внешнее поступление</option>{opts}</select></label>
            <label>Зачисление<select name="target"><option value="">Внешний расход</option>{opts}</select></label>
            <label>Сумма, ₽<input required name="amount" type="number" min=".01" step=".01"></label>
            <label>Дата<input type="date" required name="day"></label><label>Номер операции<input name="reference" required></label>
            <label>Связь с оплатой этой закупки<select name="payment"><option value="">Без привязки</option>{choices}</select></label>
            <button>Записать в журнал</button></form></details>'''
    unassigned=db.execute("""SELECT count(*),COALESCE(sum(p.amount_minor),0) FROM payments p
        LEFT JOIN account_movements m ON m.payment_id=p.id WHERE p.purchase_id=? AND p.confirmed=1 AND m.id IS NULL""",(purchase,)).fetchone()
    missing=f"<p>Оплаты закупки без указанного счёта: {unassigned[0]} · {money(unassigned[1])}.</p>" if unassigned[0] else ""
    return f'<section data-pane="accounts"><h3>Счета предприятия · ₽</h3>{summary}{missing}{forms}{history}</section>'
