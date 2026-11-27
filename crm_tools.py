"""Формы ручного доступа к расчётам хаба в контексте открытой закупки."""
from datetime import date
from decimal import Decimal, InvalidOperation
from html import escape
import json
import os
from pathlib import Path
import offers
import subprocess
from threading import BoundedSemaphore

ROOT = Path(__file__).resolve().parent
from sys import executable
TITLES = {
    "supplier":"Сравнить поставщиков", "crm_stock_read":"Остатки по закупке",
    "discount":"Скидка и прибыль", "price":"Результат месяца", "cash":"Прогноз кассы",
    "route":"Учебный маршрут", "telegram":"Разбор текста заказа", "catalog":"Команды хаба для агента",
}
SLOTS = BoundedSemaphore(3)


def field(name, title, kind="number", value="", required=True):
    attrs = 'step="any"' if kind=="number" else ""
    return (f'<label>{title}<input name="{name}" type="{kind}" {attrs} value="{escape(str(value))}" '
            f'{"required" if required else ""}></label>')


def enabled():
    return bool(os.environ.get("CRM_CALCULATOR_COMMAND"))


def panel(db, purchase, live, scope):
    if not enabled():
        return ""
    if not live:
        return f'<section data-pane="tools"><a href="{offers.URL}/?purchase={purchase}&amp;tab=tools">Открыть инструменты в CRM</a></section>'
    scope = int(scope) if scope and scope!="all" else None

    def form(tool, body, action):
        supplier = f'<input type="hidden" name="scope" value="{scope}">' if scope and tool=="crm_stock_read" else ""
        return f'''<form method="post" action="/tools/run" class="hub-form">
            <input type="hidden" name="purchase" value="{purchase}"><input type="hidden" name="tool" value="{tool}">{supplier}
            {body}<button>{action}</button><div role="status" class="hub-result" aria-live="polite"></div></form>'''

    comparisons=[]
    for item, material, unit, qty in db.execute("SELECT id,name,unit,ordered FROM items WHERE purchase_id=? ORDER BY id",(purchase,)):
        rows=db.execute("""SELECT id,supplier FROM supplier_cards WHERE item_id=?
            AND unit_minor IS NOT NULL ORDER BY id""",(item,)).fetchall()
        if len(rows)<2:
            continue
        fields=f'<p>{escape(material)} · {qty:g} {escape(unit)} с доставкой</p>'
        for i,label in enumerate(("Первое предложение","Второе предложение")):
            options="".join(f'<option value="{ident}" {"selected" if k==i else ""}>{escape(name)}</option>'
                            for k,(ident,name) in enumerate(rows))
            fields+=f'<label>{label}<select name="offer{i}">{options}</select></label>'
        comparisons.append(form("supplier",fields,"Сравнить предложения"))
    inputs = dict(
        crm_stock_read='<p>Партии, остатки на объекте и ожидаемые поставки'+(' выбранного поставщика.' if scope else ' по всей закупке.')+'</p>',
        discount=field("quantity","Количество")+field("unit_price","Цена за единицу, ₽")+field("unit_cost","Себестоимость единицы, ₽")+field("discount_percent","Скидка, %","number","0"),
        price=field("quantity","Объём продаж за месяц, шт.")+field("unit_price","Цена единицы, ₽")+field("unit_cost","Себестоимость единицы, ₽"),
        cash=field("startDate","Первый день прогноза","date",date.today().isoformat())+field("openingBalance","Остаток на начало, ₽")+
             '<label>Плановые операции, по одной на строку<textarea name="operations" placeholder="2026-11-24 +15000&#10;2026-11-25 -5000"></textarea></label>',
        route='<label>Точки учебной карты по порядку<input required name="stops" value="depot, alpha, beta"></label><small>Доступны depot, alpha, beta, gamma. Для возврата добавьте depot в конец.</small>',
        telegram='<label>Текст входящего заказа<textarea required name="text" maxlength="8000"></textarea></label><small>Разбор создаёт предварительный результат на экране. Отправка в Telegram выполняется отдельно.</small>',
        catalog='<p>Список команд текущего MCP-сеанса.</p>',
    )
    for name in ("discount","price"):
        inputs[name]+=field("commission_percent","Комиссия, %","number","0")+field("fixed_expenses","Прочие расходы, ₽","number","0")
    buttons={"crm_stock_read":"Показать остатки","telegram":"Разобрать текст","catalog":"Загрузить список"}
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='calculation_purchases'").fetchone():
        unbound=db.execute("""SELECT v.source,v.version,v.status,v.result FROM calculation_versions v
            LEFT JOIN calculation_purchases p USING(operation_id) WHERE p.operation_id IS NULL AND
            v.version=(SELECT max(x.version) FROM calculation_versions x WHERE x.operation_id=v.operation_id)
            ORDER BY v.created_at DESC LIMIT 10""").fetchall()
        if unbound:
            lines=[]
            for src,ver,status,raw in unbound:
                result=json.loads(raw)
                brief=result.get("monthly_result",result.get("result_after_expenses"))
                value=f" · {escape(str(brief))} ₽" if brief is not None else ""
                lines.append(f"<li>{escape(src)} · v{ver} · {escape(status)}{value}</li>")
            inputs["catalog"]+="<p>Последние общие расчёты без привязки к закупке</p><ul>"+"".join(lines)+"</ul>"
    cards=[]
    for name,title in TITLES.items():
        if name=="supplier":
            body="".join(comparisons) or '<p>Для сравнения нужны два заполненных предложения по одной позиции этой закупки.</p><button type="button" data-tab="offers">К предложениям</button>'
        else:
            body=form(name,inputs[name],buttons.get(name,"Рассчитать"))
        cards.append(f'<details class="hub-tool" name="hub-{purchase}"><summary>{title}</summary>{body}</details>')
    return f'<section data-pane="tools" class="hub-pane" id="tools-{purchase}"><h3>Инструменты закупки № {purchase:03}</h3>{"".join(cards)}</section>'


