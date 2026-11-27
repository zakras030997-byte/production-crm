"""MCP-адаптер учебной CRM. Использует ту же SQLite и правила записи, что и веб-форма."""
from contextlib import closing, contextmanager
import sqlite3
from decimal import Decimal
from typing import Annotated, Any, Literal
from urllib.parse import urlencode
import offers
import warehouse
import stock_orders
from pydantic import Field
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations
import card_inputs
import supplier_cards as cards
from crm_agent_guide import HUB_TOOLS, LEGACY_TOOLS, MANUAL_ACTIONS, START, Task, WORKFLOWS, workflow_prompt

server = FastMCP("production-crm", instructions=START + " Для сценариев доступен MCP-промпт crm_workflow.")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)
Purchase = Annotated[int, Field(gt=0, description="Номер закупки из crm_business_read.")]
Supplier = Annotated[int, Field(gt=0, description="supplier_id из партий или заказов crm_stock_read.")]
Lot = Annotated[int, Field(gt=0, description="Поле lot из crm_stock_read для конкретной принятой партии.")]
Order = Annotated[int, Field(gt=0, description="Поле order_number из crm_stock_read для заказа на пополнение.")]
Quantity = Annotated[str, Field(description="Положительное количество десятичной строкой в единицах партии или заказа.")]
Day = Annotated[str, Field(description="Дата фактической операции в формате YYYY-MM-DD.", pattern=r"^\d{4}-\d{2}-\d{2}$")]
Reference = Annotated[str, Field(description="Устойчивый номер операции. Сохраняй значение при повторе.", min_length=1)]
Rubles = Annotated[str, Field(description="Сумма в рублях десятичной строкой с точностью до копейки.")]


def connection(readonly=False):
    path = cards.DB
    db = sqlite3.connect(path.as_uri() + ("?mode=ro" if readonly else "?mode=rw"), uri=True)
    db.execute("PRAGMA foreign_keys=ON")
    return db


def require_purchase(db, number):
    if number is not None and not db.execute("SELECT 1 FROM purchases WHERE id=?", (number,)).fetchone():
        raise ValueError("Закупка не найдена. Найди её номер через crm_business_read.")


def browser_url(tab, purchase=None):
    parameters = {"tab": tab}
    if purchase is not None:
        parameters["purchase"] = purchase
    return f"{offers.URL}/?{urlencode(parameters)}"


@server.prompt(name="crm_workflow")
def crm_workflow(task: Task = "overview") -> str:
    """Подсказка агенту по конкретному бизнес-сценарию."""
    return workflow_prompt(task)


@server.tool(annotations=READ)
def crm_agent_context(task: Task = "overview", purchase_number: Purchase | None = None) -> dict[str, Any]:
    """Начни здесь. Получить сценарий работы, права в текущем режиме, инструменты и ссылку на ручное действие."""
    from operator_access import active, admin_only

    with closing(connection(readonly=True)) as db:
        db.execute("BEGIN")
        require_purchase(db, purchase_number)
        mode = "single_admin" if admin_only(db) else "team" if active(db) else "legacy"
    title, read_and_draft_tools, steps, tab = WORKFLOWS[task]
    tools = [name for name in read_and_draft_tools if mode != "legacy" or name != "crm_draft_stock_receipt"]
    legacy_tools = list(LEGACY_TOOLS.get(task, ()))
    if mode == "legacy":
        tools.extend(legacy_tools)
        if task == "receiving":
            steps = ("Найди заказ в crm_stock_read, проверь статус и остаток. После явного поручения "
                     "проведи подтверждённый факт через crm_stock_receive. Для повтора используй ту же накладную.")
    return {"mode": mode, "task": task, "title": title, "purchase_number": purchase_number,
            "steps": steps, "tools": tools, "scenarios": {key: value[0] for key, value in WORKFLOWS.items()},
            "legacy_only_tools": legacy_tools,
            "hub_tools_if_listed": list(HUB_TOOLS.get(task, ())),
            "manual_actions": list(MANUAL_ACTIONS[task]),
            "browser_url": browser_url(tab, purchase_number),
            "policy": ("Записывай подтверждённые операции по явному поручению владельца." if mode == "legacy" else
                       "Агент читает, рассчитывает и готовит черновик. Факты проводит оператор в браузере.")}


