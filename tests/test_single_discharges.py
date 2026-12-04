import tempfile
import unittest
from pathlib import Path

import app


class SingleDischargeTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (05/12/2026): scarichi delle singole
    # (registro delle cremazioni singole per data, provenienza Livorno,
    # destinazione "Scarico"), assegnazione dal riepilogo pratica.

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
        self.redirects, self.pages, self.errors = [], [], []
        self.handler.redirect = lambda path: self.redirects.append(path)
        self.handler.send_html = lambda html, *a, **k: self.pages.append(html)
        self.handler.error_page = lambda title, message, back: self.errors.append(message)
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
        self.s1 = self.practice("CR-000001", "Cremazione singola", "Fido")
        self.s2 = self.practice("CR-000002", "Cremazione singola", "Luna")
        self.coll = self.practice("SM-000001", "Cremazione collettiva", "")

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def practice(self, number, service, animal):
        stamp = app.now()
        with app.db() as conn:
            return conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,service_type,created_at,updated_at,created_by,animal_name,species,estimated_weight)
                                   VALUES(?,?,?,?,?,?,?,?,?,?,?)""", (number, "Privato", "Livorno", "Cremato", service, stamp, stamp, self.admin["id"], animal, "Cane", "12")).lastrowid

    def post(self, method, *args, **form):
        self.handler.form = lambda: {k: str(v) for k, v in form.items()}
        getattr(self.handler, method)(self.admin, *args)

    def members(self):
        with app.db() as conn:
            return {(r[0], r[1]) for r in conn.execute("SELECT discharge_id,practice_id FROM single_discharge_practices")}

    def test_create_with_selected_singles_only(self):
        self.handler.path = "/smaltimenti"
        self.handler.disposal_page(self.admin)
        page = self.pages[-1]
        self.assertIn("Scarichi delle singole", page)
        self.assertIn('value="%d" data-single-pick' % self.s1, page)
        self.assertNotIn('value="%d" data-single-pick' % self.coll, page)
        self.post("single_discharge_create", discharge_date="2026-12-05", from_site="Livorno", practice_ids=f"{self.s1},{self.s2}")
        with app.db() as conn:
            d = conn.execute("SELECT * FROM single_discharges").fetchone()
            status = conn.execute("SELECT status FROM practices WHERE id=?", (self.s1,)).fetchone()[0]
        self.assertEqual((d["discharge_date"], d["from_site"], d["destination"]), ("2026-12-05", "Livorno", "Scarico"))
        self.assertEqual(self.members(), {(d["id"], self.s1), (d["id"], self.s2)})
        self.assertEqual(status, "Cremato")  # lo stato non cambia
        # una collettiva fa annullare tutto lo scarico
        self.post("single_discharge_create", discharge_date="2026-12-06", from_site="Livorno", practice_ids=f"{self.coll}")
        self.assertIn("entrano solo cremazioni singole", self.pages[-1])
        with app.db() as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM single_discharges").fetchone()[0], 1)

    def test_assign_from_practice_by_existing_discharge_or_date_and_remove(self):
        self.post("single_discharge_create", discharge_date="2026-12-05", from_site="Livorno", practice_ids=f"{self.s1}")
        with app.db() as conn:
            did = conn.execute("SELECT id FROM single_discharges").fetchone()[0]
        # riepilogo pratica: sezione con menu degli scarichi e date esistenti
        self.handler.path = f"/pratiche/{self.s2}"
        self.handler.send_error = lambda *a, **k: None
        self.handler.practice(self.admin, self.s2)
        self.assertIn("Scarico singole", self.pages[-1])
        self.assertIn(f'<option value="{did}">05/12/2026', self.pages[-1])
        # data a mano gia' presente: finisce nello scarico esistente
        self.post("single_discharge_assign", self.s2, discharge_id="", discharge_date="2026-12-05")
        self.assertEqual(self.members(), {(did, self.s1), (did, self.s2)})
        # gia' in uno scarico: non entra in un altro
        self.post("single_discharge_assign", self.s2, discharge_id="", discharge_date="2026-12-07")
        self.assertIn("già nello scarico del 05/12/2026", self.errors[-1])
        # togli (sempre possibile) e nuova data: nuovo scarico
        self.post("single_discharge_remove", did, practice_id=self.s2)
        self.post("single_discharge_assign", self.s2, discharge_id="", discharge_date="2026-12-07")
        with app.db() as conn:
            dates = sorted(r[0] for r in conn.execute("SELECT discharge_date FROM single_discharges"))
            hist = [r[0] for r in conn.execute("SELECT new_value FROM practice_history WHERE practice_id=? AND event_type='Scarico singole'", (self.s2,))]
        self.assertEqual(dates, ["2026-12-05", "2026-12-07"])
        self.assertIn("Tolta dallo scarico", hist)
        # collettiva: nessuna sezione e nessuna assegnazione
        self.post("single_discharge_assign", self.coll, discharge_id=did)
        self.assertIn("entrano solo cremazioni singole", self.errors[-1])
        self.handler.single_discharge_detail(self.admin, did)
        self.assertIn("Scarico singole del 05/12/2026", self.pages[-1])


if __name__ == "__main__":
    unittest.main()
