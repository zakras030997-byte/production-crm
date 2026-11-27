"""Предложения и выбор в локальной учебной базе производственной CRM."""
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from html import escape
import os

HOST = "127.0.0.1"
PORT = int(os.environ.get("CRM_PORT", "18765"))
URL = f"http://{HOST}:{PORT}"


def delivered_total(amount, price, shipping):
    return (Decimal(str(amount)) * price + shipping).quantize(Decimal(1), rounding=ROUND_HALF_UP)


def select_offer(db, offer_id):
    with db:
        db.execute("BEGIN IMMEDIATE")
        item = db.execute("SELECT item_id FROM supplier_cards WHERE id=? AND unit_minor IS NOT NULL", (offer_id,)).fetchone()
        if item is None:
            raise ValueError("Предложение отсутствует")
        db.execute("UPDATE supplier_cards SET selected=0 WHERE item_id=? AND selected=1", item)
        db.execute("UPDATE supplier_cards SET selected=1 WHERE id=?", (offer_id,))
    return item[0]


def entry_form(item_id, unit, category_fields=None):
    fields = (("supplier","Название поставщика","text"), ("contact","Контакт","text"),
              ("source","Источник предложения","text"), ("specification","Спецификация","text"),
              ("price",f"Цена за {unit}, ₽","number"), ("shipping","Доставка всей партии, ₽","number"),
              ("advance","Аванс от итога, %","number"), ("delivery","Поставка на объект","date"))
    inputs = []
    for key,label,kind in fields:
        attrs = {'supplier':'required', 'price':'min="0.01" step="0.01"', 'shipping':'min="0" step="0.01"',
                 'advance':'min="0" max="100" step="1"'}.get(key,'')
        inputs.append(f'<label>{escape(label)}<input name="{key}" type="{kind}" maxlength="500" {attrs}></label>')
    action = "/directory/member-add" if category_fields is not None else "/suppliers/add"
    context = category_fields if category_fields is not None else f'<input type="hidden" name="item_id" value="{item_id}">'
    return f"""<details class="entry"><summary aria-label="Добавить поставщика">＋ Поставщик</summary>
        <form method="post" action="{action}">{context}
        <p>Можно начать с названия. Для сравнения заполните все четыре условия поставки.</p>
        <div class="fields">{''.join(inputs)}</div><button>Сохранить карточку</button></form></details>"""


def comparison(db, purchase_id, live, money, quantity):
    sections = []
    items = db.execute("""SELECT id,name,unit,ordered FROM items WHERE purchase_id=?
        ORDER BY EXISTS(SELECT 1 FROM supplier_cards WHERE item_id=items.id) DESC,id""",(purchase_id,))
    for item_id, name, unit, amount in items:
        anchor = f"offers-{item_id}"
        cards = []
        rows = db.execute("""SELECT c.id,supplier,specification,contact,source,unit_minor,shipping_minor,
                             advance_pct,delivery,selected,o.id FROM supplier_cards c JOIN organizations o ON o.name_key=c.name_key WHERE item_id=? ORDER BY c.id""",(item_id,))
        for card_id,supplier,spec,contact,source,price,shipping,percent,delivery,selected,org_id in rows:
            detail = '<p class="meta">Ожидаются условия поставки</p>'
            action = ''
            if price is not None:
                total = delivered_total(amount, price, shipping)
                advance = (total * percent / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
                detail = f"""<p class="price">{money(total)}</p><small>вся партия с доставкой</small>
                    <dl><dt>Цена за {escape(unit)}</dt><dd>{money(price)}</dd><dt>Доставка</dt><dd>{money(shipping)}</dd>
                    <dt>Аванс от итога</dt><dd>{percent}% · {money(advance)}</dd>
                    <dt>Поставка на объект</dt><dd>{date.fromisoformat(delivery):%d.%m.%Y}</dd></dl>"""
                if selected:
                    action = '<strong class="chosen">✓ Поставщик выбран</strong>'
                elif live:
                    action = f'<form method="post" action="/choose"><button name="offer" value="{card_id}">Выбрать поставщика</button></form>'
            meta = "".join(f'<p class="meta">{label}{escape(value)}</p>' for label,value in
                           (("",spec),("Контакт: ",contact),("Источник: ",source)) if value)
            cards.append(f"""<div id="supplier-{card_id}" class="offer{' selected' if selected else ''}"><h4>{escape(supplier)}</h4>
                      {meta}{detail}{action}<a class="view-ops" href="{'' if live else URL+'/' }?purchase={purchase_id}&amp;scope={org_id}#activity-{purchase_id}">Смотреть операции</a></div>""")
        sections.append(f"""<section class="comparison" id="{anchor}"><h3>Предложения поставщиков · {escape(name)}</h3>
            <p class="meta">{quantity(amount)} {escape(unit)} · <a href="{'' if live else URL+'/'}?purchase={purchase_id}&amp;scope=all#activity-{purchase_id}">Смотреть всех</a></p><div class="offers">{''.join(cards)}</div></section>""")
    return "".join(sections)