@contextmanager
def writing():
    from operator_access import active
    with closing(connection()) as db:
        if active(db):
            raise ValueError("Факты проводит оператор в браузере. Открой crm_agent_context для маршрута и следующего шага.")
        yield db
        path=Path(db.execute("PRAGMA database_list").fetchone()[2])
    from business_views import sync
    try:
        sync(path)
    except (OSError,sqlite3.Error,ValueError) as exc:
        raise ValueError("Операция сохранена в SQLite. Обновление карточки ожидает повтора: "+str(exc)) from exc


@server.tool(annotations=READ)
def crm_list_suppliers(purchase_number: Purchase | None = None) -> dict[str, Any]:
    """Найти поставщиков, условия и выбранное предложение по закупке. Без номера возвращает все позиции и категории. Суммы *_minor в копейках."""
    with closing(connection(readonly=True)) as db:
        db.execute("BEGIN")
        require_purchase(db, purchase_number)
        return cards.catalog(db, purchase_number)


@server.tool(annotations=WRITE)
def crm_add_supplier(supplier: str, approved: Annotated[bool, Field(description="Подтверждение явного поручения владельца.")],
                     item_id: Annotated[int, Field(gt=0, description="item_id позиции из crm_list_suppliers.")] | None = None,
                     contact: str = "", source: str = "", specification: str = "",
                     price: Annotated[str, Field(description="Цена в рублях за единицу.")] = "",
                     shipping: Annotated[str, Field(description="Доставка в рублях за всю партию.")] = "",
                     advance: Annotated[str, Field(description="Аванс в целых процентах от полной стоимости.")] = "",
                     delivery: Annotated[str, Field(description="Дата поставки в формате YYYY-MM-DD.")] = "",
                     category_id: Annotated[int, Field(gt=0, description="id категории из crm_list_suppliers.")] | None = None) -> dict[str, Any]:
    """Добавить карточку поставщика в режиме legacy после согласования. Укажи item_id или category_id. Цену, доставку, аванс и срок передавай вместе. Выбор поставщика выполняется отдельно."""
    if not approved:
        raise ValueError("Для записи нужно утверждение владельца в чате.")
    fields = dict(supplier=supplier, contact=contact, source=source, specification=specification,
                  price=price, shipping=shipping, advance=advance, delivery=delivery)
    with writing() as db:
        if (category_id is None) == (item_id is None):
            raise ValueError("Укажите одно из полей item_id и category_id.")
        if category_id is not None:
            with db:
                db.execute("BEGIN IMMEDIATE")
                ident = cards.save_member(db,category_id,fields)
            return {"card_id":ident,"category_id":category_id,"supplier":supplier.strip()}
        ident = cards.add_card(db,item_id,fields)
        return {"card_id": ident,"item_id":item_id,"supplier":supplier.strip()}


def order_result(db, ident):
    _, org, stage, remaining, purchase, unit, supplier = stock_orders.order_state(db, ident)
    return dict(order_number=purchase, supplier_id=org, supplier=supplier, unit=unit,
                status=stock_orders.STAGES[stage] if remaining else "Принят полностью",
                awaiting=format(remaining, "f"))


def order_by_number(db, number):
    row = db.execute("""SELECT s.id FROM stock_orders s JOIN items i ON i.id=s.item_id
        WHERE i.purchase_id=?""", (number,)).fetchone()
    if not row:
        raise ValueError("Складской заказ с таким номером не найден.")
    return row[0]


