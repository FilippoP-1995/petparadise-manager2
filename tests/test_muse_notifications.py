import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import notification_service as ns


class MuseNotificationTests(unittest.TestCase):
    # Richiesta esplicita dell'utente (12/12/2026): registro delle notifiche
    # e GET /api/muse/notifications protetto da chiave (header
    # Authorization), per Muse, il suo assistente personale.

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.old = (app.DATA, app.DB_PATH, app.DDT_DIR)
        app.DATA = Path(self.temp.name)
        app.DB_PATH = app.DATA / "test.db"
        app.DDT_DIR = app.DATA / "ddt"
        app.init_db()
        self.handler = object.__new__(app.App)
        self.responses = []
        self.handler.send_json = lambda obj, status=200: self.responses.append((status, obj))
        stamp = app.now()
        with app.db() as conn:
            self.admin = conn.execute("SELECT * FROM users WHERE username='admin'").fetchone()
            self.pid = conn.execute(
                """INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,animal_name)
                   VALUES(?,?,?,?,?,?,?,?)""", ("CR-000029", "Privato", "Livorno", "Ritirato", stamp, stamp, self.admin["id"], "Doroty")).lastrowid

    def tearDown(self):
        app.DATA, app.DB_PATH, app.DDT_DIR = self.old
        self.temp.cleanup()

    def call(self, query="", auth="Bearer chiave-di-prova", key="chiave-di-prova"):
        self.handler.path = "/api/muse/notifications" + query
        self.handler.headers = {"Authorization": auth} if auth is not None else {}
        env = {"MUSE_API_KEY": key} if key is not None else {}
        with patch.dict(os.environ, env, clear=False):
            if key is None:
                os.environ.pop("MUSE_API_KEY", None)
            self.handler.muse_notifications_api()
        return self.responses[-1]

    def emit(self, kind, title, text, practice_id=None):
        with app.db() as conn:
            ns.emit_notification(conn, kind, title, text, practice_id, self.admin["id"])

    def test_each_notification_is_logged_once_even_if_grouped_or_disabled(self):
        with app.db() as conn:
            conn.execute("INSERT INTO users(username,password_hash,display_name,role,active) VALUES('op','x','Op','operatore',1)")
            conn.execute("INSERT INTO notification_preferences(user_id,type,enabled) VALUES(?,?,0)", (self.admin["id"], "payment_received"))
        self.emit("payment_received", "Pagamento ricevuto", "Giulia Bianchi • W • € 150,00", self.pid)
        self.emit("payment_received", "Pagamento ricevuto", "Mario Rossi • D • € 90,00")
        status, body = self.call()
        self.assertEqual(status, 200)
        items = body["notifiche"]
        self.assertEqual(len(items), 2)
        first = items[0]
        self.assertEqual(first["tipo"], "payment_received")
        self.assertEqual(first["categoria"], "Pagamento ricevuto")
        self.assertEqual(first["titolo"], "Pagamento ricevuto")
        self.assertEqual(first["testo"], "Giulia Bianchi • W • € 150,00")
        self.assertEqual(first["pratica"], "CR-000029")
        self.assertIsNone(items[1]["pratica"])
        self.assertEqual(set(first), {"id", "tipo", "categoria", "priorita", "titolo", "testo", "pratica", "data"})
        self.assertEqual(body["ultimo_id"], items[1]["id"])

    def test_phones_and_emails_are_removed_from_the_text(self):
        self.emit("practice_created", "Nuova pratica", "Rex • Luca Rossi 329 657 6954 • luca.rossi@example.com • +39 0586 123456 • chiamare 3331234567, grazie • € 1.250,00 • CR-000029 11/12/2026 10:30")
        text = self.call()[1]["notifiche"][0]["testo"]
        self.assertNotIn("6954", text)
        self.assertNotIn("example.com", text)
        self.assertNotIn("123456", text)
        self.assertNotIn("3331234567", text)
        self.assertIn("[telefono]", text)
        self.assertIn("[email]", text)
        for kept in ("Rex", "Luca Rossi", "€ 1.250,00", "CR-000029", "11/12/2026 10:30"):
            self.assertIn(kept, text)

    def test_access_requires_the_secret_key_in_the_authorization_header(self):
        self.emit("system_error", "Errore", "Qualcosa non va")
        self.assertEqual(self.call(key=None)[0], 503)
        self.assertEqual(self.call(key="")[0], 503)
        self.assertEqual(self.call(auth=None)[0], 401)
        self.assertEqual(self.call(auth="Bearer sbagliata")[0], 401)
        self.assertEqual(self.call(auth="chiave-di-prova")[0], 401)
        self.assertEqual(self.call(query="?secret=chiave-di-prova", auth=None)[0], 401)
        status, body = self.call(auth="bearer chiave-di-prova")
        self.assertEqual(status, 200)
        self.assertEqual(len(body["notifiche"]), 1)

    def test_since_and_after_id_filters(self):
        with app.db() as conn:
            for created, text in (("2026-12-10T09:00:00", "vecchia"), ("2026-12-12T08:00:00", "nuova"), ("2026-12-12T10:00:00", "recente")):
                conn.execute("INSERT INTO muse_notification_events(type,priority,title,text,created_at) VALUES('system_error','alta','Errore',?,?)", (text, created))
        texts = lambda body: [n["testo"] for n in body["notifiche"]]
        self.assertEqual(texts(self.call("?since=2026-12-11")[1]), ["nuova", "recente"])
        self.assertEqual(texts(self.call("?since=2026-12-12T08:00:00")[1]), ["recente"])
        # con fuso: 07:30 UTC = 08:30 in Italia
        self.assertEqual(texts(self.call("?since=2026-12-12T07:30:00Z")[1]), ["recente"])
        first_id = self.call()[1]["notifiche"][0]["id"]
        self.assertEqual(texts(self.call(f"?after_id={first_id}")[1]), ["nuova", "recente"])
        self.assertEqual(self.call("?since=ieri")[0], 400)
        self.assertEqual(self.call("?after_id=abc")[0], 400)

    def test_events_older_than_30_days_are_removed(self):
        with app.db() as conn:
            conn.execute("INSERT INTO muse_notification_events(type,priority,title,text,created_at) VALUES('system_error','alta','Errore','antica','2020-01-01T00:00:00')")
        self.emit("system_error", "Errore", "oggi")
        self.assertEqual([n["testo"] for n in self.call()[1]["notifiche"]], ["oggi"])

    def test_route_is_reachable_without_a_login_session(self):
        source = Path(app.__file__).read_text(encoding="utf-8")
        route = source.index('if path == "/api/muse/notifications": return self.muse_notifications_api()')
        self.assertLess(route, source.index('if path == "/login": return self.login_page()'))


if __name__ == "__main__":
    unittest.main()
