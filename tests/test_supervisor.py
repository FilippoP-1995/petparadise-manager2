import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import app
import balance_service


class SupervisorBase(unittest.TestCase):
    """Profilo Supervisore (richiesta esplicita dell'utente, 29/12/2026):
    permessi da amministratore e, in piu', vede le pratiche D cancellate dagli
    altri profili (ovunque con etichetta e in una pagina dedicata)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.tmp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.path = "/"
        self.html = []
        self.json = []
        self.redirects = []
        self.handler.send_html = lambda content, *a: self.html.append(content)
        self.handler.send_json = lambda obj, status=200: self.json.append((obj, status))
        self.handler.redirect = lambda path: self.redirects.append(path)
        self.handler.send_error = lambda code, *a: self.html.append(f"ERROR {code}")
        with app.db() as c:
            self.admin = c.execute("SELECT * FROM users WHERE username='admin'").fetchone()
            self.operator = c.execute("SELECT * FROM users WHERE username='serena'").fetchone()
            self.sup = c.execute("SELECT * FROM users WHERE username='supervisore'").fetchone()

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.tmp.cleanup()

    def practice(self, number, total_d="", animal="Fido"):
        stamp = app.now()
        with app.db() as c:
            return c.execute(
                """INSERT INTO practices(practice_number,request_origin,destination_branch,status,service_type,
                   pickup_date,created_at,updated_at,created_by,animal_name,total_text,operator_name)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (number, "Privato", "Livorno", "Ritirato", "Cremazione singola", "2026-12-20", stamp, stamp,
                 self.admin["id"], animal, total_d, "ALESSIO"),
            ).lastrowid

    def trash(self, user, pid):
        self.handler.delete_practice(user, pid)

    def archive_page(self, user):
        self.handler.path = "/archivio/pratiche"
        self.handler.archive(user)
        return self.html[-1]



