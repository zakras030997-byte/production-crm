"""Файлы накладных на локальном стенде и их привязка к одному приходу."""
from hashlib import sha256
from html import escape
from pathlib import PurePath

MAX_SIZE = 10 * 1024 * 1024
FILE_TYPES = {".pdf": ("%PDF-",), ".png": ("\x89PNG\r\n\x1a\n",), ".jpg": ("\xff\xd8\xff",), ".jpeg": ("\xff\xd8\xff",)}
DOCUMENT_ERROR = "Документ не относится к поставщику и заказу этой приёмки."


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS crm_document_files(
        document_id INTEGER PRIMARY KEY REFERENCES documents(id),
        filename TEXT NOT NULL, sha256 TEXT NOT NULL, body BLOB NOT NULL)""")


def ready(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE name='crm_document_files'").fetchone() is not None


def bind(db, receipt, document):
    row = db.execute("""SELECT d.relative_path,f.sha256
        FROM receipts i JOIN items it ON it.id=i.item_id
        JOIN documents d ON d.purchase_id=it.purchase_id AND d.organization_id=i.organization_id
        JOIN crm_document_files f ON f.document_id=d.id
        WHERE i.id=? AND i.accepted=1 AND d.id=?""", (receipt, document)).fetchone()
    if not row:
        raise ValueError(DOCUMENT_ERROR)
    reference, digest = row
    if db.execute("""SELECT 1 FROM receipt_documents rd JOIN receipts r ON r.id=rd.receipt_id
        JOIN items i ON i.id=r.item_id JOIN documents d ON d.purchase_id=i.purchase_id
        AND d.relative_path=rd.document WHERE d.id=? AND rd.receipt_id!=?""",(document,receipt)).fetchone():
        raise ValueError("Накладная уже зарегистрирована для другой приёмки.")
    existing = db.execute("SELECT document_id,sha256 FROM purchase_evidence WHERE receipt_id=?", (receipt,)).fetchone()
    if existing == (document,digest):
        return
    if existing or db.execute("SELECT 1 FROM purchase_evidence WHERE document_id=?", (document,)).fetchone():
        raise ValueError("Накладная уже связана с другой записью либо у приёмки уже есть файл.")
    db.execute("INSERT INTO purchase_evidence(document_id,receipt_id,sha256) VALUES(?,?,?)",
               (document,receipt,digest))
    db.execute("UPDATE receipt_documents SET document=? WHERE receipt_id=?",(reference,receipt))


def upload(db, purchase, document, receipt, name, data):
    name = PurePath(name.replace(chr(92),"/")).name
    signatures = FILE_TYPES.get(PurePath(name).suffix.lower(), ())
    if not 0 < len(data) <= MAX_SIZE or not any(data.startswith(sig.encode("latin1")) for sig in signatures):
        raise ValueError("Выберите файл PDF, PNG или JPEG размером до 10 МБ.")
    digest = sha256(data).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM documents WHERE id=? AND purchase_id=?",(document,purchase)).fetchone():
            raise ValueError("Накладная не найдена в этом заказе.")
        prior = db.execute("SELECT sha256 FROM crm_document_files WHERE document_id=?",(document,)).fetchone()
        if prior and prior[0]!=digest:
            raise ValueError("У накладной уже есть другой файл.")
        if not prior:
            db.execute("INSERT INTO crm_document_files VALUES(?,?,?,?)",(document,name,digest,data))
        if receipt:
            bind(db,receipt,document)
        else:
            db.execute("UPDATE crm_revision SET revision=revision+1")
            db.execute("INSERT OR REPLACE INTO crm_pending_cards SELECT ?,revision FROM crm_revision",(purchase,))


def links(db,purchase):
    if not ready(db):
        return []
    return db.execute("""SELECT d.id,d.kind,f.filename,rd.receipt_id,d.checked
        FROM documents d JOIN receipt_documents rd ON rd.document=d.relative_path
        JOIN receipts r ON r.id=rd.receipt_id JOIN items i ON i.id=r.item_id AND i.purchase_id=d.purchase_id
        LEFT JOIN crm_document_files f ON f.document_id=d.id
        WHERE d.purchase_id=? ORDER BY d.id""",(purchase,)).fetchall()


def panel(db,purchase,live,scope,role=None):
    parts=[]
    for doc,kind,name,receipt,checked in links(db,purchase):
        organization=db.execute("SELECT organization_id FROM documents WHERE id=?",(doc,)).fetchone()[0]
        if scope not in (None,"all",str(organization)): continue
        action=""
        if name:
            action=f'<a href="/documents/file?id={doc}">{escape(name)}</a>'
            if live and role in ("owner","accountant") and not checked:
                action+=f'''<form method="post" action="/operator/check">
                <input type="hidden" name="purchase" value="{purchase}">
                <input type="hidden" name="document" value="{doc}">
                <button>Отметить накладную сверенной</button></form>'''
        elif live and organization is not None:
            action=f'''<form method="post" enctype="multipart/form-data" action="/documents/file">
                <input type="hidden" name="purchase" value="{purchase}">
                <input type="hidden" name="document" value="{doc}">
                <input type="hidden" name="receipt" value="{receipt}">
                <label>Файл накладной <input required type="file" name="file" accept=".pdf,.png,.jpg,.jpeg"></label>
                <button>Прикрепить</button></form>'''
        status="проверена" if checked else "требует проверки"
        if checked and role:
            checked_by=db.execute("""SELECT actor,recorded_at FROM crm_operator_audit
                WHERE action='documents.update' AND entity=? ORDER BY id DESC LIMIT 1""",(str(doc),)).fetchone()
            if checked_by:
                status+=f" · {escape(checked_by[0])} · {escape(checked_by[1])} UTC"
        if action: parts.append(f'<div><p><b>{escape(kind)}</b> · {status}</p>{action}</div>')
    return '<section data-pane="documents"><h3>Файлы накладных</h3>'+''.join(parts)+'</section>' if parts else ''
