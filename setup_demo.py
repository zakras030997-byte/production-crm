"""Create a private, local CRM database using synthetic example data."""
import argparse
from contextlib import closing
from datetime import date, timedelta
import os
import sqlite3

import business_views
import operator_access
import stock_orders
import supplier_cards
from settings import CARDS, DATABASE, ROOT


def seed_example(db, username):
    today = date.today()
    operator_access.attach(db, username, "owner", "demo_init")
    with db:
        project = db.execute("INSERT INTO projects(name) VALUES(?)", ("Демо-объект",)).lastrowid
        purchase = db.execute("INSERT INTO purchases(project_id,name) VALUES(?,?)",
                              (project, "Учебная закупка кабеля")).lastrowid
        item = db.execute("INSERT INTO items(purchase_id,name,unit,ordered) VALUES(?,?,?,?)",
                          (purchase, "Кабель", "м", 20)).lastrowid
        db.execute("INSERT INTO supplier_categories(name,name_key,unit) VALUES(?,?,?)",
                   ("Кабель", "кабель", "м"))
    for label, price, delivery in (("Демо-поставщик А", "100", 7), ("Демо-поставщик Б", "120", 10)):
        offer = dict(supplier=label, price=price, shipping="250", advance="20",
                     delivery=(today + timedelta(days=delivery)).isoformat(), source="Синтетический пример")
        supplier_cards.add_card(db, item, offer)
    with db:
        supplier, = db.execute("SELECT id FROM organizations ORDER BY id LIMIT 1").fetchone()
        db.execute("UPDATE supplier_cards SET selected=1 WHERE id=(SELECT min(id) FROM supplier_cards)")
        lot = db.execute("""INSERT INTO receipts(item_id,quantity,accepted,organization_id,operation_date)
            VALUES(?,?,1,?,?)""", (item, 10, supplier, today.isoformat())).lastrowid
        db.execute("INSERT INTO stock_lots VALUES(?)", (lot,))
    order = stock_orders.create(db, lot, "5", "DEMO-REORDER-001")
    stock_orders.update(db, order, {"next": 1})
    stock_orders.update(db, order, {"next": 2})


def initialize(database, cards, username, password, *, seed=True):
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cards.mkdir(mode=0o700, parents=True, exist_ok=True)
    file_descriptor = os.open(database, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(file_descriptor)
    try:
        with closing(sqlite3.connect(database)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript((ROOT / "schema.sql").read_text(encoding="utf-8"))
            with db:
                db.execute("INSERT INTO crm_revision VALUES(1,0)")
                operator_access.add(db, username, "owner", password)
            if seed:
                seed_example(db, username)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("В исходной схеме нарушена целостность ссылок.")
    except BaseException:
        database.unlink()
        raise
    business_views.sync(database, cards)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner", default="owner", help="Имя локального владельца")
    parser.add_argument("--empty", action="store_true", help="Создать только схему и владельца")
    args = parser.parse_args()
    if DATABASE.exists():
        parser.error(f"База уже существует: {DATABASE}")
    try:
        password = operator_access.local_password(args.owner)
        initialize(DATABASE, CARDS, args.owner, password, seed=not args.empty)
    except (ValueError, OSError) as error:
        parser.error(str(error))
    print(DATABASE)


if __name__ == "__main__":
    main()
