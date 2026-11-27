"""Собрать снимок или запустить локальную CRM с параметрами выбранного стенда."""
import argparse
from contextlib import closing
from decimal import Decimal
from html import escape
import logging
import os
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit, quote
from email.parser import BytesParser
from email.policy import default as email_policy

import json
from hashlib import sha256
import business_accounts
import business_views
import crm_tools
import card_inputs
import receipt_files
import operator_access
import purchase_lifecycle
import directory
import offers
import supplier_cards
import supplier_activity
import warehouse
import stock_orders

from settings import ROOT, DATABASE, CARDS as CARD_DIR


def database():
    return DATABASE


def connect(readonly=False):
    mode = "ro" if readonly else "rw"
    return sqlite3.connect(database().as_uri() + "?mode=" + mode, uri=True)


def sync_after_write():
    try:
        business_views.sync(database(), CARD_DIR)
    except (OSError, ValueError, sqlite3.Error) as error:
        logging.warning("Данные CRM сохранены. Обновление Obsidian отложено: %s", error)
        try:
            with closing(connect()) as db:
                if card_inputs.ready(db):
                    for purchase_id, in db.execute("SELECT purchase_id FROM crm_pending_cards").fetchall():
                        card_inputs.record_sync(db, purchase_id, str(error))
        except sqlite3.Error:
            logging.exception("Не удалось записать состояние синхронизации CRM")


