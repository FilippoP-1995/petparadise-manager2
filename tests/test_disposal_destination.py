import json
import tempfile
import unittest
from pathlib import Path

import app


class DisposalDestinationTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (04/12/2026): luogo di scarico negli
    # smaltimenti, con anagrafica delle ditte (dati copiati nello scarico).

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.headers = {}
        self.handler.path = "/smaltimenti"
        self.redirects, self.pages = [], []
        self.handler.redirect = lambda path: self.redirects.append(path)
        self.handler.send_html = lambda html, *a, **k: self.pages.append(html)
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
            stamp = app.now()
            self.pids = [conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,service_type,pickup_date,created_at,updated_at,created_by,species,estimated_weight)
                                         VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (f"SM-00000{n}", "Veterinario", "Livorno", "Ritirato", "Cremazione collettiva", "2026-12-01", stamp, stamp, self.admin["id"], "Gatto", "3")).lastrowid for n in (1, 2)]

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def post(self, method, *args, **form):
        self.handler.form = lambda: {k: str(v) for k, v in form.items()}
        getattr(self.handler, method)(self.admin, *args)

    def test_company_registry_and_scarico_with_company(self):
        self.post("disposal_company_save", name="Eco Srl", address="Via del Porto 1", city="Livorno", tax_code="01234567890", authorization_number="AUT-123", phone="0586111", email="eco@example.com")
        with app.db() as conn:
            company = conn.execute("SELECT * FROM disposal_companies").fetchone()
        self.assertEqual((company["name"], company["authorization_number"]), ("Eco Srl", "AUT-123"))
        self.handler.path = "/smaltimenti?dal=2026-12-01&al=2026-12-31"
        self.handler.disposal_page(self.admin)
        page = self.pages[-1]
        self.assertIn('id="disposalDestCompany"', page)
        self.assertIn(f'<option value="{company["id"]}">Eco Srl · Livorno</option>', page)
        self.assertIn("Ditte di smaltimento", page)
        self.post("disposal_confirm", dal="2026-12-01", al="2026-12-31", destination_company_id=company["id"], destination_text="")
        with app.db() as conn:
            batch = conn.execute("SELECT * FROM disposal_batches").fetchone()
        self.assertEqual((batch["destination_company_id"], batch["destination_label"]), (company["id"], "Eco Srl"))
        self.assertEqual(json.loads(batch["destination_details_json"])["tax_code"], "01234567890")
        # modificare la ditta dopo non cambia lo scarico gia' fatto
        self.post("disposal_company_save", id=company["id"], name="Eco Srl", address="Nuova via 9", city="Pisa", tax_code="01234567890")
        self.handler.path = f"/smaltimenti/storico/{batch['id']}"
        self.handler.disposal_batch_detail(self.admin, batch["id"])
        detail = self.pages[-1]
        self.assertIn("<b>Eco Srl</b>", detail)
        self.assertIn("Indirizzo: Via del Porto 1", detail)
        self.assertNotIn("Nuova via 9", detail)

    def test_free_text_place_and_not_indicated(self):
        self.post("disposal_confirm", dal="2026-12-01", al="2026-12-31", practice_ids=f"{self.pids[0]}", destination_company_id="altro", destination_text="Deposito comunale")
        self.post("disposal_confirm", dal="2026-12-01", al="2026-12-31", practice_ids=f"{self.pids[1]}", destination_company_id="", destination_text="")
        with app.db() as conn:
            labels = [r[0] for r in conn.execute("SELECT destination_label FROM disposal_batches ORDER BY id")]
            note = conn.execute("SELECT note FROM practice_history WHERE practice_id=? AND event_type='Smaltimento'", (self.pids[0],)).fetchone()[0]
        self.assertEqual(labels, ["Deposito comunale", ""])
        self.assertIn("Deposito comunale", note)


class DisposalSourceAndLaterDestinationTests(DisposalDestinationTests):
    # Richiesta esplicita dell'utente (05/12/2026): sede di provenienza nel
    # nuovo scarico (solo animali di quella sede) e luogo aggiungibile agli
    # scarichi che non ce l'hanno, correggibile solo entro 24 ore.

    def test_company_registry_and_scarico_with_company(self):
        pass

    def test_free_text_place_and_not_indicated(self):
        pass

    def empoli_practice(self):
        with app.db() as conn:
            stamp = app.now()
            return conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,service_type,pickup_date,created_at,updated_at,created_by,species,estimated_weight)
                                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""", ("SM-000009", "Veterinario", "Empoli", "Ritirato", "Cremazione collettiva", "2026-12-01", stamp, stamp, self.admin["id"], "Cane", "10")).lastrowid

    def test_source_site_limits_the_animals(self):
        empoli = self.empoli_practice()
        self.handler.path = "/smaltimenti?dal=2026-12-01&al=2026-12-31"
        self.handler.disposal_page(self.admin)
        page = self.pages[-1]
        self.assertIn('id="disposalSource"', page)
        self.assertIn('data-branch="Empoli"', page)
        # selezionata una pratica di Livorno con provenienza Empoli: rifiutato
        self.post("disposal_confirm", dal="2026-12-01", al="2026-12-31", practice_ids=f"{self.pids[0]}", source_site="Empoli")
        self.assertIn("non sono della sede di Empoli", self.pages[-1])
        # conferma di tutto il periodo con provenienza Empoli: solo l'animale di Empoli
        self.post("disposal_confirm", dal="2026-12-01", al="2026-12-31", source_site="Empoli")
        with app.db() as conn:
            linked = {r[0] for r in conn.execute("SELECT practice_id FROM disposal_batch_practices")}
            statuses = {r[0]: r[1] for r in conn.execute("SELECT id,status FROM practices")}
        self.assertEqual(linked, {empoli})
        self.assertEqual(statuses[self.pids[0]], "Ritirato")

    def test_destination_added_later_and_corrections_only_within_24h(self):
        self.post("disposal_confirm", dal="2026-12-01", al="2026-12-31")
        with app.db() as conn:
            batch = conn.execute("SELECT * FROM disposal_batches").fetchone()
        self.assertEqual(batch["destination_label"], "")
        self.handler.path = f"/smaltimenti/storico/{batch['id']}"
        self.handler.disposal_batch_detail(self.admin, batch["id"])
        self.assertIn("Aggiungi il luogo di scarico", self.pages[-1])
        self.post("disposal_batch_destination_save", batch["id"], destination_company_id="altro", destination_text="Ditta Rossi")
        with app.db() as conn:
            batch = conn.execute("SELECT * FROM disposal_batches").fetchone()
        self.assertEqual((batch["destination_label"], batch["destination_set_by"]), ("Ditta Rossi", self.admin["id"]))
        # correzione entro 24 ore: possibile
        self.assertTrue(app.disposal_destination_editable(batch))
        self.post("disposal_batch_destination_save", batch["id"], destination_company_id="altro", destination_text="Ditta Bianchi")
        # dopo 24 ore: bloccata
        with app.db() as conn:
            conn.execute("UPDATE disposal_batches SET destination_set_at='2026-11-01T10:00:00'")
            batch = conn.execute("SELECT * FROM disposal_batches").fetchone()
        self.assertFalse(app.disposal_destination_editable(batch))
        errors = []
        self.handler.error_page = lambda title, message, back: errors.append(title)
        self.post("disposal_batch_destination_save", batch["id"], destination_company_id="altro", destination_text="Altra ditta")
        self.assertEqual(errors, ["Luogo non modificabile"])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT destination_label FROM disposal_batches").fetchone()[0], "Ditta Bianchi")


if __name__ == "__main__":
    unittest.main()
