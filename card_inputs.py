"""Ввод из именных карточек Obsidian, пока работает локальная CRM."""
from contextlib import closing
from datetime import date
import fcntl
from hashlib import sha256
import json
import logging
import sqlite3
from threading import Event, Thread

import stock_orders
import receipt_files
import operator_access

FIELDS = ("Ответственный", "Следующий шаг", "Комментарий")
RECEIPT = ("Накладная", "Дата приёмки", "Количество")


def setup(db):
    receipt_files.setup(db)
    db.execute("""CREATE TABLE IF NOT EXISTS crm_card_inputs(
            purchase_id INTEGER PRIMARY KEY REFERENCES purchases(id),
            owner TEXT NOT NULL DEFAULT '', next_step TEXT NOT NULL DEFAULT '', comment TEXT NOT NULL DEFAULT '',
            feedback TEXT NOT NULL DEFAULT '', attempted TEXT NOT NULL DEFAULT '')""")

    db.execute("""CREATE TABLE IF NOT EXISTS crm_card_sync(
        purchase_id INTEGER PRIMARY KEY REFERENCES purchases(id) ON DELETE CASCADE,
        last_success TEXT, error TEXT NOT NULL DEFAULT '')""")
    # Movement of any sibling lot changes the total shown on each reorder card.
    for table,receipt in (("receipts","NEW.id"),("stock_issues","NEW.receipt_id"),
                          ("stock_returns","(SELECT receipt_id FROM stock_issues WHERE reference=NEW.issue_ref)")):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS crm_linked_lots_{table} AFTER INSERT ON {table}
            BEGIN
            INSERT OR REPLACE INTO crm_pending_cards(purchase_id,revision)
            SELECT i.purchase_id,(SELECT revision FROM crm_revision)
            FROM stock_orders o JOIN items i ON i.id=o.item_id
            WHERE o.source_item=(SELECT COALESCE(parent.source_item,r.item_id) FROM receipts r
                LEFT JOIN stock_orders parent ON parent.item_id=r.item_id WHERE r.id={receipt});
            END""")


def ready(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_card_inputs'").fetchone())


def state(db,purchase):
    row=db.execute("SELECT owner,next_step,comment,feedback,attempted FROM crm_card_inputs WHERE purchase_id=?",(purchase,)).fetchone() if ready(db) else None
    return dict(zip(("owner","next_step","comment","feedback","attempted"),row or ("",)*5))


def sync_status(db,purchase):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_card_sync'").fetchone():
        return None
    return db.execute("SELECT last_success,error FROM crm_card_sync WHERE purchase_id=?",(purchase,)).fetchone()


def record_sync(db,purchase,error=""):
    with db:
        prior=sync_status(db,purchase)
        db.execute("""INSERT INTO crm_card_sync VALUES (?,CASE WHEN ?='' THEN datetime('now') END,?)
            ON CONFLICT(purchase_id) DO UPDATE SET
            last_success=COALESCE(excluded.last_success,crm_card_sync.last_success),error=excluded.error""",
            (purchase,error,error))
        if prior is None or prior[1]!=error:
            db.execute("UPDATE crm_revision SET revision=revision+1")


def order_id(db,purchase):
    row=db.execute("SELECT s.id FROM stock_orders s JOIN items i ON i.id=s.item_id WHERE i.purchase_id=?",(purchase,)).fetchone()
    return row[0] if row else None


def markers(purchase):
    return f'<!-- crm-input:{purchase}:start -->',f'<!-- crm-input:{purchase}:end -->'


def parse(text,purchase,is_order):
    first,last=markers(purchase)
    if text.count(first)!=1 or text.count(last)!=1 or text.count("<!-- crm-input:")!=2:
        raise ValueError("Проверьте границы раздела «Ввод в CRM» и номер закупки.")
    before,_,tail=text.partition(first)
    body,sep,_=tail.partition(last)
    if not sep: raise ValueError("Нарушен порядок границ раздела ввода.")
    labels=FIELDS+RECEIPT if is_order else FIELDS
    values={}
    switches=[]
    for line in body.splitlines():
        if not line.strip(): continue
        if line.lower() in ("- [ ] провести приёмку","- [x] провести приёмку"):
            switches.append(line.lower().startswith("- [x]"))
            continue
        label,colon,value=line.partition(":")
        if not colon or label not in labels or label in values or len(value)>2001:
            raise ValueError("Каждое подписанное поле должно занимать одну строку и встречаться один раз.")
        values[label]=value.strip()
    if set(values)!=set(labels) or len(switches)!=int(is_order):
        raise ValueError("В разделе ввода отсутствует поле или флажок приёмки.")
    return values,bool(switches and switches[0])


def signature(values):
    return json.dumps([values[k] for k in RECEIPT],ensure_ascii=False)


def input_section(text,purchase,current,is_order):
    first,last=markers(purchase)
    if "<!-- crm-input:" not in text:
        values=[f"{label}: {current[key]}" for label,key in zip(FIELDS,("owner","next_step","comment"))]
        hint="Пишите после двоеточия, каждое поле в одну строку."
        if is_order:
            values += [f"{label}: " for label in RECEIPT]+["- [ ] Провести приёмку"]
            hint+=" Для поставки заполните номер накладной, дату ГГГГ-ММ-ДД и количество, затем отметьте флажок."
        return text.rstrip()+"\n\n## Ввод в CRM\n\n"+hint+"\n\n"+first+"\n"+"\n".join(values)+"\n"+last+"\n"
    # Clear only the exact submitted command; preserve any subsequent user edits.
    if is_order and current["attempted"]:
        try: vals,checked=parse(text,purchase,True)
        except ValueError: return text
        if checked and signature(vals)==current["attempted"]:
            left,_,tail=text.partition(first)
            body,_,right=tail.partition(last)
            body=body.replace("- [x] Провести приёмку","- [ ] Провести приёмку").replace("- [X] Провести приёмку","- [ ] Провести приёмку")
            return left+first+body+last+right
    return text


def apply(db,purchase,text):
    operator_mode = operator_access.active(db)
    with db:
        if operator_mode:
            db.execute("BEGIN IMMEDIATE")
        apply_input(db, purchase, text, operator_mode)


def apply_input(db, purchase, text, operator_mode):
    old=state(db,purchase)
    new=dict(old)
    ident=order_id(db,purchase)
    try:
        vals,checked=parse(text,purchase,ident is not None)
        new.update(zip(("owner","next_step","comment"),(vals[k] for k in FIELDS)))
        if checked:
            ref,day,quantity=(vals[k] for k in RECEIPT)
            new["attempted"]=signature(vals)
            if not all((ref,day,quantity)):
                raise ValueError("Для приёмки заполните номер накладной, дату и количество.")
            if operator_mode:
                new["feedback"] = receipt_feedback(db, ident, ref, date.fromisoformat(day).isoformat(),
                                                   stock_orders.qty(quantity))
                if old["feedback"] == operator_access.PENDING_RECEIPT and new["feedback"] != old["feedback"]:
                    new.update(feedback=old["feedback"], attempted=old["attempted"])
            else:
                stock_orders.update(db,ident,dict(waybill=ref,day=day,amount=quantity))
                new["feedback"]=f"Приёмка по накладной {ref} учтена."
        elif old["feedback"].startswith("Ошибка:") and not old["attempted"]:
            new.update(feedback="",attempted="")
    except ValueError as exc:
        new["feedback"]="Ошибка: "+str(exc)
    if new!=old:
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")
        save_state(db,purchase,new)


def save_state(db,purchase,values):
    db.execute("""INSERT INTO crm_card_inputs(purchase_id,owner,next_step,comment,feedback,attempted) VALUES(?,?,?,?,?,?)
        ON CONFLICT(purchase_id) DO UPDATE SET owner=excluded.owner,next_step=excluded.next_step,
        comment=excluded.comment,feedback=excluded.feedback,attempted=excluded.attempted""",
        (purchase,*(values[k] for k in ("owner","next_step","comment","feedback","attempted"))))
    db.execute("UPDATE crm_revision SET revision=revision+1")
    db.execute("INSERT OR REPLACE INTO crm_pending_cards SELECT ?,revision FROM crm_revision",(purchase,))


def receipt_feedback(db, ident, ref, day, quantity):
    _, _, stage, left, *_ = stock_orders.order_state(db, ident)
    if stock_orders.receipt_replay(db, ident, stage, left, stock_orders.waybill_key(ref), quantity, day):
        return f"Приёмка по накладной {ref} учтена."
    return operator_access.PENDING_RECEIPT


def pending_draft(values):
    if values["feedback"] != operator_access.PENDING_RECEIPT:
        return None
    ref, day, quantity = json.loads(values["attempted"])
    return {"waybill": ref, "day": day, "quantity": quantity,
            "draft_token": sha256(values["attempted"].encode()).hexdigest()}


def draft_receipt(db,purchase,reference,day,amount,expected_draft=None):
    ref=reference.strip()
    if not stock_orders.waybill_key(ref) or len(ref)>2000:
        raise ValueError("Укажите номер накладной.")
    day=date.fromisoformat(day).isoformat()
    quantity=stock_orders.qty(amount)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not operator_access.active(db):
            raise ValueError("Черновики MCP доступны в командном режиме.")
        ident=order_id(db,purchase)
        if ident is None:
            raise ValueError("Заказ на пополнение не найден.")
        feedback = receipt_feedback(db, ident, ref, day, quantity)
        if feedback != operator_access.PENDING_RECEIPT:
            return {"state": "already_recorded", "status": feedback}
        original=state(db,purchase)
        current = pending_draft(original)
        if current:
            same = (stock_orders.waybill_key(current["waybill"]) == stock_orders.waybill_key(ref)
                    and current["day"] == day and stock_orders.qty(current["quantity"]) == quantity)
            if same:
                return {"state": "pending_confirmation", "status": feedback, **current}
        if (current or expected_draft) and (not current or expected_draft != current["draft_token"]):
            raise ValueError("Нужна сверка с текущим черновиком. Прочитай pending_receipt через crm_business_read. "
                             "Для согласованной замены передай его draft_token в expected_draft.")
        updated=original|dict(attempted=json.dumps([ref,day,format(quantity.normalize(),"f")],ensure_ascii=False),
                              feedback=feedback)
        if updated!=original:
            save_state(db,purchase,updated)
        return {"state": "pending_confirmation", "status": feedback, **pending_draft(updated)}


def pending_label(db,purchase):
    ref,day,amount=json.loads(state(db,purchase)["attempted"])
    return f"Накладная {ref} · {day} · {amount}"


def confirm_pending(db,purchase,expected):
    current=state(db,purchase)
    attempted=current["attempted"]
    if current["feedback"]!=operator_access.PENDING_RECEIPT or sha256(attempted.encode()).hexdigest()!=expected:
        raise ValueError("Черновик изменился. Откройте карточку и проверьте данные снова.")
    ref,day,amount=json.loads(attempted)
    stock_orders.update(db,order_id(db,purchase),dict(waybill=ref,day=day,amount=amount),expected_draft=attempted)


class CardReader:
    def __init__(self,path,folder):
        self.path,self.folder=path,folder
        self.seen={}
        self.settling={}
        self.stop=Event()
        self.thread=Thread(target=self.run,name="crm-obsidian",daemon=True)

    def scan(self):
        from business_views import filename,integrated,sync
        with closing(sqlite3.connect(self.path.as_uri()+"?mode=rw",uri=True)) as db:
            if not integrated(db) or not ready(db): return
            for purchase, in db.execute("SELECT id FROM purchases ORDER BY id").fetchall():
                try:
                    self.scan_card(db,purchase,self.folder/filename(db,purchase),sync)
                except (OSError,ValueError) as exc:
                    record_sync(db,purchase,str(exc))
            if db.execute("SELECT 1 FROM crm_pending_cards LIMIT 1").fetchone():
                sync(self.path,self.folder)

    def scan_card(self,db,purchase,path,sync):
        if path.parent!=self.folder or path.is_symlink():
            raise ValueError("Неверная привязка карточки")
        if not path.is_file(): return
        stat=path.stat()
        stamp=(stat.st_ino,stat.st_size,stat.st_mtime_ns)
        if stamp==self.seen.get(purchase): return
        if self.settling.get(purchase)!=stamp:
            self.settling[purchase]=stamp
            return
        with (self.folder/".discount-card.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            content=path.read_text()
            if not content.strip(): return
            if "<!-- crm-input:" in content: apply(db,purchase,content)
        sync(self.path,self.folder,purchase)
        self.seen[purchase]=stamp

    def run(self):
        while not self.stop.wait(1):
            try: self.scan()
            except (OSError,ValueError,sqlite3.Error):
                logging.exception("Временная ошибка синхронизации карточек CRM")

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self,*args):
        self.stop.set()
        self.thread.join()