def migrate_purchase_status(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if "status" not in {row[1] for row in db.execute("PRAGMA table_info(purchases)")}:
            db.execute("""ALTER TABLE purchases ADD COLUMN status TEXT NOT NULL DEFAULT 'Открыта'
                          CHECK(status IN ('Открыта','Закрыта'))""")


def money(kopecks):
    return f"{Decimal(kopecks) / 100:,.2f}".replace(",", " ").replace(".", ",").removesuffix(",00") + " ₽"


def quantity(value):
    return format(Decimal(str(value)).normalize(), "f").replace(".", ",")


def table(headers, rows):
    headings = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{escape(str(cell))}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        body = f'<tr><td colspan="{len(headers)}">Записей пока нет</td></tr>'
    return f'<div class="scroll"><table><thead><tr>{headings}</tr></thead><tbody>{body}</tbody></table></div>'


def purchase(db, purchase_id, name, project, status, live, scope, role=None):
    items = db.execute("SELECT id,name,unit,ordered FROM items WHERE purchase_id=? ORDER BY id",
                       (purchase_id,)).fetchall()
    received = {}
    for item, amount in db.execute("""SELECT i.id,r.quantity FROM items i JOIN receipts r ON r.item_id=i.id
            WHERE i.purchase_id=? AND r.accepted=1""",(purchase_id,)):
        received[item] = received.get(item,Decimal(0)) + Decimal(str(amount))
    payments = db.execute("SELECT id, amount_minor, confirmed FROM payments WHERE purchase_id=? ORDER BY id", (purchase_id,)).fetchall()
    docs = db.execute("SELECT kind, relative_path, checked FROM documents WHERE purchase_id=? ORDER BY id", (purchase_id,)).fetchall()
    balance = sum(amount for _, amount, confirmed in payments if confirmed)
    pending = sum(1 for _, _, checked in docs if not checked)
    line_rows = []
    for item,name_,unit,ordered in items:
        accepted = received.get(item,Decimal(0))
        line_rows.append((name_,unit,quantity(ordered),quantity(accepted),quantity(max(0,Decimal(str(ordered))-accepted))))
    stock_live=live and role in (None,"owner","warehouse")
    inbound = "".join((stock_orders.controls(db, ident, stock_live, quantity) or "<p><b>Поставка принята полностью</b></p>") for ident, in db.execute(
        "SELECT s.id FROM stock_orders s JOIN items i ON i.id=s.item_id WHERE i.purchase_id=?", (purchase_id,)))
    connected=business_views.integrated(db)
    tools_tab = '<button data-tab="tools">Инструменты</button>' if crm_tools.enabled() else ""
    account_tab='<button data-tab="accounts">Счета</button>' if connected else ""
    financial=business_accounts.panel(db,purchase_id,live and role in (None,"owner","accountant"),money,table) if connected else ""
    context=""
    if connected:
        v=business_views.purchase_view(db,purchase_id)
        note=business_views.obsidian_url(business_views.filename(db,purchase_id), CARD_DIR)
        context=f'<a class="stock-item-link" href="{escape(note)}">Карточка Obsidian</a>'
        for key,label in (("owner","Ответственный"),("next_step","Следующий шаг"),("comment","Комментарий"),("feedback","Ввод из Obsidian")):
            if v["card_fields"][key]:
                context+=f"<p><b>{label}</b> · {escape(v['card_fields'][key])}</p>"
        if role in ("owner","warehouse") and v["card_fields"]["feedback"]==operator_access.PENDING_RECEIPT:
            context+=f'''<form method="post" action="/operator/receive">
            <input type="hidden" name="purchase" value="{purchase_id}">
            <input type="hidden" name="draft" value="{sha256(card_inputs.state(db,purchase_id)['attempted'].encode()).hexdigest()}">
            <p>{escape(card_inputs.pending_label(db,purchase_id))}</p>
            <button>Подтвердить черновик приёмки</button></form>'''
        sync_state=card_inputs.sync_status(db,purchase_id)
        if sync_state:
            last_sync,error=sync_state
            label=f" · последнее успешное обновление: {escape(last_sync)} UTC" if last_sync else ""
            warning=f" · требует внимания: {escape(error)}" if error else ""
            context+=f'<p><b>Синхронизация Obsidian</b>{label}{warning}</p>'
        for draft in v["drafts"]:
            total=draft["result"].get("result_after_expenses", draft["result"].get("monthly_result"))
            label=f" · после расходов {escape(str(total))} ₽" if total is not None else ""
            context+=f"<p>Расчёт · {escape(draft['source'])}{label} · версия {draft['version']}</p>"
    return f"""
    <article data-purchase="{purchase_id}"><header><div class="meta">{escape(project)} &nbsp; / &nbsp; Закупка № {purchase_id:03}</div>
    <h2>{escape(name)}</h2><p>Статус закупки: <strong>{escape(status)}</strong></p>{context}{purchase_lifecycle.controls(db,purchase_id,status,role,live)}</header>
    <div class="metrics"><div>Позиций в заказе<b>{len(items)}</b></div>
    <div>Оплачено по всей закупке<b>{money(balance)}</b></div>
    <div>Документов к проверке<b>{pending}</b></div></div>
    {inbound}
    <h3>Материалы</h3>{table(("Материал","Ед.","Заказано","Принято","К получению"), line_rows)}
    <div class="worktabs" aria-label="Разделы закупки">
    <button data-tab="receipts">Приёмка</button><button data-tab="payments">Оплаты</button>
    <button data-tab="documents">Документы</button><button data-tab="offers">Предложения</button>
    <button data-tab="directory">Поставщики</button><button data-tab="warehouse">Склад и партии</button>{tools_tab}{account_tab}</div>
    {financial}
    {crm_tools.panel(db,purchase_id,live,scope)}
    {warehouse.view(db,purchase_id,scope,quantity,table,stock_live)}
    <div data-pane="offers">{offers.comparison(db,purchase_id,live,money,quantity)}</div>
    {directory.view(db,purchase_id,live,money,quantity)}
    {receipt_files.panel(db,purchase_id,live,scope,role)}
    {operator_access.payment_form(db,purchase_id,role)}
    {supplier_activity.view(db,purchase_id,scope,live,money,quantity,table)}
    </article>"""


def render(live=False, purchase_filter=None, scope=None, role=None):
    with closing(connect(readonly=True)) as db:
        db.execute("BEGIN")
        purchases = db.execute("""
            SELECT p.id, p.name, j.name, p.status FROM purchases p JOIN projects j ON j.id=p.project_id
            ORDER BY j.id, p.id""").fetchall()
        revision=db.execute("SELECT revision FROM crm_revision").fetchone()[0] if business_views.integrated(db) else 0
        cards = "".join(purchase(db, *row, live, scope if row[0]==purchase_filter else None, role) for row in purchases) or "<p>Учебных закупок пока нет.</p>"
    template = (ROOT / "page.html").read_text()
    return template.replace("<!-- REVISION -->",str(revision)).replace("<!-- PURCHASES -->", cards).replace("Снимок SQLite", "Локальная SQLite" if live else "Снимок SQLite")


class Stand(BaseHTTPRequestHandler):
    def identify(self):
        with closing(connect(readonly=True)) as db:
            if not operator_access.active(db):
                return None,None
            who=operator_access.identity(db,self.headers.get("Authorization"))
        if not who:
            self.send_response(401)
            self.send_header("WWW-Authenticate",'Basic realm="Local CRM", charset="UTF-8"')
            self.send_header("Cache-Control","no-store")
            self.end_headers()
            raise PermissionError
        return who

    def authorize(self,db,who,right):
        actor,role=who
        if role is None:
            if operator_access.active(db): raise PermissionError
            return
        if (operator_access.admin_only(db) and role!="owner") or right not in operator_access.RIGHTS[role]:
            raise PermissionError
        operator_access.attach(db,actor,role,"crm")

    def do_GET(self):
        if self.headers.get("Host") != offers.URL.split("//")[1]:
            self.send_error(403)
            return
        try:
            who=self.identify()
        except PermissionError:
            return
        request = urlsplit(self.path)
        if request.path == "/documents/file":
            try:
                ident=int(parse_qs(request.query)["id"][0])
                with closing(connect(readonly=True)) as db:
                    row=db.execute("SELECT filename,body FROM crm_document_files WHERE document_id=?",(ident,)).fetchone() if receipt_files.ready(db) else None
            except (KeyError,ValueError,OverflowError):
                self.send_error(400)
                return
            if not row:
                self.send_error(404)
                return
            name,body=row
            self.send_response(200)
            self.send_header("Content-Type","application/octet-stream")
            self.send_header("X-Content-Type-Options","nosniff")
            self.send_header("Content-Disposition","attachment; filename*=UTF-8''"+quote(name,safe=""))
            self.send_header("Cache-Control","no-store")
            self.send_header("Content-Length",str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if request.path == "/revision":
            with closing(connect(readonly=True)) as db:
                value=db.execute("SELECT revision FROM crm_revision").fetchone()[0] if business_views.integrated(db) else 0
            data=str(value).encode()
            self.send_response(200)
            self.send_header("Cache-Control","no-store")
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if request.path != "/":
            self.send_error(404)
            return
        try:
            query = parse_qs(request.query)
            page = render(True, int(query.get("purchase",["0"])[0]), query.get("scope",[None])[0], who[1]).encode()
        except (ValueError, OverflowError):
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def upload_document(self,who):
        try:
            size=int(self.headers.get("Content-Length",0))
            content_type=self.headers.get("Content-Type","")
            if not 0<size<=receipt_files.MAX_SIZE+32768 or not content_type.startswith("multipart/form-data;"):
                raise ValueError("Выберите PDF или изображение размером до 10 МБ.")
            header=f"Content-Type: {content_type}\r\n\r\n".encode("ascii")
            form=BytesParser(policy=email_policy).parsebytes(header+self.rfile.read(size))
            fields={}
            for part in form.iter_parts():
                field=part.get_param("name",header="content-disposition")
                if field in fields or field not in {"purchase","document","receipt","file"}:
                    raise ValueError("Проверьте поля загрузки.")
                fields[field]=part
            purchase,document,receipt=(int(fields[k].get_content()) for k in ("purchase","document","receipt"))
            file=fields["file"]
            with closing(connect()) as db:
                db.execute("PRAGMA foreign_keys=ON")
                if who[1] is not None:
                    self.authorize(db,who,"verify" if who[1]=="accountant" else "receive")
                elif operator_access.active(db):
                    raise PermissionError
                receipt_files.upload(db,purchase,document,receipt,file.get_filename() or "",file.get_payload(decode=True) or b"")
        except PermissionError:
            self.send_error(403)
            return
        except (KeyError,ValueError,OverflowError,sqlite3.IntegrityError) as exc:
            self.send_error(400,explain=str(exc))
            return
        sync_after_write()
        self.send_response(303)
        self.send_header("Location",f"/?purchase={purchase}&tab=documents")
        self.end_headers()

    def do_POST(self):
        try:
            who=self.identify()
        except PermissionError:
            return
        if self.path == "/documents/file":
            if self.headers.get("Origin") != offers.URL or self.headers.get("Host") != offers.URL.split("//")[1]:
                self.send_error(403)
                return
            self.upload_document(who)
            return
        if self.path not in {"/operator/receive","/operator/check","/operator/pay","/operator/close","/operator/reopen","/accounts/create","/accounts/record","/tools/run","/directory/category-add","/directory/category-remove","/directory/member-add","/directory/member-remove","/directory/choose","/choose", "/suppliers/add", "/suppliers/remove", "/activity/link", "/warehouse/issue", "/warehouse/return", "/stock-order/create", "/stock-order/update"}:
            self.send_error(404)
            return
        if self.headers.get("Origin") != offers.URL or self.headers.get("Host") != offers.URL.split("//")[1]:
            self.send_error(403)
            return
        try:
            size = int(self.headers.get("Content-Length", 0))
            if not 0 < size <= 32768:
                raise ValueError
            parts = parse_qs(self.rfile.read(size).decode("ascii"), strict_parsing=True, max_num_fields=12)
            if any(len(v) != 1 for v in parts.values()):
                raise ValueError("Поле передано дважды.")
            fields = {k: v[0] for k,v in parts.items()}
            if self.path == "/tools/run":
                name = fields["tool"]
                purchase_no = int(fields["purchase"])
                with closing(connect(readonly=True)) as db:
                    db.execute("BEGIN")
                    args = crm_tools.arguments(db,name,purchase_no,fields)
                    if name == "supplier":
                        advances = dict(db.execute("""SELECT supplier,advance_pct FROM supplier_cards
                            WHERE id IN (?,?)""",(fields["offer0"],fields["offer1"])))
                result = crm_tools.call(name,args)
                lines = crm_tools.summary(name,result)
                if name == "supplier":
                    lines = [f"{line} · аванс {advances[o['supplier']]}%" for line,o in zip(lines,result["offers"])]
                payload = json.dumps({"tool":name,"lines":lines},ensure_ascii=False).encode()
                self.send_response(200)
                self.send_header("Content-Type","application/json; charset=utf-8")
                self.send_header("Cache-Control","no-store")
                self.send_header("Content-Length",str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            with closing(connect()) as db:
                target = None
                if self.path.startswith("/operator/"):
                    action=self.path.rsplit("/",1)[1]
                    if who[1] is None: raise PermissionError
                    self.authorize(db,who,{"receive":"receive","check":"verify","pay":"pay","close":"manage","reopen":"manage"}[action])
                    purchase=int(fields["purchase"])
                    if action=="receive":
                        card_inputs.confirm_pending(db,purchase,fields["draft"])
                    elif action=="check":
                        operator_access.check_document(db,purchase,int(fields["document"]))
                    elif action=="pay":
                        operator_access.record_payment(db,purchase,fields)
                    else:
                        purchase_lifecycle.change(db,purchase,who[0],action,fields)
                    tab={"receive":"receipts","check":"documents","pay":"payments","close":"receipts","reopen":"receipts"}[action]
                    target=f"/?purchase={purchase}&tab={tab}"
                elif self.path.startswith("/accounts/"):
                    self.authorize(db,who,"manage" if self.path.endswith("create") else "pay")
                    no=int(fields["purchase"])
                    if not db.execute("SELECT 1 FROM purchases WHERE id=?",(no,)).fetchone(): raise ValueError("Закупка не найдена")
                    if self.path.endswith("create"):
                        business_accounts.create(db,fields["name"])
                    else:
                        pay=int(fields["payment"]) if fields.get("payment") else None
                        if pay and not db.execute("SELECT 1 FROM payments WHERE id=? AND purchase_id=?",(pay,no)).fetchone():
                            raise ValueError("Оплата относится к другой закупке")
                        business_accounts.record(db,fields["reference"],fields["day"],fields["amount"],
                            int(fields["source"]) if fields.get("source") else None,int(fields["target"]) if fields.get("target") else None,pay)
                    target=f"/?purchase={no}&tab=accounts"
                elif self.path.startswith("/directory/"):
                    self.authorize(db,who,"manage")
                    target = directory.change(db,self.path.split("/")[-1],fields)
                elif self.path.startswith("/stock-order/"):
                    self.authorize(db,who,"receive")
                    db.execute("PRAGMA foreign_keys=ON")
                    if self.path.endswith("/create"):
                        ident = stock_orders.create(db,int(fields["receipt"]),fields["amount"],fields["key"])
                    else:
                        ident = int(fields["order"])
                        stock_orders.update(db,ident,fields)
                    source,purchase_id,org = db.execute("""SELECT i.id,i.purchase_id,s.supplier_id FROM stock_orders s
                        JOIN items i ON i.id=s.source_item WHERE s.id=?""",(ident,)).fetchone()
                    target = f"/?purchase={purchase_id}&scope={org}&tab=warehouse&item={source}&stock_updated=1#stock-item-{purchase_id}-{source}"
                elif self.path.startswith("/warehouse/"):
                    self.authorize(db,who,"receive")
                    receipt = int(fields["receipt"])
                    lot = db.execute("""SELECT i.purchase_id,r.organization_id FROM receipts r JOIN items i ON i.id=r.item_id
                        WHERE r.id=? AND r.accepted=1""",(receipt,)).fetchone()
                    if not lot:
                        raise ValueError("Партия не найдена.")
                    args = (db,receipt,fields["reference"].strip(),fields["amount"])
                    if self.path == "/warehouse/return":
                        warehouse.return_to_stock(*args, fields["issue_ref"], fields["day"])
                    else:
                        warehouse.issue(*args, int(fields["project"]), fields["day"])
                    target = f"/?purchase={lot[0]}&scope={lot[1] or 'all'}&tab=warehouse#lot-{lot[0]}-{receipt}"
                elif self.path == "/activity/link":
                    self.authorize(db,who,"manage")
                    purchase_id = int(fields["purchase"])
                    supplier_activity.link_record(db,purchase_id,fields["kind"],int(fields["record"]),int(fields["org"]),fields.get("day",""))
                    target = f"/?purchase={purchase_id}&scope=all#activity-{purchase_id}"
                elif self.path == "/choose":
                    self.authorize(db,who,"manage")
                    item = offers.select_offer(db, int(fields["offer"]))
                    purchase_id,org_id = db.execute("""SELECT i.purchase_id,o.id FROM supplier_cards c
                        JOIN items i ON i.id=c.item_id JOIN organizations o ON o.name_key=c.name_key
                        WHERE c.id=?""",(int(fields["offer"]),)).fetchone()
                    target = f"/?purchase={purchase_id}&scope={org_id}#activity-{purchase_id}"
                elif self.path == "/suppliers/remove":
                    self.authorize(db,who,"manage")
                    item = supplier_cards.remove_card(db, int(fields["card_id"]))
                else:
                    self.authorize(db,who,"manage")
                    item = int(fields["item_id"])
                    supplier_cards.add_card(db, item, fields)
            sync_after_write()
        except PermissionError:
            self.send_error(403)
            return
        except (ValueError, KeyError, OverflowError, sqlite3.IntegrityError) as exc:
            page = ('<meta charset="utf-8"><p>' + escape(str(exc)) + '</p><a href="/">Вернуться в закупку</a>').encode()
            self.send_response(400)
            self.send_header("Content-Type","text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(page)
            return
        self.send_response(303)
        self.send_header("Location", target or f"/#offers-{item}")
        self.end_headers()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--serve", action="store_true", help="Запустить веб-CRM")
    args = parser.parse_args()
    if not database().is_file():
        parser.error("Сначала создайте локальную базу через setup_demo.py.")
    with closing(connect()) as db:
        migrate_purchase_status(db)
        supplier_cards.setup(db)
        supplier_activity.migrate(db)
        directory.migrate(db)
        warehouse.migrate(db)
        stock_orders.migrate(db)
        if business_views.integrated(db):
            with db:
                card_inputs.setup(db)
                purchase_lifecycle.setup(db)
    if args.serve:
        with ThreadingHTTPServer((offers.HOST, offers.PORT), Stand) as server, card_inputs.CardReader(database(), CARD_DIR):
            offers.URL = f"http://{offers.HOST}:{server.server_port}"
            os.environ["CRM_PORT"] = str(server.server_port)
            print(offers.URL, flush=True)
            server.serve_forever()
    else:
        (database().parent / "index.html").write_text(render())


if __name__ == "__main__":
    main()
