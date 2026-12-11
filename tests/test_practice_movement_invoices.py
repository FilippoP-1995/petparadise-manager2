import tempfile
import unittest
from pathlib import Path

import app


class PracticeMovementInvoiceTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (11/12/2026): la fattura inserita
    # dalla finestra di pagamento compare anche nella sezione Fattura del
    # riepilogo (una casella per fattura, affiancate), modificabile da
    # entrambe le parti; la casella della fattura della pratica resta.

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.headers = {}
        self.handler.path = "/pratiche/1"
        self.redirects, self.pages, self.errors = [], [], []
        self.handler.redirect = lambda url: self.redirects.append(url)
        self.handler.send_html = lambda html, *a, **k: self.pages.append(html)
        self.handler.send_error = lambda code, msg=None: self.errors.append(code)
        stamp = app.now()
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
            self.pid = conn.execute(
                """INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,
                   animal_name,service_type,payment_status,price_cremation,total_service)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("CR-FATT-1", "Privato", "Livorno", "Ritirato", stamp, stamp, self.admin["id"], "Rex",
                 "Cremazione singola", "Da saldare", "380", "380"),
            ).lastrowid

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def pay(self, kind, amount, number, day):
        self.handler.form = lambda: {"macroarea": kind, f"{kind}_data": day, f"{kind}_totale": amount,
                                     f"{kind}_circuito": "W", f"{kind}_modalita": "Pos",
                                     f"{kind}_fattura_totale": amount, f"{kind}_fattura_data": day,
                                     f"{kind}_fattura_numero": number}
        self.handler.save_payment_macroarea(self.admin, self.pid)

    def summary(self):
        self.handler.practice(self.admin, self.pid)
        return self.pages[-1].split('<div class="kv full invoice-boxes">')[1].split("</div></div></div>")[0]

    def invoices(self):
        with app.db() as conn:
            return conn.execute("SELECT * FROM movement_invoices WHERE practice_id=? ORDER BY id", (self.pid,)).fetchall()

    def test_payment_invoices_appear_in_summary_side_by_side_and_manual_box_stays(self):
        self.pay("acconto", "100,00", "809", "2026-12-10")
        self.pay("saldo", "280,00", "810", "2026-12-11")
        box = self.summary()
        first, second = self.invoices()
        self.assertIn(f'action="/pratiche/{self.pid}/fattura-movimento/{first["id"]}"', box)
        self.assertIn(f'action="/pratiche/{self.pid}/fattura-movimento/{second["id"]}"', box)
        self.assertIn("<small>Fattura · Acconto W</small>", box)
        self.assertIn("<small>Fattura · Saldo W</small>", box)
        self.assertIn('value="809"', box)
        self.assertIn('value="810"', box)
        self.assertIn('value="2026-12-11"', box)
        self.assertIn('value="280.00"', box)
        # la casella della fattura della pratica resta sempre
        self.assertIn(f'action="/pratiche/{self.pid}/fattura"', box)
        self.assertIn("<small>Altra fattura</small>", box)
        self.assertIn("FARE FATTURA", box)

    def test_without_payment_invoices_only_the_practice_box_is_shown(self):
        box = self.summary()
        self.assertNotIn("fattura-movimento", box)
        self.assertIn("<small>Fattura</small>", box)

    def test_editing_from_summary_updates_the_payment_window_data(self):
        self.pay("saldo", "280,00", "810", "2026-12-11")
        (invoice,) = self.invoices()
        self.handler.form = lambda: {"invoice_number": "811", "invoice_date": "2026-12-12", "invoice_total": "290,50",
                                     "practice_view": f"/pratiche/{self.pid}"}
        self.handler.save_practice_movement_invoice(self.admin, self.pid, invoice["id"])
        self.assertEqual(self.redirects[-1], f"/pratiche/{self.pid}")
        (invoice,) = self.invoices()
        self.assertEqual((invoice["invoice_number"], invoice["invoice_date"], invoice["invoice_total"]), ("811", "2026-12-12", "290.50"))
        # la finestra di pagamento legge la stessa riga
        with app.db() as conn:
            _movement, linked = app.latest_movement_and_invoice(conn, self.pid, "saldo")
            history = conn.execute("SELECT * FROM practice_history WHERE practice_id=? AND event_type='Fattura pagamento'", (self.pid,)).fetchone()
        self.assertEqual(linked["invoice_number"], "811")
        self.assertIn("810", history["old_value"])
        self.assertIn("811", history["new_value"])
        # nessuna fattura in piu' sulla pratica
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT invoice_number FROM practices WHERE id=?", (self.pid,)).fetchone()[0] or "", "")

    def test_editing_from_payment_window_shows_in_summary(self):
        self.pay("saldo", "280,00", "810", "2026-12-11")
        self.pay("saldo", "280,00", "812", "2026-12-11")
        self.assertEqual(len(self.invoices()), 1)
        self.assertIn('value="812"', self.summary())

    def test_invalid_or_foreign_invoice_is_refused(self):
        self.pay("saldo", "280,00", "810", "2026-12-11")
        (invoice,) = self.invoices()
        errors = []
        self.handler.practice = lambda user, pid, error="": errors.append(error)
        self.handler.form = lambda: {"invoice_number": "", "invoice_date": "", "invoice_total": ""}
        self.handler.save_practice_movement_invoice(self.admin, self.pid, invoice["id"])
        self.handler.form = lambda: {"invoice_number": "9", "invoice_date": "12/12/2026", "invoice_total": ""}
        self.handler.save_practice_movement_invoice(self.admin, self.pid, invoice["id"])
        self.handler.form = lambda: {"invoice_number": "9", "invoice_date": "", "invoice_total": "abc"}
        self.handler.save_practice_movement_invoice(self.admin, self.pid, invoice["id"])
        self.assertEqual(len(errors), 3)
        self.handler.form = lambda: {"invoice_number": "9"}
        self.handler.save_practice_movement_invoice(self.admin, self.pid + 99, invoice["id"])
        self.assertEqual(self.errors, [404])
        self.assertEqual(self.invoices()[0]["invoice_number"], "810")


if __name__ == "__main__":
    unittest.main()
