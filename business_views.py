"""Проекции общей SQLite: права на запись фактов остаются у бизнес-операций."""
from contextlib import closing
from decimal import Decimal
import card_inputs
import offers
import receipt_files
import stock_orders
import warehouse
import fcntl
import json
import os
from pathlib import Path
import sqlite3
from tempfile import NamedTemporaryFile
from urllib.parse import quote

from settings import DATABASE, CARDS


def integrated(db):
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='purchase_cards'").fetchone())


def filename(db,purchase):
    row=db.execute("SELECT filename FROM purchase_cards WHERE purchase_id=?",(purchase,)).fetchone()
    return row[0] if row else f"Закупка CRM № {purchase:03}.md"


def purchase_view(db,purchase):
    row=db.execute("SELECT name,status FROM purchases WHERE id=?",(purchase,)).fetchone()
    if not row:
        raise ValueError("Закупка не найдена")
    materials=[]
    for item,name,unit,ordered in db.execute("SELECT id,name,unit,ordered FROM items WHERE purchase_id=? ORDER BY id",(purchase,)):
        qty=sum((Decimal(str(r[0])) for r in db.execute("SELECT quantity FROM receipts WHERE item_id=? AND accepted=1",(item,))),Decimal(0))
        materials.append(dict(id=item,name=name,unit=unit,ordered=str(ordered),accepted=str(qty)))
    paid=db.execute("SELECT count(*),COALESCE(sum(amount_minor),0) FROM payments WHERE confirmed=1 AND purchase_id=?",(purchase,)).fetchone()
    drafts=[dict(id=op,version=v,source=src,status=st,result=json.loads(result)) for op,v,src,st,result in db.execute("""
        SELECT v.operation_id,v.version,v.source,v.status,v.result FROM calculation_versions v
        JOIN calculation_purchases p USING(operation_id) WHERE p.purchase_id=? AND v.version=(
        SELECT max(other.version) FROM calculation_versions other WHERE other.operation_id=v.operation_id)
        ORDER BY v.created_at DESC""",(purchase,))]
    recent=[dict(ref=ref,amount_minor=amt) for ref,amt in db.execute("""SELECT COALESCE(pr.reference,'Платёж № '||p.id),p.amount_minor
        FROM payments p LEFT JOIN payment_references pr ON pr.payment_id=p.id WHERE p.purchase_id=? AND p.confirmed=1
        ORDER BY COALESCE(p.operation_date,'') DESC,p.id DESC LIMIT 3""",(purchase,))]
    return dict(number=purchase,name=row[0],status=row[1],card_fields={k:v for k,v in card_inputs.state(db,purchase).items() if k!="attempted"},materials=materials,payment_count=paid[0],paid_minor=paid[1],last_payments=recent,drafts=drafts)


def clean(text):
    return str(text).replace('\n',' ').replace('\r',' ').replace('|','∣').replace('<','‹').replace('>','›').replace('[','［').replace(']','］')


def block(original,tag,lines):
    first,last=f'<!-- {tag}:start -->',f'<!-- {tag}:end -->'
    addition=first+'\n'+'\n'.join(lines)+'\n'+last
    if first not in original and last not in original:
        return original.rstrip()+'\n\n'+addition+'\n'
    if original.count(first)!=1 or original.count(last)!=1 or original.index(first)>original.index(last):
        raise ValueError("Повреждены границы управляемого блока "+tag)
    a=original.index(first); b=original.index(last)+len(last)
    return original[:a]+addition+original[b:]


