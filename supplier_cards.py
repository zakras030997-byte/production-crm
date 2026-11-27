"""Карточки поставщиков по позициям закупки, общие для CRM и MCP."""
from datetime import date
from decimal import Decimal, InvalidOperation
import sqlite3

from settings import DATABASE as DB
FIELDS = ("supplier", "contact", "source", "specification", "price", "shipping", "advance", "delivery")


def setup(db):
    with db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='supplier_cards'").fetchone():
            return
        db.execute("""CREATE TABLE supplier_cards (
            id INTEGER PRIMARY KEY AUTOINCREMENT, item_id INTEGER NOT NULL REFERENCES items(id),
            supplier TEXT NOT NULL, name_key TEXT NOT NULL, contact TEXT NOT NULL DEFAULT '',
            source TEXT NOT NULL DEFAULT '', specification TEXT NOT NULL DEFAULT '',
            unit_minor INTEGER CHECK(unit_minor>0), shipping_minor INTEGER CHECK(shipping_minor>=0),
            advance_pct INTEGER CHECK(advance_pct BETWEEN 0 AND 100), delivery TEXT,
            selected INTEGER NOT NULL DEFAULT 0 CHECK(selected IN(0,1)),
            CHECK((unit_minor IS NULL AND shipping_minor IS NULL AND advance_pct IS NULL AND delivery IS NULL AND selected=0)
               OR (unit_minor IS NOT NULL AND shipping_minor IS NOT NULL AND advance_pct IS NOT NULL AND delivery IS NOT NULL)),
            UNIQUE(item_id,name_key))""")
        db.execute("CREATE UNIQUE INDEX one_choice_per_material ON supplier_cards(item_id) WHERE selected=1")
        rows = db.execute("""SELECT id,item_id,supplier,specification,unit_minor,shipping_minor,advance_pct,delivery,selected
                             FROM supplier_offers""").fetchall()
        for ident, item, name, *terms in rows:
            db.execute("""INSERT INTO supplier_cards(id,item_id,supplier,name_key,source,specification,unit_minor,
                shipping_minor,advance_pct,delivery,selected) VALUES(?,?,?,?,'Учебное предложение',?,?,?,?,?,?)""",
                (ident, item, name, name.casefold(), *terms))
        db.execute("DROP TABLE supplier_offers")


def number(raw, factor, maximum):
    try:
        value = Decimal(str(raw).replace(",", "."))
        if not value.is_finite() or value < 0 or value > maximum or value * factor != (value * factor).to_integral_value():
            raise ValueError
        return int(value * factor)
    except (InvalidOperation, ValueError, OverflowError):
        raise ValueError("Проверьте цены в рублях и аванс в целых процентах.") from None


def parse_offer(fields):
    values = {k: fields.get(k, "").strip() for k in FIELDS}
    if not values["supplier"] or any(len(v) > 500 for v in values.values()):
        raise ValueError("Заполните название. Длина каждого поля — до 500 символов.")
    terms = [values[k] for k in ("price", "shipping", "advance", "delivery")]
    if any(terms):
        if not all(terms):
            raise ValueError("Для сравнения укажите цену, доставку, аванс и дату поставки либо оставьте все четыре поля пустыми.")
        price, shipping = [number(v, 100, 10**12) for v in terms[:2]]
        if price == 0:
            raise ValueError("Цена должна быть больше нуля.")
        try:
            delivery = date.fromisoformat(terms[3]).isoformat()
        except ValueError:
            raise ValueError("Укажите дату поставки в формате ГГГГ-ММ-ДД.") from None
        terms = (price, shipping, number(terms[2], 1, 100), delivery)
    else:
        terms = (None,) * 4
    key = " ".join(values["supplier"].casefold().split())
    return values, key, terms


def save_member(db,category,fields):
    if not db.execute("SELECT 1 FROM supplier_categories WHERE id=?", (category,)).fetchone():
        raise ValueError("Категория удалена.")
    values,key,terms=parse_offer(fields)
    data=(values["supplier"],values["contact"],values["source"],values["specification"],*terms)
    old=db.execute("""SELECT supplier,contact,source,specification,unit_minor,shipping_minor,advance_pct,delivery
        FROM directory_offers WHERE category_id=? AND name_key=?""",(category,key)).fetchone()
    if old:
        if any(a and b and a!=b for a,b in zip(old[1:4],data[1:4])) or (old[4] and data[4] and old[4:]!=data[4:]):
            raise ValueError("У карточки уже есть другие условия. Проверьте название и значения.")
        meta=[b or a for a,b in zip(old[1:4],data[1:4])]
        accepted_terms=data[4:] if data[4] else old[4:]
        db.execute("""UPDATE directory_offers SET contact=?,source=?,specification=?,unit_minor=?,shipping_minor=?,
            advance_pct=?,delivery=? WHERE category_id=? AND name_key=?""",(*meta,*accepted_terms,category,key))
    else:
        db.execute("""INSERT INTO directory_offers(category_id,name_key,supplier,contact,source,specification,
            unit_minor,shipping_minor,advance_pct,delivery) VALUES(?,?,?,?,?,?,?,?,?,?)""",(category,key,*data))
    return db.execute("SELECT id FROM directory_offers WHERE category_id=? AND name_key=?", (category,key)).fetchone()[0]


