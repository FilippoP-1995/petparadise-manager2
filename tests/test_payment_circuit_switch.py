import re
import tempfile
import unittest
from pathlib import Path

import app


class PaymentCircuitSwitchTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (27/10/2026): pratica creata con il solo
    # totale W, poi il cliente cambia idea e paga su D dalla finestra
    # Pagamento. Se la pratica non ha un TOTALE D lo compila il pagamento:
    # acconto -> Totale D concordato indicato nella finestra; saldo -> tutto
    # l'incassato su D. Il totale W resta solo come riferimento. Un TOTALE D
    # gia' scritto non viene mai toccato.

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.headers = {}
        self.responses = []
        self.handler.send_json = lambda obj, status=200: self.responses.append((obj, status))
        self.redirects = []
        self.handler.redirect = lambda path: self.redirects.append(path)
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def w_practice(self, number="CR-W400", total_text=""):
        stamp = app.now()
        with app.db() as conn:
            return conn.execute(
                """INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,
                   animal_name,species,service_type,price_cremation,total_service,remaining_balance,total_text,payment_status)
                   VALUES(?,'Privato','Livorno','In programma',?,?,?,'Shana','Cane','Cremazione singola','400','400','400',?,'Da saldare')""",
                (number, stamp, stamp, self.admin["id"], total_text)).lastrowid

    def pay(self, pid, kind, amount, channel, agreed="", token="k"):
        form = {"ajax": "1", "macroarea": kind, f"{kind}_data": "2026-10-27", f"{kind}_totale": amount,
                f"{kind}_circuito": channel, f"{kind}_modalita": "Contanti", "balance_idempotency_key": f"{token}-{kind}-{amount}"}
        if agreed:
            form[f"{kind}_totale_d_concordato"] = agreed
        self.handler.form = lambda: form
        self.handler.save_payment_macroarea(self.admin, pid)
        return self.responses[-1]

    def row(self, pid):
        with app.db() as conn:
            return conn.execute("SELECT * FROM practices WHERE id=?", (pid,)).fetchone()

    def balance(self, pid):
        with app.db() as conn:
            return [(r["category"], r["amount_cents"]) for r in conn.execute(
                "SELECT category,amount_cents FROM balance_movements WHERE practice_id=? ORDER BY id", (pid,))]

    def summary(self, pid):
        rendered = []
        self.handler.send_html = lambda html, *a: rendered.append(html)
        self.handler.path = f"/pratiche/{pid}"
        self.handler.practice(self.admin, pid)
        match = re.search(r'<small>(Totale pagato|Totale da pagare) ([WD])</small><b>([^<]*)</b>', rendered[-1])
        return match.groups(), rendered[-1]

    def test_saldo_on_d_without_total_d_sets_total_d_to_what_was_collected(self):
        pid = self.w_practice()
        response, status = self.pay(pid, "saldo", "330", "D")
        self.assertEqual(status, 200, response)
        practice = self.row(pid)
        self.assertEqual((practice["total_text"], practice["deposit_final"], practice["remaining_final"], practice["payment_status"]),
                         ("330.00", "330.00", "0.00", "Pagato"))
        self.assertEqual(self.balance(pid), [("D", 33000)])
        (label, channel, amount), page = self.summary(pid)
        self.assertEqual((label, channel, amount), ("Totale pagato", "D", "€ 330,00"))
        with app.db() as conn:
            history = conn.execute("SELECT old_value,new_value,note FROM practice_history WHERE practice_id=? AND event_type='Modifica TOTALE D'", (pid,)).fetchone()
        self.assertEqual((history["old_value"], history["new_value"]), ("", "330.00"))
        self.assertIn("incassato sul circuito D", history["note"])

    def test_acconto_on_d_needs_the_agreed_total_d_and_never_half_saves(self):
        pid = self.w_practice()
        response, status = self.pay(pid, "acconto", "100", "D")
        self.assertEqual(status, 400)
        self.assertIn("Totale D concordato", response["error"])
        response, status = self.pay(pid, "acconto", "100", "D", agreed="80")
        self.assertEqual(status, 400)
        self.assertIn("non può essere inferiore all'acconto", response["error"])
        self.assertEqual(self.balance(pid), [])
        self.assertFalse(self.row(pid)["total_text"])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) n FROM payment_movements WHERE practice_id=?", (pid,)).fetchone()["n"], 0)

    def test_acconto_with_agreed_total_then_saldo_closes_the_d_circuit(self):
        pid = self.w_practice()
        self.assertEqual(self.pay(pid, "acconto", "100", "D", agreed="330")[1], 200)
        practice = self.row(pid)
        self.assertEqual((practice["total_text"], practice["deposit_final"], practice["remaining_final"], practice["payment_status"]),
                         ("330.00", "100.00", "230.00", "Acconto"))
        self.assertEqual(self.summary(pid)[0], ("Totale da pagare", "D", "€ 230,00"))
        self.assertEqual(self.pay(pid, "saldo", "230", "D")[1], 200)
        practice = self.row(pid)
        # Il Totale D concordato resta: il saldo non lo ricalcola.
        self.assertEqual((practice["total_text"], practice["deposit_final"], practice["remaining_final"], practice["payment_status"]),
                         ("330.00", "330.00", "0.00", "Pagato"))
        self.assertEqual(self.balance(pid), [("D", 10000), ("D", 23000)])

    def test_existing_total_d_and_w_payments_are_left_alone(self):
        with_total = self.w_practice("CR-D350", total_text="350")
        self.pay(with_total, "saldo", "330", "D")
        self.assertEqual((self.row(with_total)["total_text"], self.row(with_total)["remaining_final"]), ("350", "20.00"))
        w_only = self.w_practice("CR-W")
        self.pay(w_only, "saldo", "400", "W")
        self.assertFalse(self.row(w_only)["total_text"])
        self.assertEqual(self.summary(w_only)[0], ("Totale pagato", "W", "€ 400,00"))

    def test_split_payment_w_then_d_stays_as_before(self):
        # Pagamento diviso (scelta dell'utente: resta come prima): acconto su W
        # con fattura, saldo su D. Nessun Totale D automatico, il W resta il
        # circuito della pratica con la sua rimanenza.
        pid = self.w_practice("CR-SPLIT")
        self.assertEqual(self.pay(pid, "acconto", "100", "W")[1], 200)
        _, page = self.summary(pid)
        # Il saldo non propone il Totale D (c'e' gia' un pagamento su W).
        # L'acconto si': spostarlo su D sarebbe un cambio completo di
        # circuito (vedi test_correcting_*, richiesta del 20/11/2026).
        self.assertNotIn("il TOTALE D diventa quanto incassato su D", page)
        self.assertEqual(self.pay(pid, "saldo", "200", "D")[1], 200)
        practice = self.row(pid)
        self.assertFalse(practice["total_text"])
        self.assertEqual((practice["deposit"], practice["remaining_balance"], practice["deposit_final"], practice["payment_status"]),
                         ("100.00", "300.00", "200.00", "Pagato"))
        self.assertEqual(self.balance(pid), [("W", 10000), ("D", 20000)])

    def w280_practice(self, number):
        pid = self.w_practice(number)
        with app.db() as conn:
            conn.execute("UPDATE practices SET price_cremation='280',total_service='280',remaining_balance='280' WHERE id=?", (pid,))
        return pid

    def test_correcting_a_w_saldo_into_a_new_amount_on_d_becomes_the_total_d(self):
        # Esempio dell'utente (20/11/2026): pratica con Totale W 280; dalla
        # finestra Pagamento del riepilogo l'incasso diventa 230 su D. Vale
        # come vero incasso 230 D: TOTALE D 230 nella pratica, bilanci D 230,
        # niente W 280 rimasto da riscuotere.
        pid = self.w280_practice("CR-W280")
        self.assertEqual(self.pay(pid, "saldo", "280", "W", token="prima")[1], 200)
        _, page = self.summary(pid)
        self.assertIn("il TOTALE D diventa quanto incassato su D", page)
        self.assertEqual(self.pay(pid, "saldo", "230", "D", token="dopo")[1], 200)
        practice = self.row(pid)
        self.assertEqual((practice["total_text"], practice["deposit"], practice["deposit_final"], practice["remaining_final"], practice["payment_status"]),
                         ("230.00", "0.00", "230.00", "0.00", "Pagato"))
        self.assertEqual(self.balance(pid), [("W", 28000), ("W", -28000), ("D", 23000)])
        self.assertEqual(self.summary(pid)[0], ("Totale pagato", "D", "€ 230,00"))
        from balance_service import BalanceFilters, get_outstanding_balances
        with app.db() as conn:
            outstanding = [row for row in get_outstanding_balances(conn, filters=BalanceFilters(date_to="2099-12-31")) if row.practice_id == pid]
        self.assertEqual(outstanding, [])

    def test_correcting_a_w_acconto_onto_d_asks_the_agreed_total_d(self):
        pid = self.w280_practice("CR-ACC")
        self.assertEqual(self.pay(pid, "acconto", "100", "W", token="prima")[1], 200)
        _, page = self.summary(pid)
        self.assertIn('name="acconto_totale_d_concordato"', page)
        response, status = self.pay(pid, "acconto", "100", "D", token="dopo")
        self.assertEqual(status, 400)
        self.assertIn("Totale D concordato", response["error"])
        self.assertEqual(self.pay(pid, "acconto", "100", "D", agreed="230", token="dopo2")[1], 200)
        practice = self.row(pid)
        self.assertEqual((practice["total_text"], practice["deposit_final"], practice["remaining_final"], practice["payment_status"]),
                         ("230.00", "100.00", "130.00", "Acconto"))

    def test_extra_payment_on_d_does_not_invent_a_total_d(self):
        pid = self.w_practice()
        self.handler.form = lambda: {"ajax": "1", "extra_circuito": "D", "extra_data": "2026-10-27", "extra_totale": "50",
                                     "extra_modalita": "Contanti", "balance_idempotency_key": "extra-1"}
        self.handler.save_payment_extra(self.admin, pid)
        self.assertFalse(self.row(pid)["total_text"])

    def test_practice_creation_follows_the_same_rule(self):
        errors = []
        self.handler.new_page = lambda user, draft=None, error="", error_field="": errors.append((error, error_field))
        base = {"operator_name": "FILIPPO", "service_type": "Cremazione singola", "request_origin": "Privato", "provenance": "L",
                "owner_first_name": "Mario", "owner_last_name": "Verdi", "owner_phone": "3471234567", "owner_tax_code": "Y",
                "owner_street": "Via", "owner_city": "Livorno", "owner_province": "LI", "owner_zip": "57100", "price_cremation": "400"}
        self.handler.form = lambda: {**base, "acconto_d_totale": "100", "acconto_d_data": "2026-10-27"}
        self.handler.create_practice(self.admin)
        self.assertEqual(errors[-1], ("Per un acconto sul circuito D compila il TOTALE D concordato con il cliente.", "total_text"))
        self.assertEqual(self.redirects, [])
        self.handler.form = lambda: {**base, "saldo_d_totale": "330", "saldo_d_data": "2026-10-27", "saldo_d_totale_touched": "1"}
        self.handler.create_practice(self.admin)
        pid = int(self.redirects[-1].rsplit("/", 1)[-1])
        practice = self.row(pid)
        self.assertEqual((practice["total_text"], practice["remaining_final"], practice["payment_status"]), ("330.00", "0.00", "Pagato"))

    def test_payment_window_shows_agreed_total_field_and_w_reference(self):
        pid = self.w_practice()
        _, page = self.summary(pid)
        self.assertIn('name="acconto_totale_d_concordato"', page)
        self.assertIn("Indica il prezzo concordato in D".lower(), page.lower())
        self.assertIn("il TOTALE D diventa quanto incassato su D", page)
        self.assertIn("[data-macroarea-agreed-d][hidden]{display:none!important}", app.CSS)
        self.assertIn("const agreed=form.querySelector('[data-macroarea-agreed-d]');", app.APP_JS)
        self.assertNotIn("Circuito W · solo riferimento", page)
        self.pay(pid, "saldo", "330", "D")
        _, page = self.summary(pid)
        # Pratica ormai su D: niente piu' campo/nota, e il W non e' "da pagare".
        self.assertNotIn('name="acconto_totale_d_concordato"', page)
        self.assertIn("Circuito W · solo riferimento", page)
        self.assertIn("Non da pagare: la pratica è sul circuito D", page)