@server.tool(annotations=READ)
def crm_stock_read(purchase_number: Purchase | None = None, supplier_id: Supplier | None = None) -> dict[str, Any]:
    """Проверить партии на складе и объекте, доступный возврат, заказы и остаток к приёмке. Фильтруй по закупке или поставщику."""
    with closing(connection(readonly=True)) as db:
        db.execute("BEGIN")
        require_purchase(db, purchase_number)
        if supplier_id is not None and not db.execute("SELECT 1 FROM organizations WHERE id=?", (supplier_id,)).fetchone():
            raise ValueError("Поставщик не найден. Возьми supplier_id из crm_stock_read без фильтра.")
        lots = []
        for lot, material, unit, incoming, supplier, document, item, org, _, root, day in warehouse.lot_rows(db, purchase_number, supplier_id):
            rows = warehouse.movement_rows(db, lot)
            on_site = sum((Decimal(q) if kind=="Выдача" else -Decimal(q)
                           for _,kind,_,_,q,_ in rows), Decimal(0))
            returnable = {}
            for _,kind,ref,_,q,original in rows:
                returnable[original] = returnable.get(original,Decimal(0)) + (Decimal(q) if kind=="Выдача" else -Decimal(q))
            lots.append(dict(lot=lot, source_purchase=root, source_item=item, material=material, unit=unit,
                             supplier=supplier,supplier_id=org, document=document, received_on=day,
                             warehouse=format(Decimal(str(incoming))-on_site,"f"), on_site=format(on_site,"f"),
                             returnable_by_issue={k:format(v,"f") for k,v in returnable.items() if v>0},
                             movements=[dict(date=d,kind=k,reference=r,site=obj,quantity=q,issue_ref=src)
                                        for d,k,r,obj,q,src in rows]))
        orders = [order_result(db, ident) for ident, in db.execute("""SELECT s.id FROM stock_orders s
            JOIN items root ON root.id=s.source_item JOIN items i ON i.id=s.item_id
            WHERE (? IS NULL OR root.purchase_id=? OR i.purchase_id=?) AND (? IS NULL OR s.supplier_id=?)
            ORDER BY s.id""",(purchase_number,purchase_number,purchase_number,supplier_id,supplier_id))]
        return dict(lots=lots, orders=orders, projects=[dict(id=i,name=n) for i,n in db.execute("SELECT id,name FROM projects ORDER BY id")])


@server.tool(annotations=WRITE)
def crm_stock_issue(lot: Lot, quantity: Quantity, project_id: Annotated[int, Field(gt=0, description="id объекта из projects в crm_stock_read.")],
                    day: Day, reference: Reference) -> dict[str, Any]:
    """Записать фактическую выдачу партии на объект в режиме legacy. Сверь остаток и объект через crm_stock_read; номер выдачи сохраняй при повторе."""
    with writing() as db:
        warehouse.issue(db,lot,reference.strip(),quantity,project_id,day)
    return dict(lot=lot,reference=reference.strip())


@server.tool(annotations=WRITE)
def crm_stock_return(lot: Lot, quantity: Quantity, issue_ref: Annotated[str, Field(description="Ключ исходной выдачи из returnable_by_issue.")],
                     day: Day, reference: Reference) -> dict[str, Any]:
    """Записать возврат в исходную партию в режиме legacy. Проверь доступное количество по issue_ref; повторяй с тем же номером возврата."""
    with writing() as db:
        warehouse.return_to_stock(db,lot,reference.strip(),quantity,issue_ref.strip(),day)
    return dict(lot=lot,reference=reference.strip())


@server.tool(annotations=WRITE)
def crm_stock_reorder(lot: Lot, quantity: Quantity,
                      request_key: Annotated[str, Field(min_length=1, description="Устойчивый ключ одного заказа на пополнение.")]) -> dict[str, Any]:
    """Создать внутренний заказ у поставщика партии в режиме legacy. Запись остаётся в CRM. При повторе сохраняй request_key и условия."""
    with writing() as db:
        return order_result(db, stock_orders.create(db,lot,quantity,request_key))


@server.tool(annotations=WRITE)
def crm_stock_order_stage(order_number: Order, status: Literal["В пути", "Ожидает приёмки"]) -> dict[str, Any]:
    """Отметить подтверждённую отправку или прибытие в режиме legacy. Порядок — «В пути», затем «Ожидает приёмки». Остатки меняет отдельная приёмка."""
    with writing() as db:
        ident = order_by_number(db,order_number)
        stock_orders.update(db,ident,{"next":stock_orders.STAGES.index(status)})
        return order_result(db,ident)


