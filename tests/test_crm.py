"""Exercise the public build on generated data over MCP stdio and HTTP."""
import base64
from contextlib import closing
from datetime import date
from http.client import HTTPConnection
from pathlib import Path
import secrets
import socket
import sqlite3
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from urllib.parse import urlencode

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import crm
from settings import ROOT
from setup_demo import initialize


class PublicCRMTest(IsolatedAsyncioTestCase):
    async def test_purchase_workflow(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            database, cards = folder / "crm.sqlite3", folder / "cards"
            username, password = "test-owner", secrets.token_urlsafe(24)
            initialize(database, cards, username, password)
            credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
            origin = "http://127.0.0.1:18765"

            def http(route, fields=None, *, body=None, headers=None, auth=True):
                supplied = {"Origin": origin, **(headers or {})}
                if auth:
                    supplied["Authorization"] = "Basic " + credentials
                if fields is not None:
                    body = urlencode(fields)
                client_socket, peer = socket.socketpair()
                for stream in (client_socket, peer):
                    stream.settimeout(10)

                def handle():
                    with peer:
                        crm.Stand(peer, ("127.0.0.1", 0), None)

                worker = Thread(target=handle, daemon=True)
                worker.start()
                with closing(HTTPConnection("127.0.0.1", 18765, timeout=10)) as client:
                    client.sock = client_socket
                    client.request("GET" if body is None else "POST", route, body, supplied)
                    response = client.getresponse()
                    return response.status, response.read()

            params = StdioServerParameters(command=sys.executable, args=["-B", str(ROOT / "crm_mcp.py")],
                                          env={"CRM_DATA_DIR": str(folder)})
            with patch.object(crm, "DATABASE", database), patch.object(crm, "CARD_DIR", cards):
                self.assertEqual(http("/", auth=False)[0], 401)
                code, page = http("/")
                self.assertEqual(code, 200)
                self.assertIn("Учебная закупка кабеля".encode(), page)
                self.assertNotIn(b'data-tab="tools"', page)

                async with stdio_client(params) as streams, ClientSession(*streams) as client:
                    initialized = await client.initialize()
                    self.assertIn("crm_agent_context", initialized.instructions)
                    self.assertEqual(len((await client.list_tools()).tools), 16)
                    self.assertIn("crm_workflow", {p.name for p in (await client.list_prompts()).prompts})

                    async def call(name, args, *, error=False):
                        result = await client.call_tool(name, args)
                        self.assertEqual(result.isError, error, result)
                        return result.structuredContent

                    context = await call("crm_agent_context", {"task": "receiving"})
                    self.assertEqual(context["mode"], "single_admin")
                    self.assertIn("crm_draft_stock_receipt", context["tools"])
                    before = await call("crm_stock_read", {})
                    order = before["orders"][0]["order_number"]
                    self.assertEqual(float(before["orders"][0]["awaiting"]), 5)
                    readiness = dict(purchase_number=order, agreed_total_rub="100.05")
                    self.assertFalse((await call("crm_check_purchase_close", readiness))["ready"])
                    day = date.today().isoformat()
                    draft = dict(order_number=order, quantity="3", waybill="SYNTHETIC-001", day=day)
                    await call("crm_stock_receive", draft, error=True)
                    pending = await call("crm_draft_stock_receipt", draft)
                    await call("crm_draft_stock_receipt", draft | {"quantity": "2"}, error=True)
                    self.assertEqual(pending["state"], "pending_confirmation")
                    fields = {"purchase": order, "draft": pending["draft_token"]}
                    self.assertEqual(http("/operator/receive", fields)[0], 303)
                    self.assertEqual(float((await call("crm_stock_read", {}))["orders"][0]["awaiting"]), 2)
                    self.assertEqual((await call("crm_draft_stock_receipt", draft))["state"], "already_recorded")
                    remaining = await call("crm_draft_stock_receipt", draft | {"quantity": "2", "waybill": "SYNTHETIC-002"})
                    self.assertEqual(http("/operator/receive", fields | {"draft": remaining["draft_token"]})[0], 303)
                    purchase = await call("crm_business_read", {"purchase_number": order})
                    self.assertEqual(len(purchase["documents"]), 2)
                    for document in purchase["documents"]:
                        boundary = "test-upload-boundary"
                        file_data = b"%PDF-1.7\n% Generated test example\n"
                        parts = [
                            f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
                            for key, value in dict(purchase=order, document=document["id"], receipt=document["receipt_id"]).items()
                        ]
                        parts.extend([
                            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="synthetic.pdf"\r\n'
                            'Content-Type: application/pdf\r\n\r\n'.encode(),
                            file_data, f'\r\n--{boundary}--\r\n'.encode(),
                        ])
                        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
                        self.assertEqual(http("/documents/file", body=b"".join(parts), headers=headers)[0], 303)
                        self.assertEqual(http(f"/documents/file?id={document['id']}"), (200, file_data))
                        self.assertEqual(http("/operator/check", {"purchase": order, "document": document["id"]})[0], 303)

                    self.assertEqual(http("/accounts/create", {"purchase": order, "name": "Demo account"})[0], 303)
                    account = (await call("crm_accounts_read", {}))["accounts"][0]["id"]
                    payment = dict(purchase=order, supplier=1, source=account, reference="DEMO-PAYMENT", day=day, amount="100.05")
                    self.assertEqual(http("/operator/pay", payment)[0], 303)
                    self.assertEqual(http("/operator/pay", payment)[0], 303)
                    self.assertTrue((await call("crm_check_purchase_close", readiness))["ready"])
                    self.assertEqual(http("/operator/close", {"purchase": order, "agreed": "100.05"})[0], 303)
                    final = await call("crm_business_read", {"purchase_number": order})
                    self.assertEqual((final["status"], final["paid_minor"], final["payment_count"]), ("Закрыта", 10005, 1))

            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertTrue(any("Закрыта" in p.read_text() for p in cards.glob("*.md")))

    async def test_empty_initializer(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            database, cards = folder / "empty.sqlite3", folder / "cards"
            initialize(database, cards, "test-owner", secrets.token_urlsafe(24), seed=False)
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM purchases").fetchone(), (0,))
                self.assertEqual(db.execute("SELECT count(*) FROM crm_operators").fetchone(), (1,))
