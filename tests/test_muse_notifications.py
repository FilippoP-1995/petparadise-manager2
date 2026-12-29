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
        self.assertTrue(first["testo"].startswith("Giulia Bianchi • W • € 150,00\n\nPratica: CR-000029\n"))
        self.assertEqual(items[1]["testo"], "Mario Rossi • D • € 90,00")
        self.assertEqual(first["pratica"], "CR-000029")
        self.assertIsNone(items[1]["pratica"])
        self.assertEqual(set(first), {"id", "tipo", "categoria", "priorita", "titolo", "testo", "pratica", "data"})
        self.assertEqual(body["ultimo_id"], items[1]["id"])

    def full_practice(self):
        stamp = app.now()
        with app.db() as conn:
            conn.execute("""UPDATE practices SET owner_first_name='Luca',owner_last_name='Langella',owner_phone='3296576954',
                            owner_email='luca@example.com',species='Cane',estimated_weight='14',service_type='Cremazione singola',
                            status='Da consegnare',payment_status='Acconto',total_text='140',pickup_date='2026-12-10',
                            pickup_address='Via Piero Ciampi 5, Collesalvetti' WHERE id=?""", (self.pid,))
            pickup = conn.execute(
                """INSERT INTO calendar_events(event_type,title,animal_name,linked_practice_id,start_at,end_at,address,zone,event_status,created_by,created_at,updated_at)
                   VALUES('Ritiro','RITIRO DOROTY','Doroty',?,'2026-12-10T10:00:00','2026-12-10T10:30:00','Via Piero Ciampi 5, Collesalvetti tel 3296576954','Livorno','Ritirato',?,?,?)""",
                (self.pid, self.admin["id"], stamp, stamp)).lastrowid
            delivery = conn.execute(
                """INSERT INTO calendar_events(event_type,title,animal_name,linked_practice_id,start_at,end_at,destination_site,event_status,created_by,created_at,updated_at)
                   VALUES('Riconsegna in sede','RICONSEGNA DOROTY','Doroty',?,'2026-12-18T15:30:00','2026-12-18T16:00:00','Livorno','In programma',?,?,?)""",
                (self.pid, self.admin["id"], stamp, stamp)).lastrowid
        return pickup, delivery

    def test_practice_notifications_carry_the_main_practice_data(self):
        # Richiesta esplicita dell'utente (12/12/2026): per ogni notifica
        # collegata a una pratica (creazione, cambi di stato, pagamenti,
        # calendario) il testo per Muse riporta i dati principali.
        pickup, delivery = self.full_practice()
        self.emit("practice_delivered", "Pratica consegnata", "Doroty • Luca Langella", self.pid)
        with app.db() as conn:
            # evento del calendario: nessun practice_id, solo l'URL dell'evento
            ns.emit_notification(conn, "calendar_event_updated", "Evento modificato", "RICONSEGNA DOROTY",
                                 actor_user_id=self.admin["id"], payload={"url": f"/calendario/{delivery}"})
            ns.emit_notification(conn, "payment_received", "Pagamento ricevuto", "Luca Langella • D • € 140,00",
                                 actor_user_id=self.admin["id"], payload={"url": f"/pratiche/{self.pid}"})
        expected = [
            "Pratica: CR-000029",
            "Cliente: Luca Langella",
            "Animale: Doroty · Cane · 14 kg",
            "Servizio: Singola",
            "Ritiro: Gio 10/12/2026 10:00 · Via Piero Ciampi 5, Collesalvetti tel [telefono] (zona Livorno)",
            "Consegna: Ven 18/12/2026 15:30 · in sede Livorno",
            "Stato: Da consegnare",
            "Pagamento: € 140,00 D · Acconto",
        ]
        items = self.call()[1]["notifiche"]
        self.assertEqual(len(items), 3)
        for item in items:
            self.assertEqual(item["pratica"], "CR-000029")
            details = item["testo"].split("\n\n", 1)[1].split("\n")
            self.assertEqual(details, expected)
            self.assertNotIn("3296576954", item["testo"])
            self.assertNotIn("example.com", item["testo"])
        self.assertTrue(items[1]["testo"].startswith("RICONSEGNA DOROTY\n\n"))

    def test_calendar_event_without_practice_and_missing_data_are_left_out(self):
        stamp = app.now()
        with app.db() as conn:
            event = conn.execute(
                """INSERT INTO calendar_events(event_type,title,start_at,end_at,event_status,created_by,created_at,updated_at)
                   VALUES('Ritiro','RITIRO SENZA PRATICA','2026-12-10T10:00:00','2026-12-10T10:30:00','In programma',?,?,?)""",
                (self.admin["id"], stamp, stamp)).lastrowid
            ns.emit_notification(conn, "calendar_event_created", "Nuovo evento", "RITIRO SENZA PRATICA",
                                 actor_user_id=self.admin["id"], payload={"url": f"/calendario/{event}"})
        self.emit("practice_created", "Nuova pratica", "Doroty", self.pid)
        first, second = self.call()[1]["notifiche"]
        self.assertEqual(first["testo"], "RITIRO SENZA PRATICA")
        self.assertIsNone(first["pratica"])
        # pratica con pochi dati: solo le righe presenti
        self.assertEqual(second["testo"], "Doroty\n\nPratica: CR-000029\nAnimale: Doroty\nStato: Ritirato\nPagamento: Da saldare")

    def test_a_broken_summary_never_blocks_the_notification(self):
        with patch.object(ns, "_MUSE_PRACTICE_SUMMARY", side_effect=RuntimeError("boom")):
            self.emit("practice_created", "Nuova pratica", "Doroty", self.pid)
        item = self.call()[1]["notifiche"][0]
        self.assertEqual((item["testo"], item["pratica"]), ("Doroty", "CR-000029"))

    def get_practices(self, path, auth="Bearer chiave-di-prova"):
        self.handler.path = path
        self.handler.headers = {"Authorization": auth} if auth else {}
        number = path.split("/api/muse/practices/", 1)[1] if "/api/muse/practices/" in path else None
        with patch.dict(os.environ, {"MUSE_API_KEY": "chiave-di-prova"}):
            self.handler.muse_practices_api(number)
        return self.responses[-1]

    def snapshot(self):
        with app.db() as conn:
            return [list(map(tuple, conn.execute(f"SELECT * FROM {t} ORDER BY id").fetchall()))
                    for t in ("practices", "calendar_events", "practice_history", "muse_notification_events")]

    def test_practice_endpoint_returns_main_data_without_contacts_and_changes_nothing(self):
        # Richiesta esplicita dell'utente (12/12/2026): GET
        # /api/muse/practices/<numero> in sola lettura.
        self.full_practice()
        with app.db() as conn:
            conn.execute("UPDATE practices SET owner_company='Studio tel 0586 123456' WHERE id=?", (self.pid,))
        before = self.snapshot()
        status, body = self.get_practices("/api/muse/practices/cr-000029")
        self.assertEqual(status, 200)
        p = body["pratica"]
        self.assertEqual(p["numero"], "CR-000029")
        self.assertEqual(p["cliente"], "Luca Langella (Studio tel [telefono])")
        self.assertEqual(p["animale"], {"nome": "Doroty", "specie": "Cane", "peso": "14 kg"})
        self.assertIsNone(p["secondo_animale"])
        self.assertEqual(p["servizio"], "Singola")
        self.assertEqual(p["ritiro"]["data"], "2026-12-10T10:00")
        with app.db() as conn:
            conn.execute("UPDATE calendar_events SET all_day=1 WHERE event_type='Riconsegna in sede'")
        self.assertEqual(self.get_practices("/api/muse/practices/CR-000029")[1]["pratica"]["consegna"]["data"], "2026-12-18")
        with app.db() as conn:
            conn.execute("UPDATE calendar_events SET all_day=0 WHERE event_type='Riconsegna in sede'")
        before = self.snapshot()
        self.assertEqual(p["ritiro"]["quando"], "Gio 10/12/2026 10:00")
        self.assertEqual(p["ritiro"]["luogo"], "Via Piero Ciampi 5, Collesalvetti tel [telefono] (zona Livorno)")
        self.assertEqual(p["consegna"]["tipo"], "Riconsegna in sede")
        self.assertEqual(p["consegna"]["luogo"], "in sede Livorno")
        self.assertEqual(p["stato"], "Da consegnare")
        self.assertEqual(p["pagamento"], {"importo": 140.0, "circuito": "D", "stato": "Acconto",
                                          "acconto": 0.0, "incassato": 0.0, "residuo": 140.0})
        dump = repr(body)
        for secret in ("3296576954", "123456", "example.com", "luca@"):
            self.assertNotIn(secret, dump)
        self.assertEqual(self.snapshot(), before)

    def test_practice_endpoint_not_found_trash_and_auth(self):
        self.assertEqual(self.get_practices("/api/muse/practices/CR-999999")[0], 404)
        with app.db() as conn:
            conn.execute("UPDATE practices SET deleted_at=? WHERE id=?", (app.now(), self.pid))
        self.assertEqual(self.get_practices("/api/muse/practices/CR-000029")[0], 404)
        self.assertEqual(self.get_practices("/api/muse/practices/CR-000029", auth=None)[0], 401)
        self.assertEqual(self.get_practices("/api/muse/practices?limit=5", auth="Bearer no")[0], 401)

    def test_recent_practices_endpoint(self):
        stamp = app.now()
        with app.db() as conn:
            for n in range(2, 6):
                conn.execute("""INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,animal_name)
                                VALUES(?,?,?,?,?,?,?,?)""", (f"CR-00003{n}", "Privato", "Livorno", "Ritirato", f"2026-12-1{n}T09:00:00", stamp, self.admin["id"], f"Animale {n}"))
            conn.execute("UPDATE practices SET deleted_at=? WHERE practice_number='CR-000035'", (stamp,))
            # la pratica base del setUp nasce "adesso": la si porta indietro
            # cosi' l'ordine non dipende dal giorno in cui gira il test
            conn.execute("UPDATE practices SET created_at='2026-01-01T09:00:00' WHERE id=?", (self.pid,))
        before = self.snapshot()
        status, body = self.get_practices("/api/muse/practices?limit=2")
        self.assertEqual(status, 200)
        self.assertEqual([p["numero"] for p in body["pratiche"]], ["CR-000034", "CR-000033"])
        status, body = self.get_practices("/api/muse/practices")
        self.assertEqual(len(body["pratiche"]), 4)  # default 20, senza quella nel Cestino
        self.assertEqual(self.get_practices("/api/muse/practices?limit=0")[0], 400)
        self.assertEqual(self.get_practices("/api/muse/practices?limit=abc")[0], 400)
        self.assertEqual(self.get_practices("/api/muse/practices?limit=500")[0], 400)
        self.assertEqual(len(self.get_practices("/api/muse/practices?limit=100")[1]["pratiche"]), 4)
        self.assertEqual(self.snapshot(), before)

    def economic_practices(self):
        # (numero, circuito, stato pagamento, totale, acconto)
        stamp = app.now()
        data = [("CR-000101", "W", "Da saldare", "200", ""), ("CR-000102", "W", "Acconto", "300", "100"),
                ("CR-000103", "W", "Pagato", "150", ""), ("CR-000104", "D", "Da saldare", "120", ""),
                ("CR-000105", "D", "Acconto", "400", "150"), ("CR-000106", "D", "Acconto", "80", "30")]
        with app.db() as conn:
            conn.execute("DELETE FROM practices")
            for n, (number, channel, status, total, deposit) in enumerate(data):
                conn.execute(
                    """INSERT INTO practices(practice_number,request_origin,destination_branch,status,created_at,updated_at,created_by,
                       animal_name,payment_status,price_cremation,total_text,deposit,deposit_final) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (number, "Privato", "Livorno", "Ritirato", f"2026-12-0{n+1}T09:00:00", stamp, self.admin["id"], "Rex", status,
                     total if channel == "W" else "", total if channel == "D" else "",
                     deposit if channel == "W" else "", deposit if channel == "D" else ""))

    def test_pagination_with_total_lets_muse_read_every_practice(self):
        self.economic_practices()
        seen, offset = [], 0
        while True:
            body = self.get_practices(f"/api/muse/practices?limit=4&offset={offset}")[1]
            self.assertEqual(body["totale"], 6)
            seen += [p["numero"] for p in body["pratiche"]]
            if not body["altre_disponibili"]:
                break
            offset += 4
        self.assertEqual(seen, ["CR-000106", "CR-000105", "CR-000104", "CR-000103", "CR-000102", "CR-000101"])
        body = self.get_practices("/api/muse/practices?limit=4&offset=10")[1]
        self.assertEqual((body["totale"], body["pratiche"], body["altre_disponibili"]), (6, [], False))
        self.assertEqual(self.get_practices("/api/muse/practices?offset=-1")[0], 400)

    def test_filters_and_deposit_and_remaining(self):
        self.economic_practices()
        before = self.snapshot()
        body = self.get_practices("/api/muse/practices?circuito=d&stato_pagamento=acconto")[1]
        self.assertEqual(body["totale"], 2)
        self.assertEqual(body["filtri"], {"circuito": "D", "stato_pagamento": "Acconto"})
        by_number = {p["numero"]: p["pagamento"] for p in body["pratiche"]}
        self.assertEqual(by_number["CR-000105"], {"importo": 400.0, "circuito": "D", "stato": "Acconto",
                                                  "acconto": 150.0, "incassato": 150.0, "residuo": 250.0})
        self.assertEqual(by_number["CR-000106"]["residuo"], 50.0)
        self.assertEqual(self.get_practices("/api/muse/practices?circuito=W")[1]["totale"], 3)
        self.assertEqual(self.get_practices("/api/muse/practices?stato_pagamento=Da%20saldare")[1]["totale"], 2)
        self.assertEqual(self.get_practices("/api/muse/practices?stato_pagamento=Da+saldare")[1]["totale"], 2)
        paid = self.get_practices("/api/muse/practices?stato_pagamento=Pagato")[1]["pratiche"][0]["pagamento"]
        self.assertEqual((paid["incassato"], paid["residuo"]), (150.0, 0.0))
        self.assertEqual(self.get_practices("/api/muse/practices?circuito=X")[0], 400)
        self.assertEqual(self.get_practices("/api/muse/practices?stato_pagamento=Boh")[0], 400)
        self.assertEqual(self.snapshot(), before)

    def call_summary(self, query="", auth="Bearer chiave-di-prova"):
        self.handler.path = "/api/muse/practices/summary" + query
        self.handler.headers = {"Authorization": auth} if auth else {}
        with patch.dict(os.environ, {"MUSE_API_KEY": "chiave-di-prova"}):
            self.handler.muse_practices_summary_api()
        return self.responses[-1]

    def test_summary_groups_by_channel_and_payment_status(self):
        self.economic_practices()
        before = self.snapshot()
        status, body = self.call_summary()
        self.assertEqual(status, 200)
        groups = {(g["circuito"], g["stato_pagamento"]): g for g in body["gruppi"]}
        self.assertEqual(groups[("D", "Acconto")], {"circuito": "D", "stato_pagamento": "Acconto", "pratiche": 2,
                                                    "importo": 480.0, "incassato": 180.0, "residuo": 300.0})
        self.assertEqual(groups[("W", "Pagato")]["residuo"], 0.0)
        self.assertEqual(groups[("W", "Acconto")]["residuo"], 200.0)
        self.assertEqual([(g["circuito"], g["stato_pagamento"]) for g in body["gruppi"]],
                         [("W", "Da saldare"), ("W", "Acconto"), ("W", "Pagato"), ("D", "Da saldare"), ("D", "Acconto")])
        channels = {c["circuito"]: c for c in body["per_circuito"]}
        self.assertEqual((channels["W"]["pratiche"], channels["W"]["residuo"]), (3, 400.0))
        self.assertEqual((channels["D"]["pratiche"], channels["D"]["residuo"]), (3, 420.0))
        self.assertEqual(body["totale"], {"pratiche": 6, "importo": 1250.0, "incassato": 430.0, "residuo": 820.0})
        self.assertEqual(self.call_summary("?circuito=W")[1]["totale"]["pratiche"], 3)
        self.assertEqual(self.call_summary(auth=None)[0], 401)
        self.assertEqual(self.call_summary("?circuito=Z")[0], 400)
        self.assertEqual(self.snapshot(), before)

    def test_practice_routes_are_before_login(self):
        source = Path(app.__file__).read_text(encoding="utf-8")
        login = source.index('if path == "/login": return self.login_page()')
        self.assertLess(source.index('if path == "/api/muse/practices": return self.muse_practices_api()'), login)
        self.assertLess(source.index('if path == "/api/muse/practices/summary": return self.muse_practices_summary_api()'),
                        source.index('match = re.fullmatch(r"/api/muse/practices/([^/]{1,40})", path)'))
        self.assertLess(source.index('match = re.fullmatch(r"/api/muse/practices/([^/]{1,40})", path)'), login)

    def test_phones_and_emails_are_removed_from_the_text(self):
        self.emit("practice_created", "Nuova pratica", "Rex • Luca Rossi 329 657 6954 • luca.rossi@example.com • +39 0586 123456 • chiamare 3331234567, grazie • ritiro 2026-12-12 o 12.12.2026 • € 1.250,00 • CR-000029 11/12/2026 10:30")
        text = self.call()[1]["notifiche"][0]["testo"]
        self.assertNotIn("6954", text)
        self.assertNotIn("example.com", text)
        self.assertNotIn("123456", text)
        self.assertNotIn("3331234567", text)
        self.assertIn("[telefono]", text)
        self.assertIn("[email]", text)
        for kept in ("2026-12-12", "12.12.2026", "Rex", "Luca Rossi", "€ 1.250,00", "CR-000029", "11/12/2026 10:30"):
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