@server.tool(annotations=WRITE)
def crm_stock_receive(order_number: Order, quantity: Quantity, waybill: Reference, day: Day) -> dict[str, Any]:
    """Провести полную или частичную приёмку в режиме legacy по факту и накладной. В режиме с операторами используй crm_draft_stock_receipt."""
    with writing() as db:
        ident = order_by_number(db,order_number)
        stock_orders.update(db,ident,dict(amount=quantity,waybill=waybill,day=day))
        return order_result(db,ident)


@server.tool(annotations=WRITE)
def crm_draft_stock_receipt(order_number: Order, quantity: Quantity, waybill: Reference, day: Day,
                            expected_draft: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$",
                                description="Только для согласованной замены. Возьми draft_token из pending_receipt.")] | None = None) -> dict[str, Any]:
    """Подготовить частичную или полную приёмку по складскому заказу. Остатки меняются после подтверждения в CRM. При конфликте перечитай черновик."""
    with closing(connection()) as db:
        result = card_inputs.draft_receipt(db, order_number, waybill, day, quantity, expected_draft)
    return {"order_number": order_number, **result}


@server.tool(annotations=READ)
def crm_business_read(purchase_number: Purchase | None = None,
                      query: Annotated[str, Field(min_length=1, max_length=200,
                          description="Поиск по номеру, названию закупки или объекта. Используй без purchase_number.")] | None = None) -> dict[str, Any]:
    """Найти закупку и её номер. По номеру возвращает объёмы, накладные, платежи со связями, черновик приёмки и сохранённые расчёты."""
    import business_views as views

    with closing(connection(readonly=True)) as db:
        db.execute("BEGIN")
        if purchase_number is None:
            match = query.strip().casefold() if query else ""
            rows = db.execute("""SELECT p.id,p.name,p.status,j.name FROM purchases p
                JOIN projects j ON j.id=p.project_id ORDER BY p.id""")
            if match.isdecimal():
                number = int(match)
                rows = (row for row in rows if row[0] == number)
                match = ""
            return {"purchases": [dict(number=i, name=n, status=s, project=p) for i, n, s, p in rows
                                  if not match or match == str(i) or match in n.casefold() or match in p.casefold()]}
        if query is not None:
            raise ValueError("Передай либо purchase_number для карточки, либо query для поиска.")
        require_purchase(db, purchase_number)
        v=views.purchase_view(db,purchase_number)
        v["obsidian"] = views.obsidian_url(views.filename(db, purchase_number))
        v["browser_url"] = browser_url("receipts", purchase_number)
        v["pending_receipt"] = card_inputs.pending_draft(card_inputs.state(db, purchase_number))
        for material in v["materials"]:
            remainder = max(Decimal(0), Decimal(material["ordered"]) - Decimal(material["accepted"]))
            material["awaiting"] = format(remainder.normalize(), "f")
        v["documents"] = [
            dict(id=i, kind=k, checked=bool(c), reference=p, supplier_id=supplier, date=day,
                 receipt_id=receipt, has_file=bool(file))
            for i, k, c, p, supplier, day, receipt, file in db.execute("""
                SELECT d.id,d.kind,d.checked,d.relative_path,d.organization_id,d.operation_date,
                       COALESCE(e.receipt_id,(SELECT rd.receipt_id FROM receipt_documents rd
                           JOIN items it ON it.id=rd.item_id WHERE it.purchase_id=d.purchase_id
                           AND rd.document=d.relative_path ORDER BY rd.receipt_id LIMIT 1)), f.document_id
                FROM documents d LEFT JOIN crm_document_files f ON f.document_id=d.id
                LEFT JOIN purchase_evidence e ON e.document_id=d.id
                WHERE d.purchase_id=? ORDER BY d.id""", (purchase_number,))]
        v["payments"] = [
            dict(id=i, amount_minor=amount, confirmed=bool(confirmed), supplier_id=supplier, date=day,
                 reference=ref, source_account=source, movement_id=movement)
            for i, amount, confirmed, supplier, day, ref, source, movement in db.execute("""
                SELECT p.id,p.amount_minor,p.confirmed,p.organization_id,p.operation_date,
                       r.reference,m.source_account,m.id FROM payments p
                LEFT JOIN payment_references r ON r.payment_id=p.id
                LEFT JOIN account_movements m ON m.payment_id=p.id
                WHERE p.purchase_id=? ORDER BY p.id""", (purchase_number,))]
        return v


