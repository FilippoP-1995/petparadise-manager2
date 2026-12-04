import tempfile
import unittest
from pathlib import Path

import app


class BulkDeleteTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (04/12/2026): dall'Archivio si
    # selezionano piu' pratiche (di prova) e si eliminano in blocco, solo
    # amministratore, dopo un riepilogo e una conferma scritta. Le pratiche
    # successive vengono rinumerate, i movimenti in Bilanci delle pratiche
    # eliminate spariscono, il magazzino urne non viene toccato e nessun dato
    # di altre pratiche viene eliminato.

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.headers = {}
        self.handler.path = "/archivio/pratiche"
        self.redirects, self.errors, self.pages = [], [], []
        self.handler.redirect = lambda path: self.redirects.append(path)
        self.handler.send_error = lambda code, msg=None: self.errors.append(code)
        self.handler.send_html = lambda html, *a, **k: self.pages.append(html)
        self.handler.error_page = lambda title, message, back: self.pages.append(title + " " + message)
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
        self.operator = dict(self.admin); self.operator["role"] = "operatore"
        # CR-000001..CR-000006: 2 e 4 sono di prova
        self.ids = {n: self.practice(f"CR-{n:06d}") for n in range(1, 7)}
        self.test_ids = [self.ids[2], self.ids[4]]
        self.keep_ids = [pid for n, pid in self.ids.items() if n not in (2, 4)]

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def practice(self, number, total_text="300"):
        stamp = app.now()
        with app.db() as conn:
            pid = conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,animal_name,total_text)
                                  VALUES(?,?,?,?,?,?,?,?,?)""", (number, "Privato", "Livorno", "Ritirato", stamp, stamp, self.admin["id"], "Rex", total_text)).lastrowid
            mid = conn.execute("""INSERT INTO payment_movements(practice_id,payment_type,payment_channel,amount,paid_at,created_at)
                                  VALUES(?,?,?,?,?,?)""", (pid, "acconto", "D", 100, stamp, stamp)).lastrowid
            inv = conn.execute("INSERT INTO movement_invoices(practice_id,invoice_number,created_at) VALUES(?,?,?)", (pid, f"F-{number}", stamp)).lastrowid
            conn.execute("INSERT INTO movement_invoice_links(invoice_id,payment_movement_id) VALUES(?,?)", (inv, mid))
            bm = conn.execute("""INSERT INTO balance_movements(movement_uuid,practice_id,practice_number_snapshot,movement_date,category,ledger_section,movement_type,amount_cents,idempotency_key,created_at)
                                 VALUES(?,?,?,?,?,?,?,?,?,?)""", (f"u-{number}", pid, number, stamp[:10], "D", "Entrata", "Acconto", 10000, f"k-{number}", stamp)).lastrowid
            conn.execute("""INSERT INTO balance_movements(movement_uuid,practice_id,practice_number_snapshot,movement_date,category,ledger_section,movement_type,amount_cents,related_movement_id,idempotency_key,created_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (f"s-{number}", pid, number, stamp[:10], "D", "Entrata", "Storno", -10000, bm, f"ks-{number}", stamp))
            conn.execute("INSERT INTO practice_items(practice_id,category,label,price,created_at,updated_at) VALUES(?,?,?,?,?,?)", (pid, "urna", "Urna", "50", stamp, stamp))
            conn.execute("INSERT INTO practice_history(practice_id,event_type,created_at) VALUES(?,?,?)", (pid, "Creazione", stamp))
            conn.execute("INSERT INTO whatsapp_messages(practice_id,scheduled_at,created_at,updated_at) VALUES(?,?,?,?)", (pid, stamp, stamp, stamp))
        return pid

    def count(self, table, column="practice_id", ids=None):
        ids = ids or self.test_ids
        marks = ",".join("?" for _ in ids)
        with app.db() as conn:
            return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {column} IN ({marks})", ids).fetchone()[0]

    def numbers(self):
        with app.db() as conn:
            return {row["id"]: row["practice_number"] for row in conn.execute("SELECT id,practice_number FROM practices")}

    def submit(self, ids, confirm="ELIMINA", expected=None, user=None):
        form = {"practice_ids": ",".join(str(i) for i in ids), "confirm_delete": confirm,
                "expected_count": str(len(ids) if expected is None else expected)}
        self.handler.form = lambda: form
        self.handler.bulk_delete_submit(user or self.admin)

    def test_archive_shows_selection_only_to_admin(self):
        self.handler.archive(self.admin)
        page = self.pages[-1]
        self.assertIn("archiveStartSelection(this)", page)
        self.assertIn('class="archive-pick-input"', page)
        self.assertIn('action="/pratiche/elimina-blocco/anteprima"', page)
        self.handler.archive(self.operator)
        self.assertNotIn("archiveStartSelection(this)", self.pages[-1])
        self.assertNotIn('class="archive-pick-input"', self.pages[-1])

    def test_preview_lists_linked_data_and_renumbering_without_changing_anything(self):
        before = self.numbers()
        self.handler.form = lambda: {"practice_ids": ",".join(map(str, self.test_ids))}
        self.handler.bulk_delete_preview_page(self.admin)
        page = self.pages[-1]
        self.assertIn("CR-000002", page); self.assertIn("CR-000004", page)
        self.assertIn("2 movimenti in Bilanci", page)
        self.assertIn("fattura n. F-CR-000002", page)
        self.assertIn("3 altre pratiche cambieranno numero", page)
        self.assertIn("CR-000003 → CR-000002", page)
        self.assertIn("CR-000005 → CR-000003", page)
        self.assertIn("CR-000006 → CR-000004", page)
        self.assertIn('action="/pratiche/elimina-blocco"', page)
        # ogni pratica e' un pannello richiudibile che parte chiuso
        self.assertEqual(page.count('class="section collapsible collapsed bulk-delete-card"'), 2)
        self.assertEqual(self.numbers(), before)
        self.handler.bulk_delete_preview_page(self.operator)
        self.assertEqual(self.errors, [403])

    def test_deletes_only_selected_practices_and_their_data_then_renumbers(self):
        with app.db() as conn:
            urns_before = [tuple(r) for r in conn.execute("SELECT id,quantity FROM urns ORDER BY id")]
        self.submit(self.test_ids)
        self.assertEqual(self.redirects[-1], "/archivio/pratiche?eliminate=2&rinumerate=3")
        for table in ("practices",):
            self.assertEqual(self.count(table, "id"), 0)
        for table in ("payment_movements", "movement_invoices", "balance_movements", "practice_items", "practice_history", "whatsapp_messages"):
            self.assertEqual(self.count(table), 0, table)
        # le altre pratiche e i loro dati restano tutti
        for table in ("payment_movements", "movement_invoices", "balance_movements", "practice_items", "whatsapp_messages"):
            self.assertEqual(self.count(table, ids=self.keep_ids), {"balance_movements": 8}.get(table, 4), table)
        numbers = self.numbers()
        self.assertEqual([numbers[pid] for pid in self.keep_ids], ["CR-000001", "CR-000002", "CR-000003", "CR-000004"])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM movement_invoice_links").fetchone()[0], 4)
            self.assertEqual([tuple(r) for r in conn.execute("SELECT id,quantity FROM urns ORDER BY id")], urns_before)
        self.handler.path = self.redirects[-1]
        self.handler.archive(self.admin)
        self.assertIn("Eliminate definitivamente 2 pratiche. 3 altre pratiche hanno cambiato numero.", self.pages[-1])

    def test_vouchers_keep_their_status_and_calendar_event_survives(self):
        # Richiesta esplicita dell'utente: i buoni usati restano usati, quelli
        # maturati e non usati restano da usare per il veterinario.
        stamp = app.now()
        with app.db() as conn:
            vet = conn.execute("INSERT INTO veterinarians(clinic_name,created_at,updated_at) VALUES(?,?,?)", ("Clinica", stamp, stamp)).lastrowid
            def voucher(practice_id, status):
                return conn.execute("INSERT INTO veterinarian_vouchers(veterinarian_id,practice_id,status,created_at,used_at) VALUES(?,?,?,?,?)",
                                    (vet, practice_id, status, stamp, stamp if status == "Usato" else None)).lastrowid
            used_by_test = voucher(self.keep_ids[0], "Usato")
            conn.execute("UPDATE practices SET used_voucher_id=? WHERE id=?", (used_by_test, self.test_ids[0]))
            used_from_test = voucher(self.test_ids[0], "Usato")
            matured_from_test = voucher(self.test_ids[1], "Maturato")
            event = conn.execute("""INSERT INTO calendar_events(event_type,title,start_at,end_at,created_at,updated_at,linked_practice_id,created_by)
                                    VALUES(?,?,?,?,?,?,?,?)""", ("Ritiro", "Ritiro di prova", stamp, stamp, stamp, stamp, self.test_ids[0], self.admin["id"])).lastrowid
        self.handler.form = lambda: {"practice_ids": ",".join(map(str, self.test_ids))}
        self.handler.bulk_delete_preview_page(self.admin)
        self.assertIn("gli usati restano usati, quelli da usare restano da usare", self.pages[-1])
        self.submit(self.test_ids)
        with app.db() as conn:
            rows = {r["id"]: r for r in conn.execute("SELECT * FROM veterinarian_vouchers WHERE veterinarian_id=?", (vet,))}
            self.assertEqual(len(rows), 3)
            self.assertEqual((rows[used_by_test]["status"], rows[used_by_test]["practice_id"]), ("Usato", self.keep_ids[0]))
            self.assertEqual((rows[used_from_test]["status"], rows[used_from_test]["practice_id"]), ("Usato", None))
            self.assertEqual((rows[matured_from_test]["status"], rows[matured_from_test]["practice_id"], rows[matured_from_test]["used_at"]), ("Maturato", None, None))
            self.assertIsNone(conn.execute("SELECT linked_practice_id FROM calendar_events WHERE id=?", (event,)).fetchone()[0])

    def test_disposal_batch_totals_follow_the_practices_still_linked(self):
        # Segnalazione dell'utente (05/12/2026): eliminata una pratica da uno
        # scarico gia' creato, i kg si aggiornavano ma il totale animali no.
        stamp = app.now()
        with app.db() as conn:
            conn.execute("UPDATE practices SET service_type='Cremazione collettiva',pickup_date='2026-07-15',estimated_weight='10',total_text=''")
            conn.execute("UPDATE practices SET destination_branch='Empoli' WHERE id=?", (self.keep_ids[0],))
        with app.db() as conn:
            batch_id = conn.execute("""INSERT INTO disposal_batches(period_from,period_to,confirmed_at,confirmed_by,total_count,breakdown_json)
                                       VALUES(?,?,?,?,?,?)""", ("2026-07-01", "2026-07-31", stamp, self.admin["id"], 3, '{"Empoli|W": 1, "Livorno|W": 2}')).lastrowid
            for pid in (self.keep_ids[0], self.test_ids[0], self.keep_ids[1]):
                conn.execute("INSERT INTO disposal_batch_practices(batch_id,practice_id) VALUES(?,?)", (batch_id, pid))
        self.handler.path = f"/smaltimenti/storico/{batch_id}"
        self.handler.disposal_batch_detail(self.admin, batch_id)
        self.assertIn("<small>Totale generale</small><b>3</b>", self.pages[-1])
        self.submit(self.test_ids)
        self.handler.disposal_batch_detail(self.admin, batch_id)
        page = self.pages[-1]
        self.assertIn("<small>Totale generale</small><b>2</b>", page)
        self.assertIn("<small>Livorno · Circuito W</small><b>1</b>", page)
        self.assertIn("<small>Empoli · Circuito W</small><b>1</b>", page)
        self.assertIn("<b>20 kg</b>", page)
        self.handler.path = "/smaltimenti"
        self.handler.disposal_page(self.admin)
        self.assertIn("<td><b>2</b></td>", self.pages[-1])

    def test_wrong_confirmation_non_admin_changed_selection_or_foreign_link_delete_nothing(self):
        before = self.numbers()
        self.submit(self.test_ids, confirm="elimin")
        self.assertIn("Conferma mancante", self.pages[-1])
        self.submit(self.test_ids, user=self.operator)
        self.assertEqual(self.errors, [403])
        self.submit(self.test_ids, expected=5)
        self.assertIn("Selezione cambiata", self.pages[-1])
        # un movimento di Bilanci di una pratica NON selezionata collegato a
        # uno di una pratica selezionata blocca tutto
        stamp = app.now()
        with app.db() as conn:
            target = conn.execute("SELECT id FROM balance_movements WHERE practice_id=? AND movement_type='Acconto'", (self.test_ids[0],)).fetchone()[0]
            conn.execute("""INSERT INTO balance_movements(movement_uuid,practice_id,movement_date,category,ledger_section,movement_type,amount_cents,related_movement_id,idempotency_key,created_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?)""", ("x", self.keep_ids[0], stamp[:10], "D", "Entrata", "Rettifica", 500, target, "kx", stamp))
        self.submit(self.test_ids)
        self.assertIn("Eliminazione non eseguita", self.pages[-1])
        # nel riepilogo la pratica che blocca resta aperta, le altre chiuse
        self.handler.form = lambda: {"practice_ids": ",".join(map(str, self.test_ids))}
        self.handler.bulk_delete_preview_page(self.admin)
        self.assertEqual(self.pages[-1].count('class="section collapsible bulk-delete-card"'), 1)
        self.assertEqual(self.pages[-1].count('class="section collapsible collapsed bulk-delete-card"'), 1)
        self.assertEqual(self.numbers(), before)
        self.assertEqual(self.count("balance_movements"), 4)


if __name__ == "__main__":
    unittest.main()