def arguments(db, name, purchase, fields):
    if not db.execute("SELECT 1 FROM purchases WHERE id=?",(purchase,)).fetchone():
        raise ValueError("Закупка не найдена.")
    if name == "catalog":
        return {}
    if name == "supplier":
        rows=db.execute("""SELECT i.id,i.name,i.ordered,c.supplier,c.unit_minor,c.shipping_minor,c.delivery,c.advance_pct
            FROM supplier_cards c JOIN items i ON i.id=c.item_id
            WHERE i.purchase_id=? AND c.unit_minor IS NOT NULL AND c.id IN (?,?) ORDER BY c.id""",
            (purchase,fields["offer0"],fields["offer1"])).fetchall()
        if len(rows)!=2 or rows[0][0]!=rows[1][0]:
            raise ValueError("Выберите двух разных поставщиков одной позиции этой закупки.")
        return {"arguments":dict(product=rows[0][1],quantity=str(rows[0][2]),offers=[
            dict(supplier=r[3],unit_price_rub=str(Decimal(r[4])/100),delivery_rub=str(Decimal(r[5])/100),delivery_date=r[6]) for r in rows])}
    if name == "crm_stock_read":
        result={"purchase_number":purchase}
        if fields.get("scope"):
            result["supplier_id"]=int(fields["scope"])
        return result
    if name in ("price","discount"):
        keys=["quantity","unit_price","unit_cost","fixed_expenses","commission_percent"]
        if name=="discount":
            keys.append("discount_percent")
        data={k:fields[k].replace(",",".") for k in keys}
    elif name=="cash":
        ops=[]
        for line in fields.get("operations","").splitlines():
            if not line.strip():
                continue
            parts=line.split()
            if len(parts)!=2 or parts[1][0] not in "+-":
                raise ValueError("Введите дату и сумму со знаком, например 2026-11-25 -5000.")
            day,amount=parts
            ops.append(dict(date=date.fromisoformat(day).isoformat(),kind="income" if amount[0]=="+" else "expense",amount=amount[1:].replace(",",".")))
        data=dict(startDate=fields["startDate"],openingBalance=fields["openingBalance"].replace(",","."),operations=ops)
    elif name=="route":
        data={"stop_ids":[s.strip() for s in fields["stops"].split(",")]}
    elif name=="telegram":
        data={"text":fields["text"]}
    else:
        raise ValueError("Такой команды на вкладке нет.")
    return {"arguments":data}


def call(name, args):
    if not enabled():
        raise ValueError("Расчётный MCP-сервер не настроен.")
    if not SLOTS.acquire(blocking=False):
        raise ValueError("Все три канала расчёта заняты. Повторите запрос через несколько секунд.")
    try:
        proc=subprocess.run([executable,"-B",str(ROOT/"hub_client.py")],input=json.dumps([name,args]),
                            text=True,capture_output=True,timeout=35)
        if proc.returncode:
            raise ValueError("Не удалось подключиться к локальному MCP-серверу.")
        value=json.loads(proc.stdout)
        if "error" in value:
            raise ValueError(value["error"])
        return value["result"]
    except (OSError,subprocess.TimeoutExpired,json.JSONDecodeError) as exc:
        raise ValueError("Хаб не ответил. Проверьте локальное подключение и повторите запрос.") from exc
    finally:
        SLOTS.release()


def amount(v):
    try:
        return format(Decimal(str(v)).normalize(),"f").replace(".",",")
    except InvalidOperation:
        return str(v)


def summary(name,r):
    if name=="catalog":
        return [f"Доступно команд: {len(r)}",*sorted(r)]
    if name=="supplier":
        return [f"{o['supplier']} · {amount(o['total_rub'])} ₽ с доставкой · {o['delivery_date']}" for o in r["offers"]]
    if name=="discount":
        return [f"Цена со скидкой · {amount(r['unit_price_after_discount'])} ₽",f"Выручка · {amount(r['revenue'])} ₽",f"После расходов · {amount(r['result_after_expenses'])} ₽"]
    if name=="price":
        point=r.get("break_even_units")
        return [f"Результат месяца · {amount(r['monthly_result'])} ₽",f"Выручка · {amount(r['revenue'])} ₽",
                f"Безубыточность · {point} шт." if point is not None else "Безубыточность при этих условиях недостижима"]
    if name=="cash":
        return [f"Минимальный остаток · {amount(r['minimumBalance'])} ₽ ({r['minimumDate']})",
                *[f"{w['start']} — {w['end']} · на конец недели {amount(w['closing'])} ₽" for w in r['weeks']]]
    if name=="route":
        return [" → ".join(r["stop_order"]),f"Расстояние · {amount(r['total_distance']['value'])} м",f"Время движения · {amount(r['total_driving_time']['value'])} с"]
    if name=="telegram":
        return [r["status"],*[f"{i['name']} {i['amount']} {i['unit']}".strip() for i in r["items"]], *filter(None,[r["day"],r["address"]]), *r['questions']]
    return [*[f"Партия № {i['lot']:03} · {i['material']} · {i['supplier'] or 'поставщик не указан'} · склад {amount(i['warehouse'])} {i['unit']} · объект {amount(i['on_site'])} {i['unit']}" for i in r['lots']],
            *[f"Заказ № {o['order_number']:03} · {o['status']} · к приёмке {amount(o['awaiting'])} {o['unit']}" for o in r['orders']]] or ["По выбранной закупке партий и заказов пока нет."]