@server.tool(annotations=READ)
def crm_check_purchase_close(purchase_number: Purchase, agreed_total_rub: Rubles) -> dict[str, Any]:
    """Проверить готовность открытой закупки к закрытию по согласованной сумме. Возвращает причину отказа. Статус закупки сохраняется."""
    import purchase_lifecycle

    amount = purchase_lifecycle.minor(agreed_total_rub, allow_zero=True)
    with closing(connection(readonly=True)) as db:
        db.execute("BEGIN")
        require_purchase(db, purchase_number)
        status, = db.execute("SELECT status FROM purchases WHERE id=?", (purchase_number,)).fetchone()
        reason = None
        if status == "Закрыта":
            reason = "Закупка уже закрыта."
        else:
            try:
                purchase_lifecycle.close_checks(db, purchase_number, amount)
            except ValueError as error:
                reason = str(error)
    return {"purchase_number": purchase_number, "status": status, "ready": reason is None,
            "reason": reason, "agreed_total_minor": amount, "browser_url": browser_url("receipts", purchase_number)}


@server.tool(annotations=WRITE)
def crm_link_receipt_file(receipt_id: Annotated[int, Field(gt=0, description="Номер приёмки из карточки или lot из crm_stock_read.")],
                          document_id: Annotated[int, Field(gt=0, description="id накладной из documents в crm_business_read.")]) -> dict[str, Any]:
    """Связать уже загруженную накладную с приёмкой того же заказа и поставщика в режиме legacy. Загрузка файла выполняется в браузере."""
    from receipt_files import bind, ready
    with writing() as db:
        if not ready(db): raise ValueError("Локальное хранилище файлов ещё не подключено.")
        with db:
            db.execute("BEGIN IMMEDIATE")
            bind(db,receipt_id,document_id)
    return {"receipt_id":receipt_id,"document_id":document_id}


@server.tool(annotations=READ)
def crm_accounts_read() -> dict[str, Any]:
    """Сверить счета предприятия и их журнал операций. Суммы *_minor в копейках, остаток рассчитан по внесённым движениям."""
    from business_accounts import state
    with closing(connection(readonly=True)) as db:
        db.execute("BEGIN")
        return state(db)


@server.tool(annotations=WRITE)
def crm_account_create(name: str) -> dict[str, Any]:
    """Завести рублёвый счёт внутреннего учёта в режиме legacy. Повтор по названию возвращает прежний ID."""
    from business_accounts import create
    with writing() as db:
        return {"account_id":create(db,name)}


@server.tool(annotations=WRITE)
def crm_account_movement(reference: Reference, day: Day, amount_rub: Rubles,
                         source_account: Annotated[int, Field(gt=0, description="id счёта списания из crm_accounts_read.")] | None = None,
                         target_account: Annotated[int, Field(gt=0, description="id счёта зачисления из crm_accounts_read.")] | None = None,
                         payment_id: Annotated[int, Field(gt=0, description="id подтверждённой оплаты из crm_business_read.")] | None = None) -> dict[str, Any]:
    """Учесть состоявшийся расход, приход или перевод в режиме legacy. Для расхода укажи счёт списания, для прихода — зачисления, для перевода — оба. Повторяй с тем же номером."""
    from business_accounts import record
    with writing() as db:
        return {"movement_id":record(db,reference,day,amount_rub,source_account,target_account,payment_id)}


if __name__ == "__main__":
    server.run()
