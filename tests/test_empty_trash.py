import tempfile
import unittest
from pathlib import Path

import app


class EmptyTrashTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (03/12/2026): "Svuota cestino" elimina
    # definitivamente tutte le pratiche nel Cestino (solo amministratore,
    # conferma scritta), lasciando intatte le pratiche attive.

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.handler.headers = {}
        self.handler.path = "/cestino"
        self.redirects, self.errors, self.pages = [], [], []
        self.handler.redirect = lambda path: self.redirects.append(path)
        self.handler.send_error = lambda code, msg=None: self.errors.append(code)
        self.handler.send_html = lambda html, *a, **k: self.pages.append(html)
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
        self.active = self.practice("CR-000001")
        self.trashed = [self.practice(f"CR-00000{n}") for n in (2, 3)]
        for pid in self.trashed:
            self.handler.delete_practice(self.admin, pid)

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def practice(self, number):
        stamp = app.now()
        with app.db() as conn:
            return conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,animal_name)
                                   VALUES(?,?,?,?,?,?,?,?)""", (number, "Privato", "Livorno", "Ritirato", stamp, stamp, self.admin["id"], "Rex")).lastrowid

    def ids(self):
        with app.db() as conn:
            return {row[0] for row in conn.execute("SELECT id FROM practices")}

    def empty(self, confirm="SVUOTA CESTINO", expected=None, user=None):
        form = {"confirm_empty": confirm}
        if expected is not None:
            form["expected_count"] = str(expected)
        self.handler.form = lambda: form
        self.handler.error_page = lambda title, message, back: self.pages.append(title + " " + message)
        self.handler.empty_trash(user or self.admin)

    def test_page_shows_the_button_only_to_admin_with_trashed_practices(self):
        self.handler.trash_page(self.admin)
        self.assertIn('action="/cestino/svuota"', self.pages[-1])
        self.assertIn("tutte le 2 pratiche nel Cestino", self.pages[-1])
        operator = dict(self.admin); operator["role"] = "operatore"
        self.handler.trash_page(operator)
        self.assertNotIn('action="/cestino/svuota"', self.pages[-1])

    def test_back_link_goes_to_the_practices_archive(self):
        # Segnalazione dell'utente (05/12/2026): "Torna all'archivio" dal
        # Cestino portava a /archivio, che non esisteva (404).
        self.handler.trash_page(self.admin)
        self.assertIn('href="/archivio/pratiche">Torna all\'archivio</a>', self.pages[-1])
        self.assertNotIn('href="/archivio">', self.pages[-1])
        self.assertIn('if path == "/archivio": return self.redirect("/archivio/pratiche")', open(app.__file__, encoding="utf-8").read())

    def test_empties_the_trash_and_leaves_active_practices_alone(self):
        self.empty(expected=2)
        self.assertEqual(self.redirects[-1], "/cestino?svuotato=2")
        self.assertEqual(self.ids(), {self.active})
        self.handler.path = "/cestino?svuotato=2"
        self.handler.trash_page(self.admin)
        self.assertIn("Cestino svuotato: 2 pratiche eliminate definitivamente.", self.pages[-1])

    def test_wrong_confirmation_non_admin_or_changed_trash_delete_nothing(self):
        before = self.ids()
        self.empty(confirm="svuota")
        self.assertIn("Conferma mancante", self.pages[-1])
        operator = dict(self.admin); operator["role"] = "operatore"
        self.empty(user=operator)
        self.assertEqual(self.errors, [403])
        self.empty(expected=5)
        self.assertIn("Cestino cambiato", self.pages[-1])
        self.assertEqual(self.ids(), before)


    def balance_row(self, pid, key):
        stamp = app.now()
        with app.db() as conn:
            conn.execute("""INSERT INTO balance_movements(movement_uuid,practice_id,practice_number_snapshot,movement_date,category,ledger_section,movement_type,amount_cents,idempotency_key,created_at)
                            VALUES(?,?,?,?,?,?,?,?,?,?)""", (key, pid, key, stamp[:10], "D", "Entrata", "Incasso completo", 29000, key, stamp))

    def balance_practices(self):
        with app.db() as conn:
            return sorted(row[0] for row in conn.execute("SELECT practice_id FROM balance_movements"))

    def test_permanent_delete_and_empty_trash_remove_the_practices_from_bilanci(self):
        # Segnalazione dell'utente (05/12/2026): le pratiche eliminate dal
        # Cestino restavano in Bilanci e toccandole compariva un errore 404.
        for pid in (self.active, *self.trashed):
            self.balance_row(pid, f"k{pid}")
        self.handler.form = lambda: {"confirm_delete": "ELIMINA DEFINITIVAMENTE"}
        self.handler.error_page = lambda title, message, back: self.pages.append(title + " " + message)
        self.handler.permanent_delete_practice(self.admin, self.trashed[0])
        self.assertEqual(self.balance_practices(), sorted([self.active, self.trashed[1]]))
        self.empty(expected=1)
        self.assertEqual(self.balance_practices(), [self.active])


if __name__ == "__main__":
    unittest.main()
