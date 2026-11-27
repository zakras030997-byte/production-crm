from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from html import escape

import offers
import supplier_cards


def migrate(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='supplier_categories'").fetchone():
            return
        db.execute("""CREATE TABLE supplier_categories(id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,name_key TEXT NOT NULL UNIQUE,unit TEXT NOT NULL)""")
        db.execute("""CREATE TABLE directory_offers(id INTEGER PRIMARY KEY AUTOINCREMENT,
            category_id INTEGER NOT NULL REFERENCES supplier_categories(id) ON DELETE CASCADE,
            name_key TEXT NOT NULL,supplier TEXT NOT NULL,contact TEXT NOT NULL,source TEXT NOT NULL,specification TEXT NOT NULL,
            unit_minor INTEGER,shipping_minor INTEGER,advance_pct INTEGER,delivery TEXT, UNIQUE(category_id,name_key))""")
        for item,name,unit in db.execute("SELECT id,name,unit FROM items ORDER BY id"):
            db.execute("INSERT OR IGNORE INTO supplier_categories(name,name_key,unit) VALUES(?,?,?)",(name,name.casefold(),unit))
            db.execute("""INSERT OR IGNORE INTO directory_offers(category_id,name_key,supplier,contact,source,specification,
                unit_minor,shipping_minor,advance_pct,delivery)
                SELECT g.id,c.name_key,c.supplier,c.contact,c.source,c.specification,c.unit_minor,c.shipping_minor,c.advance_pct,c.delivery
                FROM supplier_cards c JOIN supplier_categories g ON g.name_key=? AND g.unit=? WHERE c.item_id=?""",(name.casefold(),unit,item))
        db.execute("INSERT OR IGNORE INTO supplier_categories(name,name_key,unit) VALUES('Провода','провода','м')")


def matching_items(db,purchase,name,unit):
    return [(i,q) for i,n,u,q in db.execute("SELECT id,name,unit,ordered FROM items WHERE purchase_id=?",(purchase,))
            if n.casefold()==name.casefold() and u==unit]


def change(db, action, fields):
    purchase=int(fields["purchase"])
    with db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM purchases WHERE id=?",(purchase,)).fetchone():
            raise ValueError("Закупка не найдена.")
        if action=="category-add":
            name=" ".join(fields.get("name","").split())
            unit=fields.get("unit","").strip()
            if not name or not unit or len(name)>100 or len(unit)>20:
                raise ValueError("Введите название категории и единицу измерения.")
            db.execute("INSERT INTO supplier_categories(name,name_key,unit) VALUES(?,?,?) ON CONFLICT(name_key) DO NOTHING",
                       (name,name.casefold(),unit))
            category,existing_unit=db.execute("SELECT id,unit FROM supplier_categories WHERE name_key=?",(name.casefold(),)).fetchone()
            if unit!=existing_unit:
                raise ValueError("У категории уже указана другая единица измерения.")
        else:
            category=int(fields["category"])
            group=db.execute("SELECT name,unit FROM supplier_categories WHERE id=?",(category,)).fetchone()
            if not group:
                raise ValueError("Категория удалена.")
            if action=="category-remove":
                db.execute("DELETE FROM supplier_categories WHERE id=?",(category,))
                category=0
            elif action=="member-add":
                supplier_cards.save_member(db,category,fields)
            else:
                member=int(fields["member"])
                row=db.execute("""SELECT name_key,supplier,contact,source,specification,unit_minor,shipping_minor,advance_pct,delivery
                            FROM directory_offers WHERE category_id=? AND id=?""",(category,member)).fetchone()
                if not row:
                    raise ValueError("Карточка удалена из категории.")
                if action=="member-remove":
                    db.execute("DELETE FROM directory_offers WHERE id=?",(member,))
                elif action=="choose":
                    if row[5] is None:
                        raise ValueError("Для выбора нужны условия предложения.")
                    matches=matching_items(db,purchase,*group)
                    if matches:
                        item=int(fields.get("item",matches[0][0] if len(matches)==1 else 0))
                        if item not in dict(matches):
                            raise ValueError("Проверьте позицию закупки.")
                    else:
                        try:
                            count=Decimal(fields.get("quantity","").replace(",","."))
                            if not count.is_finite() or count<=0 or count>10**9 or count.as_tuple().exponent < -6:
                                raise ValueError
                        except (InvalidOperation,ValueError):
                            raise ValueError("Введите положительное количество, до шести знаков после запятой.") from None
                        item=db.execute("INSERT INTO items(purchase_id,name,unit,ordered) VALUES(?,?,?,?)",
                                        (purchase,*group,float(count))).lastrowid
                    values=dict(zip(("supplier","contact","source","specification"),row[1:5]))
                    card=supplier_cards.store_offer(db,item,values,row[0],row[5:])
                    db.execute("UPDATE supplier_cards SET selected=0 WHERE item_id=? AND selected=1",(item,))
                    db.execute("UPDATE supplier_cards SET selected=1 WHERE id=?",(card,))
                    org=db.execute("SELECT id FROM organizations WHERE name_key=?",(row[0],)).fetchone()[0]
                    return f"/?purchase={purchase}&scope={org}&tab=directory&category={category}"
                else:
                    raise ValueError("Неизвестное действие.")
    return f"/?purchase={purchase}&tab=directory&category={category}"


def hidden(fields):
    return "".join(f'<input type="hidden" name="{k}" value="{int(v)}">' for k,v in fields.items())


def form(action, fields, body, confirm=""):
    prompt=f' onsubmit="return confirm(\'{confirm}\')"' if confirm else ""
    return f'<form method="post" action="/directory/{action}"{prompt}>{hidden(fields)}{body}</form>'


def view(db,purchase,live,money,quantity):
    groups=db.execute("SELECT id,name,unit FROM supplier_categories ORDER BY name").fetchall()
    tabs=[]
    panels=[]
    base={"purchase":purchase}
    for category,name,unit in groups:
        fields={**base,"category":category}
        members=db.execute("""SELECT id,supplier,contact,source,specification,unit_minor,shipping_minor,advance_pct,delivery,name_key
             FROM directory_offers WHERE category_id=? ORDER BY supplier""",(category,)).fetchall()
        tabs.append(f'<button type="button" data-group="{category}">{escape(name)} <small>{len(members)}</small></button>')
        matches=matching_items(db,purchase,name,unit)
        cards=[]
        for member,supplier,contact,source,spec,price,shipping,advance,delivery,key in members:
            identity={**fields,"member":member}
            detail="".join(f'<p class="meta">{label}{escape(value)}</p>' for label,value in
                           (("",spec),("Контакт: ",contact),("Источник: ",source)) if value)
            choose=""
            if price is None:
                detail+='<p>Условия поставки уточняются</p>'
            else:
                detail+=f'<p class="price">{money(price)} / {escape(unit)}</p><p>Доставка {money(shipping)} · аванс {advance}%</p><p>Дата поставки {escape(delivery)}</p>'
                if len(matches)==1:
                    item,qty=matches[0]
                    total=offers.delivered_total(qty,price,shipping)
                    upfront=(total*advance/100).quantize(Decimal(1),rounding=ROUND_HALF_UP)
                    detail+=f'<p><b>За {quantity(qty)} {escape(unit)} с доставкой — {money(total)}</b><br>Аванс {money(upfront)}</p>'
                if matches:
                    for item,qty in matches:
                        chosen=db.execute("SELECT 1 FROM supplier_cards WHERE item_id=? AND name_key=? AND selected=1",(item,key)).fetchone()
                        if chosen:
                            choose+='<strong class="chosen">✓ Выбран для закупки</strong>'
                        elif live:
                            choose+=form("choose",{**identity,"item":item},f'<button>Выбрать для {quantity(qty)} {escape(unit)}</button>')
                elif live:
                    choose=form("choose",identity,f'<label>Количество, {escape(unit)} <input required type="number" name="quantity" min="0.000001" step="any"></label><button>Добавить позицию и выбрать</button>')
            remove=form("member-remove",identity,'<button class="remove">Убрать из категории</button>',"Убрать карточку из справочника?") if live else ""
            cards.append(f'<div class="offer"><h4>{escape(supplier)}</h4>{detail}{choose}{remove}</div>')
        tools=""
        if live:
            tools=offers.entry_form(category,unit,category_fields=hidden(fields))
            tools+=form("category-remove",fields,'<button class="danger">Удалить категорию</button>',"Удалить категорию вместе с её карточками в справочнике? История закупок сохранится.")
        panels.append(f'<section data-group-panel="{category}"><h4>{escape(name)}</h4><div class="dir-tools">{tools}</div><div class="offers">{"".join(cards) or "<p>Поставщиков пока нет.</p>"}</div></section>')
    add=""
    if live:
        add='<details class="entry"><summary aria-label="Добавить категорию">＋ Категория</summary>'+form("category-add",base,
            '<div class="fields"><label>Категория<input required name="name" maxlength="100"></label><label>Ед. измерения<input required name="unit" maxlength="20" placeholder="м, т, шт."></label></div><button>Создать</button>')+'</details>'
    return f'<section data-pane="directory"><h3>Поставщики по категориям</h3><div class="category-tabs">{"".join(tabs)}</div>{add}{"".join(panels)}</section>'
