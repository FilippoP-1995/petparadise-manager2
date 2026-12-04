import tempfile
import unittest
from pathlib import Path

import app


class SiteTransferTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (04/12/2026): trasporti tra sedi (es.
    # Empoli -> Livorno), piu' pratiche nello stesso trasporto, tipo singole
    # o collettive (solo pratiche dello stesso tipo), Sede invariata.

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.headers = {}
        self.handler.path = "/trasporti"
        self.redirects, self.pages, self.errors = [], [], []
        self.handler.redirect = lambda path: self.redirects.append(path)
        self.handler.send_html = lambda html, *a, **k: self.pages.append(html)
        self.handler.error_page = lambda title, message, back: self.errors.append(f"{title}: {message}")
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
        self.single = self.practice("CR-000001", "Cremazione singola", "Fido")
        self.single2 = self.practice("CR-000002", "Cremazione singola", "Luna")
        self.collective = self.practice("SM-000001", "Cremazione collettiva", "")
        self.livorno = self.practice("CR-000003", "Cremazione singola", "Bobi", branch="Livorno")

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def practice(self, number, service, animal, branch="Empoli"):
        stamp = app.now()
        with app.db() as conn:
            return conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,service_type,created_at,updated_at,created_by,animal_name,species)
                                   VALUES(?,?,?,?,?,?,?,?,?,?)""", (number, "Privato", branch, "Ritirato", service, stamp, stamp, self.admin["id"], animal, "Cane")).lastrowid

    def post(self, method, *args, **form):
        self.handler.form = lambda: {k: str(v) for k, v in form.items()}
        getattr(self.handler, method)(self.admin, *args)

    def members(self, tid):
        with app.db() as conn:
            return {row[0] for row in conn.execute("SELECT practice_id FROM site_transfer_practices WHERE transfer_id=?", (tid,))}

    def test_create_from_practice_add_more_and_complete(self):
        self.post("transfer_create", from_site="Empoli", to_site="Livorno", transfer_type="Singole", practice_id=self.single, return_to=f"/pratiche/{self.single}")
        with app.db() as conn:
            t = conn.execute("SELECT * FROM site_transfers").fetchone()
        self.assertEqual((t["from_site"], t["to_site"], t["transfer_type"], t["status"]), ("Empoli", "Livorno", "Singole", "Aperto"))
        self.assertEqual(self.members(t["id"]), {self.single})
        # piu' pratiche nello stesso trasporto (dalla pagina Trasporti)
        self.post("transfer_action", t["id"], "aggiungi", practice_ids=f"{self.single2}")
        self.assertEqual(self.members(t["id"]), {self.single, self.single2})
        # collettiva in un trasporto di singole: bloccata
        self.post("transfer_action", t["id"], "aggiungi", practice_ids=f"{self.collective}")
        self.assertIn("non può entrare in un trasporto di singole", self.errors[-1])
        self.assertEqual(self.members(t["id"]), {self.single, self.single2})
        # gia' in un altro trasporto aperto: bloccata
        self.post("transfer_create", from_site="Empoli", to_site="Livorno", transfer_type="Singole", practice_id=self.single)
        self.assertIn("già in un altro trasporto aperto", self.errors[-1])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM site_transfers").fetchone()[0], 1)
        # effettuato: storico, Sede invariata
        self.post("transfer_action", t["id"], "effettuato", completed_date="2026-12-04")
        with app.db() as conn:
            t2 = conn.execute("SELECT * FROM site_transfers WHERE id=?", (t["id"],)).fetchone()
            branch = conn.execute("SELECT destination_branch FROM practices WHERE id=?", (self.single,)).fetchone()[0]
            hist = [r[0] for r in conn.execute("SELECT new_value FROM practice_history WHERE practice_id=? AND event_type='Trasporto'", (self.single,))]
        self.assertEqual((t2["status"], t2["completed_date"]), ("Effettuato", "2026-12-04"))
        self.assertEqual(branch, "Empoli")
        self.assertIn("Trasportata da Empoli a Livorno il 04/12/2026", hist)
        # riepilogo pratica
        self.handler.path = f"/pratiche/{self.single}"
        self.handler.send_error = lambda *a, **k: None
        self.handler.practice(self.admin, self.single)
        self.assertIn("Trasporto tra sedi", self.pages[-1])
        self.assertIn("Trasportata da Empoli a Livorno il 04/12/2026", self.pages[-1])

    def test_collective_transfer_remove_and_delete(self):
        self.post("transfer_create", from_site="Empoli", to_site="Livorno", transfer_type="Collettive")
        with app.db() as conn:
            tid = conn.execute("SELECT id FROM site_transfers").fetchone()[0]
        self.handler.path = "/trasporti"
        self.handler.transfers_page(self.admin)
        page = self.pages[-1]
        self.assertIn("Empoli → Livorno · Collettive", page)
        self.assertIn('value="%d" data-transfer-pick' % self.collective, page)
        self.assertNotIn('value="%d" data-transfer-pick' % self.single, page)    # tipo diverso
        self.assertNotIn('value="%d" data-transfer-pick' % self.livorno, page)   # sede diversa
        self.post("transfer_action", tid, "aggiungi", practice_ids=f"{self.collective}")
        self.post("transfer_action", tid, "togli", practice_id=self.collective)
        self.assertEqual(self.members(tid), set())
        self.post("transfer_action", tid, "effettuato", completed_date="2026-12-04")
        self.assertIn("Trasporto vuoto", self.errors[-1])
        self.post("transfer_action", tid, "elimina")
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM site_transfers").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT count(*) FROM practices").fetchone()[0], 4)

    def test_invalid_sites_or_type(self):
        self.post("transfer_create", from_site="Empoli", to_site="Empoli", transfer_type="Singole")
        self.assertIn("due sedi diverse", self.errors[-1])
        self.post("transfer_create", from_site="Empoli", to_site="Livorno", transfer_type="")
        self.assertIn("singole o di collettive", self.errors[-1])


if __name__ == "__main__":
    unittest.main()
