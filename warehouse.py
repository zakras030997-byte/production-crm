"""Склад учебной CRM. Каждая партия ссылается на одну принятую поставку."""
from datetime import date
from decimal import Decimal, InvalidOperation
from collections import defaultdict
from html import escape
from urllib.parse import urlencode


def migrate(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS stock_lots(
            receipt_id INTEGER PRIMARY KEY REFERENCES receipts(id))""")
        db.execute("""CREATE TABLE IF NOT EXISTS stock_issues(
            reference TEXT PRIMARY KEY NOT NULL,
            receipt_id INTEGER NOT NULL REFERENCES stock_lots(receipt_id),
            quantity TEXT NOT NULL,
            project_id INTEGER NOT NULL REFERENCES projects(id),
            issue_date TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS stock_returns(
            reference TEXT PRIMARY KEY NOT NULL,
            issue_ref TEXT NOT NULL REFERENCES stock_issues(reference),
            quantity TEXT NOT NULL, return_date TEXT NOT NULL)""")


def movement_rows(db, receipt):
    return db.execute("""SELECT s.issue_date, 'Выдача', s.reference, p.name, s.quantity, s.reference
        FROM stock_issues s JOIN projects p ON p.id=s.project_id WHERE s.receipt_id=?
        UNION ALL
        SELECT r.return_date, 'Возврат', r.reference, p.name, r.quantity, s.reference
        FROM stock_returns r JOIN stock_issues s ON s.reference=r.issue_ref
        JOIN projects p ON p.id=s.project_id WHERE s.receipt_id=?
        ORDER BY 1,2 DESC,3""", (receipt,receipt)).fetchall()


def positive_quantity(value):
    try:
        amount = Decimal(str(value).replace(",", "."))
    except InvalidOperation:
        raise ValueError("Введите количество числом.") from None
    if not amount.is_finite() or amount <= 0:
        raise ValueError("Количество должно быть больше нуля.")
    if amount > 10**12 or amount.as_tuple().exponent < -12:
        raise ValueError("Количество должно быть в пределах 10¹², до 12 знаков после запятой.")
    return amount



def issue(db, receipt, reference, amount, project, day):
    amount = positive_quantity(amount)
    day = date.fromisoformat(day).isoformat()
    if not reference.strip():
        raise ValueError("Укажите номер выдачи и положительное количество.")
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        supply = db.execute("SELECT quantity,operation_date FROM receipts WHERE id=? AND accepted=1",
                            (receipt,)).fetchone()
        if not supply or not supply[1] or day < supply[1]:
            raise ValueError("Проверьте дату выдачи и подтверждение приёмки.")
        prior = db.execute("SELECT receipt_id,quantity,project_id,issue_date FROM stock_issues WHERE reference=?",
                           (reference,)).fetchone()
        if prior:
            if (prior[0], Decimal(prior[1]), *prior[2:]) != (receipt, amount, project, day):
                raise ValueError("Под этим номером сохранена другая выдача.")
            return
        # Остаток на конец каждого дня после добавления выдачи, включая будущие записи.
        daily = defaultdict(Decimal)
        daily[day] -= amount
        for when, kind, _, _, qty, _ in movement_rows(db, receipt):
            daily[when] += Decimal(qty) if kind == "Возврат" else -Decimal(qty)
        balance = Decimal(str(supply[0]))
        for when in sorted(daily):
            balance += daily[when]
            if balance < 0:
                raise ValueError("Количество превышает остаток партии.")
        if not db.execute("SELECT 1 FROM projects WHERE id=?", (project,)).fetchone():
            raise ValueError("Объект не найден.")
        db.execute("INSERT INTO stock_lots VALUES(?) ON CONFLICT(receipt_id) DO NOTHING", (receipt,))
        db.execute("INSERT INTO stock_issues(reference,receipt_id,quantity,project_id,issue_date) VALUES(?,?,?,?,?)",
                   (reference, receipt, str(amount), project, day))


def return_to_stock(db, receipt, reference, amount, issue_ref, day):
    amount = positive_quantity(amount)
    day = date.fromisoformat(day).isoformat()
    if not reference.strip():
        raise ValueError("Укажите номер возврата.")
    db.execute("PRAGMA foreign_keys=ON")
    with db:
        db.execute("BEGIN IMMEDIATE")
        source = db.execute("SELECT quantity,issue_date FROM stock_issues WHERE reference=? AND receipt_id=?",
                            (issue_ref, receipt)).fetchone()
        if not source or day < source[1]:
            raise ValueError("Проверьте исходную выдачу и дату возврата.")
        prior = db.execute("SELECT issue_ref,quantity,return_date FROM stock_returns WHERE reference=?",
                           (reference,)).fetchone()
        if prior:
            if (prior[0], Decimal(prior[1]), prior[2]) != (issue_ref, amount, day):
                raise ValueError("Под этим номером сохранён другой возврат.")
            return
        returned = sum(Decimal(q) for q, in db.execute(
            "SELECT quantity FROM stock_returns WHERE issue_ref=?", (issue_ref,)))
        if returned + amount > Decimal(source[0]):
            raise ValueError("Возврат превышает остаток по этой выдаче.")
        db.execute("INSERT INTO stock_returns(reference,issue_ref,quantity,return_date) VALUES(?,?,?,?)",
                   (reference,issue_ref,str(amount),day))


def movement_form(action, receipt, choices, unit):
    if not choices:
        return ""
    is_return = action == "return"
    label = "Вернуть на склад" if is_return else "Выдать на объект"
    field, caption = ("issue_ref", "Исходная выдача") if is_return else ("project", "Объект")
    options = "".join(f'<option value="{escape(str(key))}">{escape(text)}</option>' for key,text in choices)
    return f"""<details class="stock-action" name="movement-{receipt}"><summary>{label}</summary>
        <form method="post" action="/warehouse/{action}">
        <input type="hidden" name="receipt" value="{receipt}">
        <label>{caption}<select required name="{field}">{options}</select></label>
        <label>Количество, {escape(unit)}<input required name="amount" type="number" min="0.000000000001" step="any"></label>
        <label>Дата операции<input required name="day" type="date"></label>
        <label>Номер операции<input required name="reference" maxlength="100"></label>
        <button>Сохранить {'возврат' if is_return else 'выдачу'}</button></form></details>"""


def lot_rows(db, purchase=None, scope=None):
    return db.execute("""SELECT r.id,i.name,i.unit,r.quantity,o.name,COALESCE(d.kind,rd.document),
               COALESCE(parent.source_item,i.id),o.id,c.id,original.purchase_id,r.operation_date
        FROM receipts r JOIN items i ON i.id=r.item_id
        LEFT JOIN stock_orders parent ON parent.item_id=i.id
        JOIN items original ON original.id=COALESCE(parent.source_item,i.id)
        LEFT JOIN organizations o ON o.id=r.organization_id
        LEFT JOIN supplier_cards c ON c.item_id=original.id AND c.name_key=o.name_key
        LEFT JOIN receipt_documents rd ON rd.receipt_id=r.id
        LEFT JOIN documents d ON d.purchase_id=i.purchase_id AND d.relative_path=rd.document
        WHERE r.accepted=1 AND (? IS NULL OR i.purchase_id=? OR original.purchase_id=?) AND (? IS NULL OR r.organization_id=?)
        ORDER BY r.id""",(purchase,purchase,purchase,scope if scope!="all" else None,scope))


def view(db, purchase, scope, quantity, table, live=True):
    import stock_orders

    lots = lot_rows(db, purchase, scope)
    cards = []
    journal = []
    active_orders = {}
    item_totals = {}
    for receipt,material,unit,incoming,supplier,document,item,org,card,original_purchase,received_day in lots:
        rows = movement_rows(db, receipt)
        left = defaultdict(Decimal)
        source_names = {}
        for day,kind,ref,obj,q,source in rows:
            left[source] += Decimal(q) if kind == "Выдача" else -Decimal(q)
            source_names[source] = obj
        on_site = sum(left.values())
        remaining = Decimal(str(incoming)) - on_site
        summary = item_totals.setdefault(item, [material,unit,0,0,0])
        summary[2] += remaining
        summary[3] += on_site
        summary[4] += 1
        movements = [(date.fromisoformat(day).strftime("%d.%m.%Y"), kind, ref, obj, quantity(q)+" "+unit)
                     for day,kind,ref,obj,q,_ in reversed(rows)]
        projects = db.execute("SELECT id,name FROM projects ORDER BY name").fetchall()
        sources = [(ref, f"{ref} · {source_names[ref]} · {quantity(q)} {unit}") for ref,q in left.items() if q>0]
        actions = ""
        if live:
            actions = movement_form("issue",receipt,projects if remaining>0 else [],unit)
            actions += movement_form("return",receipt,sources,unit)
        locations = defaultdict(Decimal)
        for ref,q in left.items():
            locations[source_names[ref]] += q
        site_text = " · ".join(f"{name} ({quantity(q)} {unit})" for name,q in locations.items() if q)
        if live and org:
            actions += stock_orders.create_form(receipt,supplier,unit)
        supplier_link = escape(supplier or "Поставщик не указан")
        if card:
            supplier_link = f'<a href="?purchase={original_purchase}&amp;tab=offers#supplier-{card}">{supplier_link}</a>'
        elif org:
            supplier_link = f'<a data-full-nav href="?purchase={purchase}&amp;scope={org}&amp;tab=receipts#activity-{purchase}">{supplier_link}</a>'
        params = {"purchase":purchase,"tab":"warehouse","item":item}
        if scope: params["scope"] = scope
        link = "?" + escape(urlencode(params)) + f"#stock-item-{purchase}-{item}"
        item_link = f'<a class="stock-item-link" href="{link}">{escape(material)}</a>'
        def add_line(day,kind,obj,q):
            cells = (date.fromisoformat(day).strftime("%d.%m.%Y") if day else "—",kind,obj,quantity(q)+" "+unit)
            journal.append((day or "", receipt, kind,
                "<tr><td>"+escape(cells[0])+"</td><td>"+item_link+"</td>"+
                "".join("<td>"+escape(x)+"</td>" for x in cells[1:])+"</tr>"))
        add_line(received_day,"Приёмка",supplier or "—",incoming)
        for day,kind,ref,obj,q,_ in rows:
            add_line(day,kind,obj,q)
        key = (item,org)
        if key not in active_orders:
            active_orders[key] = "".join(stock_orders.controls(db, ident, live, quantity)
                for ident, in db.execute("SELECT id FROM stock_orders WHERE source_item=? AND supplier_id=? ORDER BY id",(item,org)))
        cards.append(f"""<section class="stock-card" id="lot-{purchase}-{receipt}" data-lot="{receipt}" data-stock-item="{item}">
            <div class="stock-heading"><div><small>Партия № {receipt:03} · Поставщик {supplier_link}</small>
            <h3>{escape(material)}</h3><small>{escape(document or "Без накладной")} · Принято {quantity(incoming)} {escape(unit)}</small></div></div>
            <div class="stock-balances"><div><span>На складе</span><strong>{quantity(remaining)} {escape(unit)}</strong></div>
            <div><span>На объекте</span><strong>{quantity(on_site)} {escape(unit)}</strong><small>{escape(site_text)}</small></div></div>
            <div class="stock-actions">{actions}</div>
            <details><summary>Движения партии</summary>{table(("Дата","Операция","Номер","Объект","Количество"),movements)}</details></section>""")
    if not cards:
        return '<section data-pane="warehouse"><p>Складских партий пока нет.</p></section>'
    journal.sort(key=lambda row:row[:3],reverse=True)
    records = "".join(row[3] for row in journal)
    orders = "".join(active_orders.values())
    summaries = "".join(f'<p data-stock-item="{item}"><b>{escape(name)} · всего по партиям</b><br>'
                        f'На складе {quantity(stock)} {escape(unit)} · На объектах {quantity(site)} {escape(unit)}</p>'
                        for item,(name,unit,stock,site,count) in item_totals.items())
    all_link = (f'<a data-full-nav href="?purchase={purchase}&amp;scope=all&amp;tab=warehouse#warehouse-{purchase}">Все поставщики</a>'
                if scope and scope != "all" else "")
    return f"""<section id="warehouse-{purchase}" data-pane="warehouse" class="stock-register">
        <h3>Журнал склада</h3><p class="stock-hint">Выберите материал в журнале, чтобы увидеть остатки, выдачу, возврат и заказ поставщику. {all_link}</p><div class="scroll"><table><thead><tr><th>Дата</th><th>Позиция</th>
        <th>Операция</th><th>Объект / поставщик</th><th>Количество</th></tr></thead><tbody>{records}</tbody></table></div>
        {orders}<div class="stock-drill" hidden><button type="button" data-close-stock>Свернуть остатки</button>
        {summaries}{"".join(cards)}</div></section>"""