class SupervisorTests(SupervisorBase):
    def test_supervisor_user_and_admin_permissions(self):
        self.assertIsNotNone(self.sup)
        self.assertEqual(self.sup["role"], "supervisore")
        self.assertEqual(self.sup["must_change_password"], 1)
        self.assertTrue(app.has_admin_rights(self.sup))
        self.assertTrue(app.has_admin_rights(self.admin))
        self.assertFalse(app.has_admin_rights(self.operator))
        self.assertTrue(app.is_supervisor(self.sup))
        self.assertFalse(app.is_supervisor(self.admin))
        # init_db una seconda volta non crea doppioni
        app.init_db()
        with app.db() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) n FROM users WHERE username='supervisore'").fetchone()["n"], 1)
        # il saluto senza nome vale solo per l'admin
        self.handler.dashboard(self.sup)
        head = self.html[-1][self.html[-1].index('<section class="welcome">'):]
        self.assertIn(", Supervisore <span", head[:head.index("</h1>")])

    def test_deleted_d_practice_stays_visible_only_to_supervisor(self):
        d_by_admin = self.practice("CR-000001", "300", "Dolly")
        w_by_admin = self.practice("CR-000002", "", "Willy")
        d_by_sup = self.practice("CR-000003", "200", "Suppy")
        d_by_operator = self.practice("CR-000004", "150", "Oppy")
        self.trash(self.admin, d_by_admin)
        self.trash(self.admin, w_by_admin)
        self.trash(self.sup, d_by_sup)
        self.trash(self.operator, d_by_operator)

        sup_page = self.archive_page(self.sup)
        self.assertIn("Dolly", sup_page)
        self.assertIn("Oppy", sup_page)
        self.assertNotIn("Willy", sup_page)  # circuito W: cancellata per tutti
        self.assertNotIn("Suppy", sup_page)  # cancellata dal Supervisore stesso
        self.assertIn("CANCELLATA da Amministratore il", sup_page)
        self.assertIn("CANCELLATA da Serena il", sup_page)
        self.assertIn(">CR-000001</b>", sup_page)  # numero originale, non DEL-...
        admin_page = self.archive_page(self.admin)
        for name in ("Dolly", "Oppy", "Willy", "Suppy"):
            self.assertNotIn(name, admin_page)

        # pagina dedicata
        self.handler.supervisor_deleted_page(self.sup)
        page = self.html[-1]
        self.assertIn("Pratiche D cancellate", page)
        self.assertIn("Dolly", page)
        self.assertIn("Oppy", page)
        self.assertNotIn("Willy", page)
        self.assertNotIn("Suppy", page)
        self.assertIn(app.money_it(450), page)
        self.handler.supervisor_deleted_page(self.admin)
        self.assertEqual(self.html[-1], "ERROR 403")
        self.handler.archive_home(self.sup)
        self.assertIn('href="/pratiche-d-cancellate"', self.html[-1])
        self.handler.archive_home(self.admin)
        self.assertNotIn('href="/pratiche-d-cancellate"', self.html[-1])

        # scheda: etichetta e sola lettura
        self.handler.path = f"/pratiche/{d_by_admin}"
        self.handler.practice(self.sup, d_by_admin)
        self.assertIn("sola lettura", self.html[-1])
        self.assertIn("CANCELLATA da Amministratore", self.html[-1])
        self.redirects.clear()
        self.handler.edit_page(self.sup, d_by_admin)
        self.assertEqual(self.redirects, [f"/pratiche/{d_by_admin}"])
        self.assertTrue(self.handler.supervisor_blocked_on_trashed(self.sup, d_by_admin))
        self.assertFalse(self.handler.supervisor_blocked_on_trashed(self.admin, d_by_admin))

        # eliminazione definitiva: sparisce anche per il Supervisore
        with app.db() as c:
            self.handler.permanently_delete_trashed_practice(c, c.execute("SELECT * FROM practices WHERE id=?", (d_by_admin,)).fetchone())
        self.assertNotIn("Dolly", self.archive_page(self.sup))

    def test_dashboard_and_bilanci_include_deleted_d_for_supervisor(self):
        pid = self.practice("CR-000001", "300", "Dolly")
        with app.db() as c:
            c.execute("UPDATE practices SET deleted_at=?,deleted_by=? WHERE id=?", (app.now(), self.admin["id"], pid))
        with app.db() as c:
            sup_sql = app.practice_alive_sql(self.sup, "p")
            admin_sql = app.practice_alive_sql(self.admin, "p")
            self.assertEqual(c.execute(f"SELECT COUNT(*) n FROM practices p WHERE {sup_sql}").fetchone()["n"], 1)
            self.assertEqual(c.execute(f"SELECT COUNT(*) n FROM practices p WHERE {admin_sql}").fetchone()["n"], 0)
            base = balance_service.normalize_filters(date_from="2026-01-01", date_to="2099-12-31")
            plain = balance_service.get_outstanding_balances(c, filters=base)
            import dataclasses
            sup = balance_service.get_outstanding_balances(c, filters=dataclasses.replace(base, include_deleted_d=True))
        self.assertNotIn(pid, [row.practice_id for row in plain])
        self.assertIn(pid, [row.practice_id for row in sup])
        self.handler.path = "/"
        self.handler.dashboard(self.sup)
        self.assertIn("Dolly", self.html[-1])
        self.handler.dashboard(self.admin)
        self.assertNotIn("Dolly", self.html[-1])

    def test_operator_shown_in_practice_summary(self):
        pid = self.practice("CR-000009", "", "Riepy")
        self.handler.path = f"/pratiche/{pid}"
        self.handler.practice(self.admin, pid)
        page = self.html[-1]
        # In alto, accanto a data e ora di creazione, non come voce del
        # riepilogo (richiesta esplicita dell'utente, 31/12/2026).
        header = page[page.index('class="titlebar practice-titlebar"'):page.index("<h2>Riepilogo</h2>")]
        self.assertIn('da <b class="practice-created-by">ALESSIO</b>', header)
        self.assertNotIn("<small>Operatore</small>", page[page.index("<h2>Riepilogo</h2>"):])
        # riepilogo compatto su telefono e pannelli richiudibili ricordati
        self.assertIn('class="section practice-summary"', page)
        self.assertIn('data-practice-sections="1"', page)
        self.assertIn("function ppmSetupPracticeSections()", app.APP_JS)
        self.assertIn("const alwaysClosed=['trasporto tra sedi','scarico singole'];", app.APP_JS)


if __name__ == "__main__":
    unittest.main()