def project(db,purchase,folder,origin):
    v=purchase_view(db,purchase)
    path=folder/filename(db,purchase)
    if path.parent!=folder or path.is_symlink():
        raise ValueError("Неверная привязка карточки")
    original=path.read_text() if path.exists() else f"# Закупка № {purchase:03} · {clean(v['name'])}\n"
    rows=["| Позиция | Заказано | Принято | Остаток |","|---|---:|---:|---:|"]
    for i in v["materials"]:
        ordered,received=Decimal(i["ordered"]),Decimal(i["accepted"])
        nums=[format(n.normalize(),'f')+' '+clean(i['unit']) for n in (ordered,received,max(Decimal(0),ordered-received))]
        rows.append('| '+' | '.join([clean(i['name']),*nums])+' |')
    updated=block(original,"receiving",rows)
    rub=lambda x:format(Decimal(x)/100,'.2f').removesuffix('.00').replace('.',',')
    updated=block(updated,"payments",[f"Подтверждённых платежей: {v['payment_count']}. Сумма: {rub(v['paid_minor'])} ₽."])
    lines=[f"[Карточка в CRM]({origin}/?purchase={purchase}&tab=tools#tools-{purchase}) · {v['status']}"]
    for p in v['last_payments']:
        lines.append(f"- {clean(p['ref'])} · {rub(p['amount_minor'])} ₽")
    # Keep the note short; the journal itself stays in SQLite.
    moves=db.execute("""SELECT day,kind,ref,q,unit FROM (
        SELECT s.issue_date day,'Выдача' kind,s.reference ref,s.quantity q,i.unit FROM stock_issues s
        JOIN receipts r ON r.id=s.receipt_id JOIN items i ON i.id=r.item_id WHERE i.purchase_id=?
        UNION ALL SELECT t.return_date,'Возврат',t.reference,t.quantity,i.unit FROM stock_returns t
        JOIN stock_issues s ON s.reference=t.issue_ref JOIN receipts r ON r.id=s.receipt_id JOIN items i ON i.id=r.item_id WHERE i.purchase_id=?)
        ORDER BY day DESC,ref DESC LIMIT 3""",(purchase,purchase))
    lines += [f"- {day} · {kind} {clean(ref)} · {q} {clean(unit)}" for day,kind,ref,q,unit in moves]
    for name, in db.execute("""SELECT DISTINCT c.supplier FROM supplier_cards c JOIN items i ON i.id=c.item_id
        WHERE i.purchase_id=? AND c.selected=1 ORDER BY c.supplier LIMIT 4""",(purchase,)):
        lines.append("- Выбран поставщик · "+clean(name))
    for ident,item,root in db.execute("""SELECT s.id,s.source_item,root.purchase_id FROM stock_orders s
        JOIN items i ON i.id=s.item_id JOIN items root ON root.id=s.source_item WHERE ? IN(i.purchase_id,root.purchase_id)""",(purchase,)):
        _,org,stage,left,number,unit,supplier=stock_orders.order_state(db,ident)
        status=stock_orders.STAGES[stage] if left else "Принят полностью"
        lines.append(f"- Заказ № {number:03} · {clean(supplier)} · {status} · к приёмке {format(left.normalize(),'f')} {clean(unit)}")
        if number==purchase:
            incoming=on_site=Decimal(0)
            for lot,_,_,qty,_,_,source,*_ in warehouse.lot_rows(db,root,org):
                if source!=item: continue
                incoming+=Decimal(str(qty))
                on_site+=sum((Decimal(q) if kind=="Выдача" else -Decimal(q)
                              for _,kind,_,_,q,_ in warehouse.movement_rows(db,lot)),Decimal(0))
            lines.append(f"- Все партии этой позиции · {clean(supplier)} · на складе {format((incoming-on_site).normalize(),'f')} {clean(unit)} · на объекте {format(on_site.normalize(),'f')} {clean(unit)}")
    for ref,acct,minor in db.execute("""SELECT m.reference,a.name,m.amount_minor FROM account_movements m
        JOIN payments p ON p.id=m.payment_id JOIN business_accounts a ON a.id=m.source_account
        WHERE p.purchase_id=? ORDER BY m.day DESC,m.id DESC LIMIT 3""",(purchase,)):
        lines.append(f"- Списано · {clean(acct)} · {rub(minor)} ₽ · {clean(ref)}")
    for draft in v["drafts"][:3]:
        result=draft["result"]
        subtotal=result.get("result_after_expenses",result.get("monthly_result"))
        suffix=f" · {clean(subtotal)} ₽" if subtotal is not None else ""
        lines.append(f"- Расчёт · {clean(draft['source'])} · v{draft['version']}{suffix}")
    for doc,kind,name,receipt,checked in receipt_files.links(db,purchase):
        if name:
            status="проверена" if checked else "требует проверки"
            lines.append(f"- {clean(kind)} · [Файл в CRM]({origin}/documents/file?id={doc}) · {status}")
    if card_inputs.ready(db):
        fields=card_inputs.state(db,purchase)
        if fields["feedback"]: lines.append("- Ввод из Obsidian · "+clean(fields["feedback"]))
        updated=card_inputs.input_section(updated,purchase,fields,card_inputs.order_id(db,purchase) is not None)
    updated=block(updated,"crm-overview",lines)
    if original!=updated or not path.exists():
        with NamedTemporaryFile(mode='w',dir=folder,delete=False) as f:
            tmp=Path(f.name)
            try:
                f.write(updated); f.flush()
                if path.exists(): tmp.chmod(path.stat().st_mode & 0o777)
                if path.exists() and path.read_text()!=original: raise ValueError("Карточка изменилась при обновлении")
                os.replace(tmp,path)
            finally: tmp.unlink(missing_ok=True)
    return dict(card=path.name,changed=original!=updated,confirmed_total_minor=v['paid_minor'],confirmed_count=v['payment_count'])