def add_card(db, item_id, fields):
    values, key, terms = parse_offer(fields)
    with db:
        db.execute("BEGIN IMMEDIATE")
        card = store_offer(db, item_id, values, key, terms)
        # Каталог может быть удалён владельцем. Добавление в закупку не восстанавливает категорию.
        item = db.execute("SELECT name,unit FROM items WHERE id=?", (item_id,)).fetchone()
        category = db.execute("SELECT id FROM supplier_categories WHERE name_key=? AND unit=?",
                              (item[0].casefold(),item[1])).fetchone()
        if category:
            db.execute("""INSERT INTO directory_offers(category_id,name_key,supplier,contact,source,specification,
                unit_minor,shipping_minor,advance_pct,delivery)
                SELECT ?,name_key,supplier,contact,source,specification,unit_minor,shipping_minor,advance_pct,delivery
                FROM supplier_cards WHERE id=?
                ON CONFLICT(category_id,name_key) DO UPDATE SET
                contact=excluded.contact,source=excluded.source,specification=excluded.specification,
                unit_minor=excluded.unit_minor,shipping_minor=excluded.shipping_minor,
                advance_pct=excluded.advance_pct,delivery=excluded.delivery""",(category[0],card))
        return card


def store_offer(db, item_id, values, key, terms):
    if not db.execute("SELECT 1 FROM items WHERE id=?", (item_id,)).fetchone():
        raise ValueError("Позиция закупки не найдена.")
    db.execute("INSERT INTO organizations(name_key,name) VALUES(?,?) ON CONFLICT(name_key) DO NOTHING",
               (key,values["supplier"]))
    old = db.execute("""SELECT id,contact,source,specification,unit_minor,shipping_minor,advance_pct,delivery
                        FROM supplier_cards WHERE item_id=? AND name_key=?""", (item_id, key)).fetchone()
    meta = [values[k] for k in ("contact", "source", "specification")]
    if old:
        if any(a and b and a != b for a,b in zip(meta,old[1:4])) or (terms[0] and old[4] and tuple(old[4:]) != terms):
            raise ValueError("У поставщика уже есть карточка с другими условиями. Сначала сверьте существующую запись.")
        merged = [new or prior for new,prior in zip(meta,old[1:4])]
        merged_terms = terms if terms[0] is not None else old[4:]
        db.execute("""UPDATE supplier_cards SET contact=?,source=?,specification=?,unit_minor=?,shipping_minor=?,
                   advance_pct=?,delivery=? WHERE id=?""", (*merged,*merged_terms,old[0]))
        return old[0]
    return db.execute("""INSERT INTO supplier_cards(item_id,supplier,name_key,contact,source,specification,
        unit_minor,shipping_minor,advance_pct,delivery) VALUES(?,?,?,?,?,?,?,?,?,?)""",
        (item_id,values["supplier"],key,*meta,*terms)).lastrowid

def remove_card(db, card_id):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT item_id FROM supplier_cards WHERE id=?", (card_id,)).fetchone()
        if row is None:
            raise ValueError("Карточка уже удалена.")
        db.execute("DELETE FROM supplier_cards WHERE id=?", (card_id,))
        return row[0]


def catalog(db, purchase_number=None):
    db.row_factory = sqlite3.Row
    items = [dict(row) for row in db.execute("""SELECT p.id purchase_id,p.name purchase,i.id item_id,i.name material,
        i.unit,i.ordered FROM items i JOIN purchases p ON p.id=i.purchase_id
        WHERE (? IS NULL OR p.id=?) ORDER BY p.id,i.id""", (purchase_number,purchase_number))]
    for item in items:
        item["cards"] = [dict(row) for row in db.execute("""SELECT c.id,o.id supplier_id,c.supplier,c.contact,c.source,
            c.specification,c.unit_minor,c.shipping_minor,c.advance_pct,c.delivery,c.selected
            FROM supplier_cards c LEFT JOIN organizations o ON o.name_key=c.name_key
            WHERE c.item_id=? ORDER BY c.id""",(item["item_id"],))]
    categories = [dict(row) for row in db.execute("SELECT id,name,unit FROM supplier_categories ORDER BY name")]
    for category in categories:
        category["cards"] = [dict(row) for row in db.execute("""SELECT c.id,o.id supplier_id,c.supplier,c.contact,c.source,
            c.specification,c.unit_minor,c.shipping_minor,c.advance_pct,c.delivery
            FROM directory_offers c LEFT JOIN organizations o ON o.name_key=c.name_key
            WHERE c.category_id=? ORDER BY c.supplier""",(category["id"],))]
    return {"items": items, "categories": categories}
