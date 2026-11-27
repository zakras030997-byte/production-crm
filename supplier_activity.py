"""Факты закупки группируются по дате операции и организации."""
from datetime import date
from html import escape
from itertools import groupby

import offers
from offers import delivered_total

KINDS = {
    "receipts": ("Приёмка", "JOIN items i ON i.id=r.item_id", "i.purchase_id", "i.name,i.unit,r.quantity,r.accepted,(SELECT COALESCE(d.kind,rd.document) FROM receipt_documents rd LEFT JOIN documents d ON d.relative_path=rd.document AND d.purchase_id=i.purchase_id WHERE rd.receipt_id=r.id)"),
    "payments": ("Оплаты", "", "r.purchase_id", "r.amount_minor,r.confirmed,(SELECT reference FROM payment_references WHERE payment_id=r.id)"),
    "documents": ("Документы", "", "r.purchase_id", "r.kind,r.relative_path,r.checked"),
}


def migrate(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS organizations(id INTEGER PRIMARY KEY,
            name_key TEXT NOT NULL UNIQUE,name TEXT NOT NULL)""")
        db.execute("""INSERT INTO organizations(name_key,name) SELECT name_key,supplier FROM supplier_cards
                   WHERE true ON CONFLICT(name_key) DO NOTHING""")
        for kind in KINDS:
            existing = {row[1] for row in db.execute(f"PRAGMA table_info({kind})")}
            if "organization_id" not in existing:
                db.execute(f"ALTER TABLE {kind} ADD COLUMN organization_id INTEGER REFERENCES organizations(id)")
            if "operation_date" not in existing:
                db.execute(f"ALTER TABLE {kind} ADD COLUMN operation_date TEXT")


def organizations(db, purchase):
    rows = db.execute("""SELECT DISTINCT o.id,o.name FROM organizations o JOIN supplier_cards c
            ON c.name_key=o.name_key JOIN items i ON i.id=c.item_id WHERE i.purchase_id=?
        UNION SELECT o.id,o.name FROM organizations o JOIN payments r ON r.organization_id=o.id WHERE r.purchase_id=?
        UNION SELECT o.id,o.name FROM organizations o JOIN documents r ON r.organization_id=o.id WHERE r.purchase_id=?
        UNION SELECT o.id,o.name FROM organizations o JOIN receipts r ON r.organization_id=o.id
            JOIN items i ON i.id=r.item_id WHERE i.purchase_id=? ORDER BY 2""", (purchase,)*4)
    return dict(rows)


def link_record(db, purchase, kind, record, organization, day):
    if kind not in KINDS:
        raise ValueError("Неизвестный вид операции.")
    if day:
        day = date.fromisoformat(day).isoformat()
    _, join, scope, _ = KINDS[kind]
    with db:
        db.execute("BEGIN IMMEDIATE")
        if organization not in organizations(db, purchase):
            raise ValueError("Организация не относится к закупке.")
        updated = db.execute(f"""UPDATE {kind} SET organization_id=?,operation_date=?
            WHERE id IN(SELECT r.id FROM {kind} r {join} WHERE r.id=? AND {scope}=?)
            AND organization_id IS NULL""",(organization,day or None,record,purchase))
        if updated.rowcount != 1:
            raise ValueError("Операция отсутствует или уже привязана.")


def view(db, purchase, scope, live, money, quantity, table):
    names = organizations(db, purchase)
    selected = [r[0] for r in db.execute("""SELECT DISTINCT o.id FROM supplier_cards c JOIN items i ON c.item_id=i.id
        JOIN organizations o ON o.name_key=c.name_key WHERE i.purchase_id=? AND c.selected=1""",(purchase,))]
    org = selected[0] if scope is None and len(selected)==1 else None
    if scope is not None and scope != "all":
        org = int(scope)
        if org not in names:
            raise ValueError("Поставщик отсутствует в закупке.")
    heading = names[org] if org else "Все поставщики"
    base = "" if live else offers.URL + "/"
    anchor = f"activity-{purchase}"
    link = f"{base}?purchase={purchase}&amp;scope="
    controls = f'<a href="{link}all#{anchor}">Смотреть всех</a>'
    controls += "".join(f' · <a href="{link}{ident}#{anchor}">{escape(name)}</a>' for ident,name in names.items())
    panels = []
    options = "".join(f'<option value="{ident}">{escape(name)}</option>' for ident,name in names.items())
    for kind,(label,join,owner,columns) in KINDS.items():
        rows = db.execute(f"""SELECT r.operation_date,r.organization_id,o.name,r.id,{columns}
            FROM {kind} r {join} LEFT JOIN organizations o ON o.id=r.organization_id
            WHERE {owner}=? AND (? IS NULL OR r.organization_id=?)
            ORDER BY r.operation_date IS NULL,r.operation_date DESC,o.name IS NULL,o.name,o.id,r.id""",
            (purchase,org,org)).fetchall()
        blocks = []
        for (day,ident,name), group in groupby(rows,key=lambda r:r[:3]):
            records = list(group)
            lines = []
            for _,_,_,rid,*v in records:
                if kind=="receipts":
                    lines.append((rid,v[0],f"{quantity(v[2])} {v[1]}",v[4] or "—","Принято" if v[3] else "Ожидает подтверждения"))
                    headers = ("№","Материал","Количество","Накладная","Статус")
                elif kind=="payments":
                    lines.append((rid,v[2] or "—",money(v[0]),"Подтверждена" if v[1] else "Ожидает сверки"))
                    headers = ("№","Назначение / ссылка","Сумма","Статус")
                else:
                    lines.append((rid,v[0],v[1],"Проверен" if v[2] else "Требует проверки"))
                    headers = ("№","Тип","Файл или запись реестра","Статус")
            title = f'{date.fromisoformat(day):%d.%m.%Y}' if day else "Без даты"
            blocks.append(f'<h4>{title} · {escape(name or "Поставщик не указан")}</h4>'+table(headers,lines))
            if live and ident is None and options:
                for row in records:
                    rid = row[3]
                    blocks.append(f"""<details class="link-record"><summary>Привязать запись № {rid}</summary>
                    <form method="post" action="/activity/link"><input type="hidden" name="purchase" value="{purchase}">
                    <input type="hidden" name="record" value="{rid}"><input type="hidden" name="kind" value="{kind}">
                    <label>Организация <select required name="org"><option value="">Выберите</option>{options}</select></label>
                    <label>Дата по документу <input type="date" name="day" value="{day or ''}"></label>
                    <button>Сохранить привязку</button></form></details>""")
        totals = ""
        if kind=="receipts" and rows:
            from decimal import Decimal
            sums = {}
            for row in rows:
                material,unit,amount,accepted = row[4:8]
                if accepted:
                    sums[material,unit] = sums.get((material,unit),Decimal(0)) + Decimal(str(amount))
            totals = "".join(f'<p class="subtotal">Принято · {escape(n)} <b>{quantity(q)} {escape(u)}</b></p>' for (n,u),q in sums.items())
        if kind=="payments":
            confirmed = [r[4] for r in rows if r[5]]
            paid = sum(confirmed)
            totals = f'<p class="subtotal">Подтверждено · {len(confirmed)} <b>{money(paid)}</b></p>'
            terms = db.execute("""SELECT o.id,i.ordered,c.unit_minor,c.shipping_minor
                FROM items i JOIN supplier_cards c ON c.item_id=i.id
                JOIN organizations o ON o.name_key=c.name_key
                WHERE i.purchase_id=? AND (? IS NULL OR o.id=?) AND c.selected=1
                ORDER BY o.name,o.id""",(purchase,org,org))
            paid_by_org = {}
            for row in rows:
                if row[5]:
                    paid_by_org[row[1]] = paid_by_org.get(row[1], 0) + row[4]
            for supplier_id, lines in groupby(terms, key=lambda line: line[0]):
                agreed = sum(delivered_total(*line[1:]) for line in lines)
                remaining = agreed - paid_by_org.get(supplier_id, 0)
                balance_label = "К оплате осталось" if remaining >= 0 else "Переплата"
                prefix = f"{escape(names[supplier_id])} · " if org is None else ""
                totals += f'<p class="subtotal">{prefix}По выбранным предложениям <b>{money(agreed)}</b> · {balance_label} <b>{money(abs(remaining))}</b></p>'
        content = "".join(blocks) or "<p>Записей пока нет.</p>"
        panels.append(f'<section data-pane="{kind}"><h4>{label} · {len(rows)}</h4>{totals}{content}</section>')
    return f'<section id="{anchor}"><h3>Операции · {escape(heading)}</h3><p class="scope">{controls}</p>{"".join(panels)}</section>'