def sync(path=DATABASE,folder=CARDS,purchase=None,*,origin=None):
    origin = origin or offers.URL
    with closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True)) as db:
        if not integrated(db): return []
        with (folder/".discount-card.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            db.execute("BEGIN")
            pending=dict(db.execute("SELECT purchase_id,revision FROM crm_pending_cards"))
            ids=[purchase] if purchase is not None else sorted(pending)
            results=[]
            failures={}
            for ident in ids:
                try:
                    results.append(project(db,ident,folder,origin))
                except (OSError,ValueError) as exc:
                    failures[ident]=str(exc)
            db.commit()
            if card_inputs.ready(db) and db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_card_sync'").fetchone():
                for ident in ids:
                    card_inputs.record_sync(db,ident,failures.get(ident,""))
            with db:
                db.executemany("DELETE FROM crm_pending_cards WHERE purchase_id=? AND revision=?",
                               [(i,pending[i]) for i in ids if i in pending and i not in failures])
            if purchase in failures:
                raise ValueError(failures[purchase])
            from business_accounts import state
            finance=state(db)
            if finance["accounts"]:
                money_note=folder/"Счета предприятия — сводка CRM.md"
                original=money_note.read_text() if money_note.exists() else "# Счета предприятия\n"
                rows=[f"[Журнал движений в CRM]({origin}/?purchase=1&tab=accounts)"]
                rows+=[f"- {clean(a['name'])} · по журналу {Decimal(a['net_minor'])/100} ₽" for a in finance["accounts"]]
                rows+= [f"- {m['day']} · {clean(m['source'] or 'Поступление')} → {clean(m['target'] or 'Расход')} · {Decimal(m['amount_minor'])/100} ₽ · {clean(m['reference'])}" for m in finance["movements"][:5]]
                updated=block(original,"crm-accounts",rows)
                if updated!=original:
                    if money_note.is_symlink(): raise ValueError("Некорректный путь сводки")
                    with NamedTemporaryFile(mode="w",dir=folder,delete=False) as f:
                        f.write(updated)
                    tmp=Path(f.name)
                    try:
                        if money_note.exists() and money_note.read_text()!=original:
                            raise ValueError("Сводка счетов изменилась во время обновления")
                        os.replace(tmp,money_note)
                    finally:
                        tmp.unlink(missing_ok=True)
            return results


def obsidian_url(name, folder=CARDS):
    return "obsidian://open?path=" + quote(str(folder / name), safe="")