if __name__ == "__main__":
    unittest.main()


class SplitPaymentClosedTests(PaymentCircuitSwitchTests):
    """Richiesta esplicita dell'utente (30/12/2026, pratica CR-000393 di
    Banjo): totale 490 W, acconto 100 W, poi saldo 320 su D. Il saldo chiude
    la pratica: niente da riscuotere, riepilogo "€ 100,00 W + € 320,00 D"."""

    def banjo(self, number="CR-000393"):
        pid = self.w_practice(number)
        with app.db() as conn:
            conn.execute("UPDATE practices SET price_cremation='490',total_service='490',remaining_balance='490' WHERE id=?", (pid,))
        return pid

    def outstanding(self):
        from balance_service import get_outstanding_balances, normalize_filters
        with app.db() as conn:
            return [(o.practice_number, o.remaining_cents) for o in get_outstanding_balances(
                conn, filters=normalize_filters(date_from="2026-01-01", date_to="2026-12-31"))]

    def assert_split_closed(self, pid):
        practice = self.row(pid)
        self.assertEqual(practice["payment_status"], "Pagato")
        self.assertEqual(self.outstanding(), [])
        rendered = []
        self.handler.send_html = lambda html, *a: rendered.append(html)
        self.handler.path = f"/pratiche/{pid}"
        self.handler.practice(self.admin, pid)
        page = rendered[-1]
        self.assertIn('<small>Totale pagato</small><b>€ 100,00 W + € 320,00 D</b>', page)
        self.assertIn("Già pagato € 100,00 · chiuso con il saldo su D", page)
        self.assertNotIn("Rimanenza € 390,00", page)
        rows = self.handler.practice_rows([practice], show_financials=True)
        self.assertIn("€ 100,00 W + € 320,00 D", rows)

    def test_acconto_w_then_saldo_d_closes_the_practice(self):
        pid = self.banjo()
        self.assertEqual(self.pay(pid, "acconto", "100", "W")[1], 200)
        self.assertEqual(self.outstanding(), [("CR-000393", 39000)])
        self.assertEqual(self.pay(pid, "saldo", "320", "D")[1], 200)
        self.assert_split_closed(pid)
        self.assertFalse(self.row(pid)["total_text"])
        self.assertEqual(self.balance(pid), [("W", 10000), ("D", 32000)])

    def test_saldo_w_corrected_onto_d_closes_the_practice(self):
        pid = self.banjo()
        self.pay(pid, "acconto", "100", "W")
        self.pay(pid, "saldo", "390", "W", token="prima")
        self.assertEqual(self.pay(pid, "saldo", "320", "D", token="dopo")[1], 200)
        self.assert_split_closed(pid)

    def test_same_circuit_or_open_split_keeps_the_remaining(self):
        # acconto W + saldo W: nessun pagamento diviso
        pid = self.banjo("CR-SAME")
        self.pay(pid, "acconto", "100", "W")
        self.pay(pid, "saldo", "390", "W")
        with app.db() as conn:
            self.assertEqual(app.split_payment_amounts(conn), {})
        # acconto W + pagamento extra su D (non un saldo): resta da riscuotere
        pid2 = self.banjo("CR-EXTRA")
        self.pay(pid2, "acconto", "100", "W")
        self.handler.form = lambda: {"extra_data": "2026-10-27", "extra_totale": "50", "extra_circuito": "D",
                                     "extra_modalita": "Contanti", "balance_idempotency_key": "extra"}
        self.handler.save_payment_extra(self.admin, pid2)
        with app.db() as conn:
            self.assertNotIn(pid2, app.split_payment_amounts(conn))
        self.assertIn("CR-EXTRA", [number for number, _ in self.outstanding()])

    def alive_ledger(self, pid):
        with app.db() as conn:
            return [(r["category"], r["amount_cents"]) for r in conn.execute(
                """SELECT category,amount_cents FROM balance_movements b WHERE practice_id=? AND amount_cents>0
                   AND NOT EXISTS(SELECT 1 FROM balance_movements r WHERE r.related_movement_id=b.id AND r.movement_type='Storno')
                   ORDER BY id""", (pid,))]

    def test_restart_repair_never_rewrites_a_split_saldo(self):
        pid = self.banjo()
        self.pay(pid, "acconto", "100", "W")
        self.pay(pid, "saldo", "320", "D")
        app.init_db()  # riavvio: bonifica automatica dei Bilanci
        app.init_db()
        self.assertEqual(self.alive_ledger(pid), [("W", 10000), ("D", 32000)])
        self.assert_split_closed(pid)

    def test_split_ruined_by_old_repair_is_fixed_by_saving_the_saldo_again(self):
        import balance_repair
        pid = self.banjo()
        self.pay(pid, "acconto", "100", "W")
        self.pay(pid, "saldo", "320", "D")
        # vecchio comportamento: la bonifica all'avvio trasformava 320 D in 390 W
        original = balance_repair.split_payment_practice_ids
        balance_repair.split_payment_practice_ids = lambda connection, ids=None: []
        try:
            app.init_db()
        finally:
            balance_repair.split_payment_practice_ids = original
        self.assertEqual(self.alive_ledger(pid), [("W", 10000), ("W", 39000)])
        # rimedio: riaprire la finestra Pagamento e salvare di nuovo il saldo 320 D
        self.assertEqual(self.pay(pid, "saldo", "320", "D", token="rimedio")[1], 200)
        app.init_db()
        self.assertEqual(sorted(self.alive_ledger(pid)), [("D", 32000), ("W", 10000)])
        self.assert_split_closed(pid)