class PracticeVoucherQuickAddTests(SupervisorBase):
    """Buono aggiunto subito dalla pratica (richiesta esplicita dell'utente,
    30/12/2026): solo la data di maturazione, anche senza buoni maturati."""

    def test_add_voucher_from_practice_and_microchip_only_for_dogs(self):
        with app.db() as c:
            vet_id = c.execute("INSERT INTO veterinarians(short_name,clinic_name,active,created_at,updated_at) VALUES(?,?,?,?,?)",
                               ("VET", "Clinica Prova", 1, app.now(), app.now())).lastrowid
        self.handler.form = lambda: {"created_at": "2026-12-01"}
        self.handler.api_add_practice_voucher(self.operator, vet_id)
        body, status = self.json[-1]
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])
        with app.db() as c:
            row = c.execute("SELECT * FROM veterinarian_vouchers WHERE id=?", (body["id"],)).fetchone()
        self.assertEqual((row["veterinarian_id"], row["status"], row["created_at"], row["practice_id"]),
                         (vet_id, "Maturato", "2026-12-01T00:00:00", None))
        # compare subito tra i buoni maturati del veterinario
        self.handler.api_veterinarian_vouchers(self.operator, vet_id)
        self.assertEqual([r["id"] for r in self.json[-1][0]["results"]], [body["id"]])
        # data mancante o veterinario inesistente
        self.handler.form = lambda: {"created_at": ""}
        self.handler.api_add_practice_voucher(self.operator, vet_id)
        self.assertEqual(self.json[-1][1], 400)
        self.handler.form = lambda: {"created_at": "2026-12-01"}
        self.handler.api_add_practice_voucher(self.operator, 99999)
        self.assertEqual(self.json[-1][1], 404)
        # riquadro nel form e funzione JS
        html = self.handler.fields_html()
        self.assertIn('id="useVoucherAdd"', html)
        self.assertIn('id="useVoucherAddDate"', html)
        self.assertIn("async function ppmAddVoucherFromPractice()", app.APP_JS)
        # microchip: obbligatorio solo per il cane
        for species in ("Gatto", "Cavia Peruviana", "Coniglio", "Furetto", ""):
            self.assertEqual(app.dog_microchip_missing_field({"species": species, "microchip": ""}), "")
        self.assertEqual(app.dog_microchip_missing_field({"species": " cane ", "microchip": ""}), "microchip")
        # con DA RICHIAMARE spuntato non serve, come per gli altri obbligatori
        self.assertEqual(app.dog_microchip_missing_field({"species": "Cane", "microchip": "", "tag_da_richiamare": "Si"}), "")
        self.assertEqual(app.dog_microchip_missing_field({"species": "Gatto", "animal2_species": "Cane", "animal2_microchip": "",
                                                          "tag_da_richiamare": "Si"}), "")
        self.assertIn("callBack.addEventListener('change',update)", app.APP_JS)


class ClientDuplicateWhileTypingTests(SupervisorBase):
    """Cliente gia' registrato segnalato mentre si compila la nuova pratica
    (richiesta esplicita dell'utente, 31/12/2026)."""

    def ask(self, **params):
        from urllib.parse import urlencode
        self.handler.path = "/api/clienti/duplicati?" + urlencode(params)
        self.handler.api_client_duplicates(self.operator)
        body, status = self.json[-1]
        self.assertEqual(status, 200)
        return [r["id"] for r in body["results"]], body

    def test_existing_client_found_by_phone_tax_code_email_or_name(self):
        with app.db() as c:
            cid = c.execute("""INSERT INTO clients(first_name,last_name,phone,email,tax_code,city,created_at,updated_at)
                               VALUES('Mario','Rossi','333 123 4567','mario@example.com','RSSMRA80A01E625X','Livorno',?,?)""",
                            (app.now(), app.now())).lastrowid
        self.assertEqual(self.ask(phone="3331234567")[0], [cid])
        self.assertEqual(self.ask(tax_code="rssmra80a01e625x")[0], [cid])
        self.assertEqual(self.ask(email="MARIO@example.com")[0], [cid])
        self.assertEqual(self.ask(first_name="mario", last_name="ROSSI")[0], [cid])
        ids, body = self.ask(phone="333 123 4567")
        self.assertEqual(body["results"][0]["city"], "Livorno")
        self.assertEqual(body["results"][0]["display"], "Mario Rossi")
        # dati incompleti o diversi: nessun avviso
        self.assertEqual(self.ask(phone="4567")[0], [])
        self.assertEqual(self.ask(first_name="Mario")[0], [])
        self.assertEqual(self.ask(tax_code="RSSMRA")[0], [])
        self.assertEqual(self.ask(phone="3471112222", first_name="Luca", last_name="Bianchi")[0], [])
        self.assertIn("async function checkDuplicates(field)", app.APP_JS)
        self.assertIn("Usa questo cliente", app.APP_JS)
