"""Servizio modulare per storico e invio Web Push di Pet Paradise Manager."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote
from zoneinfo import ZoneInfo

from calendar_service import event_reminder_label, event_type_emoji
# Riuso dello strumento 'anomalie' di Mau AI (stessi 4 controlli, stessa
# soglia _ANOMALY_STALE_DAYS, nessuna logica duplicata) per il riepilogo
# proattivo quotidiano - vedi process_daily_anomalies. Non e' un'importazione
# circolare: ai_assistant.py non importa (ne' direttamente ne'
# indirettamente, tramite calendar_service/shift_service/balance_service)
# questo modulo.
import ai_assistant

ROME_TZ = ZoneInfo("Europe/Rome")


def _rome_now() -> datetime:
    """Ora attuale calcolata esplicitamente sul fuso di Roma, invece di
    affidarsi alla TZ di sistema (che sull'ambiente di deploy puo' restare
    UTC anche con la variabile d'ambiente TZ impostata): restituisce un
    datetime naive il cui valore rappresenta pero' l'ora civile italiana,
    cosi' che promemoria/riepiloghi orari (es. "Riepilogo del giorno" alle
    9:00) scattino davvero all'ora configurata e non con 1-2 ore di ritardo."""
    return datetime.now(ROME_TZ).replace(tzinfo=None)


NOTIFICATION_TYPES = {
    "practice_created": ("Nuova pratica", "🐾"),
    "practice_updated": ("Pratica modificata", "✏️"),
    "pickup_30m": ("Recupero tra 30 minuti", "⏰"),
    "delivery_scheduled": ("Consegna programmata", "📅"),
    "practice_delivered": ("Pratica consegnata", "📦"),
    "payment_received": ("Pagamento ricevuto", "💰"),
    "payment_due": ("Pratica ancora da saldare", "⚠️"),
    "whatsapp_sent": ("WhatsApp inviato", "📲"),
    "whatsapp_error": ("Errore invio WhatsApp", "❌"),
    "thank_you_sent": ("Messaggio di ringraziamento inviato", "💚"),
    "whatsapp_cron_error": ("Errore Cron WhatsApp", "❌"),
    "appointment_created": ("Nuovo appuntamento", "📆"),
    "appointment_reminder": ("Promemoria appuntamenti", "⏰"),
    "backup_completed": ("Backup completato", "✅"),
    "system_error": ("Errori di sistema", "🚨"),
    "push_test": ("Test notifiche push", "🔔"),
    "catalog_sent": ("Catalogo inviato", "📖"),
    "article_ordered": ("Articolo da ordinare", "📦"),
    "partner_request_created": ("PORTALE VETERINARI · Nuova richiesta", "🩺"),
    "partner_request_urgent": ("PORTALE VETERINARI · Richiesta URGENTE", "🚨"),
    "partner_request_reminder": ("PORTALE VETERINARI · Ancora da confermare", "⏰"),
    "partner_request_cancelled": ("PORTALE VETERINARI · Richiesta annullata", "🚫"),
    "partner_freezer_update": ("PORTALE VETERINARI · Congelatore", "❄️"),
    "calendar_event_created": ("Evento calendario creato", "CAL"),
    "calendar_event_updated": ("Evento calendario modificato", "MOD"),
    "calendar_event_cancelled": ("Evento calendario annullato", "ANN"),
    "calendar_reminder_30m": ("Evento tra 30 minuti", "30M"),
    "calendar_remember": ("Eventi da ricordare (Ricorda)", "🔔"),
    "calendar_daily_summary": ("Riepilogo calendario giornaliero", "OGGI"),
    "calendar_comment": ("Nuovo commento calendario", "MSG"),
    "daily_summary": ("Riepilogo del giorno", "☀️"),
    "daily_anomalies": ("Controllo anomalie di Mau AI", "🔎"),
    "cremation_cycle_waiting": ("Ciclo cremazione in attesa", "🔥"),
}

# iOS Safari (Web Push su PWA installata) non espone alcun modo, via API, di
# mostrare un'icona di categoria separata dall'icona dell'app nel banner
# nativo: ne' il campo "badge" ne' la Badging API renderizzano un simbolo nel
# banner, e la riga "da NomeApp" sotto il titolo e' generata da iOS stesso
# dal manifest, non modificabile via payload (verificato prima di
# implementare, come richiesto). L'unica leva realmente disponibile e'
# anteporre un singolo simbolo al TITOLO del push (mai al corpo, che resta
# sintetico senza emoji come da richiesta precedente) — qui solo per le
# categorie esplicitamente richieste, tutte le altre restano invariate.
NOTIFICATION_TITLE_SYMBOLS = {
    "daily_summary": "🔔",
    "daily_anomalies": "🔔",
    "calendar_daily_summary": "🔔",
    "appointment_reminder": "🔔",
    "calendar_reminder_30m": "🔔",
    "calendar_remember": "🔔",
    "practice_updated": "✏️",
    "calendar_event_updated": "✏️",
    "practice_delivered": "📦",
    "delivery_scheduled": "📦",
    "pickup_30m": "🚚",
    "partner_request_created": "🩺",
    "partner_request_urgent": "🚨🩺",
    "partner_request_reminder": "⏰🩺",
    "partner_request_cancelled": "🚫🩺",
    "partner_freezer_update": "❄️🩺",
}


def notification_push_title(notification_type: str, title: str) -> str:
    """Titolo effettivamente mostrato nel banner push (mai quello salvato in
    notifications.title, usato invece dal Centro notifiche in-app): antepone
    il simbolo di categoria solo per i tipi mappati sopra."""
    symbol = NOTIFICATION_TITLE_SYMBOLS.get(notification_type)
    return f"{symbol} {title}" if symbol else title


# Tipi il cui invio push merita suono/vibrazione anche a telefono silenzioso
# in tasca: guasti, cose che bloccano un incasso, e un nuovo evento appena
# inserito in calendario (da notare subito, non solo quando si riapre
# l'app). Tutto il resto resta a priorità normale (visibile solo nel Centro
# notifiche e nel badge).
HIGH_PRIORITY_NOTIFICATION_TYPES = frozenset({
    "payment_due",
    "system_error",
    "whatsapp_error",
    "whatsapp_cron_error",
    "calendar_event_created",
    "partner_freezer_update",
    "calendar_remember",
})


# Richieste dei veterinari dal portale: NON devono mai passare inosservate.
# Priorita' "critica" = piu' forte di "alta": il push resta a schermo finche'
# qualcuno non lo tocca, vibra a lungo e ha un titolo inconfondibile. Questi
# tipi non si possono disattivare dalle preferenze personali.
PORTAL_BRAND = "PORTALE VETERINARI"
CRITICAL_NOTIFICATION_TYPES = frozenset({
    "partner_request_created",
    "partner_request_urgent",
    "partner_request_reminder",
})
# "calendar_remember": l'utente ha spuntato "Ricorda" proprio perche' l'evento
# non va dimenticato, quindi arriva anche a chi ha spento le notifiche
# (richiesta esplicita dell'utente, 06/11/2026).
MANDATORY_NOTIFICATION_TYPES = CRITICAL_NOTIFICATION_TYPES | frozenset({"partner_request_cancelled", "partner_freezer_update", "calendar_remember"})


def notification_priority(notification_type: str) -> str:
    if notification_type in CRITICAL_NOTIFICATION_TYPES:
        return "critica"
    return "alta" if notification_type in HIGH_PRIORITY_NOTIFICATION_TYPES else "normale"


def push_bullets(*parts) -> str:
    """Unisce solo le parti non vuote con '•', per corpi di notifica push
    sintetici che non mostrano mai un'informazione a valore zero/assente."""
    return " • ".join(str(p) for p in parts if p)


# Per tipo raggruppabile, l'etichetta (singolare, plurale) usata quando più
# occorrenze dello stesso tipo per lo stesso utente arrivano entro
# GROUP_WINDOW_MINUTES l'una dall'altra: invece di N notifiche push separate,
# la riga viene aggiornata sul posto con un riassunto ("5 nuovi ritiri oggi").
# Un tipo non elencato qui usa comunque il fallback generico "<etichetta> × N".
GROUP_WINDOW_MINUTES = 5
# Gli eventi di calendario restano sempre individuali (richiesta esplicita
# dell'utente: "ogni evento deve inviare la sua notifica"): raggrupparli,
# come si fa per altri tipi ad alto volume, faceva "sparire" visivamente
# eventi diversi dentro un'unica notifica riassuntiva con i testi concatenati,
# rendendo poco chiaro quanti e quali eventi fossero davvero arrivati.
NON_GROUPABLE_NOTIFICATION_TYPES = frozenset({
    "partner_request_created",
    "partner_request_urgent",
    "partner_request_reminder",
    "partner_request_cancelled",
    "partner_freezer_update",
    "calendar_event_created",
    "calendar_event_updated",
    "calendar_event_cancelled",
    "calendar_reminder_30m",
    "calendar_remember",
})
NOTIFICATION_GROUP_LABELS = {
    "practice_created": ("nuovo ritiro", "nuovi ritiri"),
    "practice_delivered": ("pratica consegnata", "pratiche consegnate"),
    "payment_received": ("pagamento ricevuto", "pagamenti ricevuti"),
    "payment_due": ("pratica ancora da saldare", "pratiche ancora da saldare"),
    "article_ordered": ("prodotto da ordinare", "prodotti da ordinare"),
}


def _group_summary_text(conn: sqlite3.Connection, notification_type: str, count: int, notification_id: int | None = None) -> str:
    if notification_type == "calendar_event_created" and notification_id:
        # A differenza degli altri tipi raggruppati, qui il fallback generico
        # "Evento calendario creato × N" non diceva nulla di utile: l'utente
        # deve capire subito DI COSA si tratta (tipo, zona/sede, animale) anche
        # quando più eventi vengono creati in rapida successione. Ogni "text"
        # salvato per riga e' gia' il corpo arricchito (titolo + eventuale
        # specie/peso/cremazione), quindi basta elencarli.
        rows = conn.execute(
            "SELECT text FROM notification_group_items WHERE notification_id=? ORDER BY id DESC LIMIT 3",
            (notification_id,),
        ).fetchall()
        items = [row["text"] for row in rows if row["text"]]
        if items:
            items.reverse()
            summary = " • ".join(items)
            extra = count - len(items)
            return f"{summary} +{extra} altri" if extra > 0 else summary
    if notification_type in NOTIFICATION_GROUP_LABELS:
        singular, plural = NOTIFICATION_GROUP_LABELS[notification_type]
        return f"Oggi: {count} {plural if count > 1 else singular}"
    label = NOTIFICATION_TYPES.get(notification_type, ("Notifica", ""))[0]
    return f"{label} × {count}"

def ensure_notification_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS notifications (
      id INTEGER PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      actor_user_id INTEGER REFERENCES users(id),
      title TEXT NOT NULL,
      text TEXT NOT NULL,
      type TEXT NOT NULL,
      practice_id INTEGER REFERENCES practices(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL,
      read_at TEXT,
      is_read INTEGER NOT NULL DEFAULT 0,
      payload TEXT NOT NULL DEFAULT '{}',
      group_count INTEGER NOT NULL DEFAULT 1,
      archived_at TEXT
    );
    CREATE TABLE IF NOT EXISTS notification_group_items (
      id INTEGER PRIMARY KEY,
      notification_id INTEGER NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
      title TEXT NOT NULL,
      text TEXT NOT NULL,
      practice_id INTEGER REFERENCES practices(id) ON DELETE SET NULL,
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_notification_group_items_notification ON notification_group_items(notification_id);
    CREATE TABLE IF NOT EXISTS notification_preferences (
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      type TEXT NOT NULL,
      enabled INTEGER NOT NULL DEFAULT 1,
      PRIMARY KEY(user_id,type)
    );
    CREATE TABLE IF NOT EXISTS push_subscriptions (
      id INTEGER PRIMARY KEY,
      user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
      endpoint TEXT UNIQUE NOT NULL,
      p256dh TEXT NOT NULL,
      auth TEXT NOT NULL,
      user_agent TEXT,
      device_name TEXT,
      platform TEXT,
      created_at TEXT NOT NULL,
      updated_at TEXT NOT NULL,
      last_error TEXT
    );
    CREATE TABLE IF NOT EXISTS notification_delivery_log (
      id INTEGER PRIMARY KEY,
      notification_id INTEGER REFERENCES notifications(id) ON DELETE CASCADE,
      subscription_id INTEGER REFERENCES push_subscriptions(id) ON DELETE SET NULL,
      success INTEGER NOT NULL,
      error TEXT,
      created_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS scheduled_notification_events (
      event_key TEXT PRIMARY KEY,
      created_at TEXT NOT NULL
    );
    -- Registro per Muse, l'assistente personale dell'utente (richiesta
    -- esplicita, 12/12/2026): una riga per ogni notifica emessa, una sola
    -- volta e mai modificata (a differenza di notifications, che ha una riga
    -- per destinatario e viene raggruppata sul posto). Letto da
    -- GET /api/muse/notifications.
    CREATE TABLE IF NOT EXISTS muse_notification_events (
      id INTEGER PRIMARY KEY,
      type TEXT NOT NULL,
      priority TEXT NOT NULL DEFAULT 'normale',
      title TEXT NOT NULL,
      text TEXT NOT NULL,
      practice_number TEXT NOT NULL DEFAULT '',
      created_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_muse_notification_events_created ON muse_notification_events(created_at);
    CREATE INDEX IF NOT EXISTS idx_notifications_user_created ON notifications(user_id,is_read,created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_notifications_practice ON notifications(practice_id,created_at DESC);
    CREATE INDEX IF NOT EXISTS idx_push_subscriptions_user ON push_subscriptions(user_id);
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(push_subscriptions)")}
    for name in ("device_name", "platform"):
        if name not in columns:
            conn.execute(f"ALTER TABLE push_subscriptions ADD COLUMN {name} TEXT")
    notification_columns = {row[1] for row in conn.execute("PRAGMA table_info(notifications)")}
    if "group_count" not in notification_columns:
        conn.execute("ALTER TABLE notifications ADD COLUMN group_count INTEGER NOT NULL DEFAULT 1")
    if "archived_at" not in notification_columns:
        conn.execute("ALTER TABLE notifications ADD COLUMN archived_at TEXT")


MUSE_RETENTION_DAYS = 30
MUSE_MAX_RESULTS = 200
_MUSE_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
# Numeri di telefono: almeno 8 cifre (con eventuale +, spazi, punti o
# trattini). Non tocca importi ("€ 150,00"), date, orari ne' numeri pratica
# ("CR-000029", 6 cifre).
# Date scritte con separatori ("2026-12-12", "12.12.2026", "12-12-2026"):
# hanno 8 cifre come un telefono ma vanno lasciate.
_MUSE_DATE_RE = re.compile(r"\d{4}[-.]\d{1,2}[-.]\d{1,2}|\d{1,2}[-.]\d{1,2}[-.]\d{4}")
_MUSE_PHONE_RE = re.compile(r"(?<![\w\-/.,])\+?\d(?:[ .\-]?\d){7,}(?![\w/])")


def muse_safe_text(value) -> str:
    """Testo della notifica come nel gestionale, ma senza email e numeri di
    telefono (richiesta dell'utente: non esporre a Muse piu' del necessario)."""
    text = _MUSE_EMAIL_RE.sub("[email]", str(value or ""))
    return _MUSE_PHONE_RE.sub(lambda m: m.group(0) if _MUSE_DATE_RE.fullmatch(m.group(0)) else "[telefono]", text).strip()


# Funzione che riassume i dati della pratica collegata a una notifica per
# Muse (impostata da app.py con set_muse_practice_summary, che ha tutti gli
# helper di prezzi/stati): (conn, practice_id, payload) ->
# (numero_pratica, testo_riepilogo) oppure None.
_MUSE_PRACTICE_SUMMARY = None


def set_muse_practice_summary(function) -> None:
    global _MUSE_PRACTICE_SUMMARY
    _MUSE_PRACTICE_SUMMARY = function


def record_muse_event(conn, notification_type, title, text, practice_id=None, payload=None) -> int | None:
    """Una riga nel registro per Muse per ogni notifica emessa, prima e
    indipendentemente dalle preferenze dei singoli utenti. Se la notifica e'
    collegata a una pratica (direttamente o tramite un evento del calendario)
    il testo viene arricchito con i dati principali della pratica (richiesta
    esplicita dell'utente, 12/12/2026). Un errore qui non deve mai bloccare
    la notifica vera."""
    try:
        practice_number = ""
        full_text = str(text or "")
        summary = None
        if _MUSE_PRACTICE_SUMMARY is not None:
            try:  # solo letture: un errore lascia il testo originale
                summary = _MUSE_PRACTICE_SUMMARY(conn, practice_id, dict(payload or {}))
            except Exception:
                summary = None
        if summary:
            practice_number, details = summary
            if details:
                full_text = f"{full_text}\n\n{details}" if full_text.strip() else details
        elif practice_id:
            row = conn.execute("SELECT practice_number FROM practices WHERE id=?", (practice_id,)).fetchone()
            practice_number = (row[0] if row else "") or ""
        now_value = _rome_now()
        cur = conn.execute(
            """INSERT INTO muse_notification_events(type,priority,title,text,practice_number,created_at)
               VALUES(?,?,?,?,?,?)""",
            (notification_type, notification_priority(notification_type), muse_safe_text(title),
             muse_safe_text(full_text), practice_number or "", now_value.isoformat(timespec="seconds")),
        )
        cutoff = (now_value - timedelta(days=MUSE_RETENTION_DAYS)).isoformat(timespec="seconds")
        conn.execute("DELETE FROM muse_notification_events WHERE created_at<?", (cutoff,))
        return cur.lastrowid
    except sqlite3.Error:
        return None


def parse_muse_since(value: str):
    """'2026-12-12', '2026-12-12T09:30' o con fuso ('...Z', '+01:00') ->
    stringa confrontabile con created_at (ora italiana, senza fuso).
    None se il valore non e' valido."""
    raw = (value or "").strip()
    if not raw:
        return ""
    try:
        moment = datetime.fromisoformat(raw.replace("Z", "+00:00").replace(" ", "T"))
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(ZoneInfo("Europe/Rome")).replace(tzinfo=None)
    return moment.isoformat(timespec="seconds")


def muse_events(conn, since: str = "", after_id: int = 0, limit: int = MUSE_MAX_RESULTS) -> list[dict]:
    rows = conn.execute(
        """SELECT * FROM muse_notification_events
           WHERE created_at>? AND id>? ORDER BY id ASC LIMIT ?""",
        (since or "", int(after_id or 0), max(1, min(int(limit), MUSE_MAX_RESULTS))),
    ).fetchall()
    return [{
        "id": row["id"],
        "tipo": row["type"],
        "categoria": NOTIFICATION_TYPES.get(row["type"], ("Notifica", ""))[0],
        "priorita": row["priority"],
        "titolo": row["title"],
        "testo": row["text"],
        "pratica": row["practice_number"] or None,
        "data": row["created_at"],
    } for row in rows]


def preference_enabled(conn: sqlite3.Connection, user_id: int, notification_type: str) -> bool:
    if notification_type in MANDATORY_NOTIFICATION_TYPES:
        return True  # richieste dal portale: mai disattivabili, per nessun utente
    row = conn.execute(
        "SELECT enabled FROM notification_preferences WHERE user_id=? AND type=?",
        (user_id, notification_type),
    ).fetchone()
    return row is None or bool(row["enabled"])


def _recipient_ids(conn, target_user_ids=None):
    # Il pool dei possibili destinatari e' sempre tutto lo staff attivo (non
    # solo gli admin): chi deve davvero ricevere una notifica di un dato tipo
    # e' gia' governato da preference_enabled(), tramite gli interruttori per
    # tipo in "Il mio profilo" — richiesta esplicita dell'utente, prima un
    # operatore non riceveva mai una notifica per un'azione fatta da un
    # collega, indipendentemente dalle sue preferenze.
    recipients = {int(value) for value in target_user_ids if value} if target_user_ids is not None else set()
    if not recipients:
        recipients = {row["id"] for row in conn.execute("SELECT id FROM users WHERE active=1")}
    return sorted(recipients)


def emit_notification(
    conn: sqlite3.Connection,
    notification_type: str,
    title: str,
    text: str,
    practice_id: int | None = None,
    actor_user_id: int | None = None,
    payload: dict | None = None,
    target_user_ids=None,
    db_path: str | Path | None = None,
):
    """Registra uno storico per destinatario e avvia l'invio push senza bloccare.

    Se più occorrenze dello stesso tipo per lo stesso destinatario arrivano
    entro GROUP_WINDOW_MINUTES l'una dall'altra, non viene inserita una nuova
    riga: quella già aperta viene aggiornata sul posto con un riassunto
    ("5 nuovi ritiri oggi") e il push riusa lo stesso tag, cosicché l'OS
    sostituisca visivamente la notifica precedente invece di accatastarne
    una nuova. Ogni occorrenza individuale resta comunque consultabile in
    notification_group_items (il "espandi" nel Centro notifiche).
    """
    if notification_type not in NOTIFICATION_TYPES:
        raise ValueError(f"Tipo notifica non registrato: {notification_type}")
    record_muse_event(conn, notification_type, title, text, practice_id, payload)
    payload = dict(payload or {})
    if practice_id:
        payload.setdefault("url", f"/pratiche/{practice_id}")
        payload.setdefault("practice_id", practice_id)
    else:
        payload.setdefault("url", "/notifiche")
    action_url = payload.pop("action_url", None)
    action_label = payload.pop("action_label", None)
    created_at = _rome_now().isoformat(timespec="seconds")
    window_start = (_rome_now() - timedelta(minutes=GROUP_WINDOW_MINUTES)).isoformat(timespec="seconds")
    priority = notification_priority(notification_type)
    queued = []
    for user_id in _recipient_ids(conn, target_user_ids):
        if not preference_enabled(conn, user_id, notification_type):
            continue
        existing = None if notification_type in NON_GROUPABLE_NOTIFICATION_TYPES else conn.execute(
            """SELECT id,group_count FROM notifications
               WHERE user_id=? AND type=? AND is_read=0 AND created_at>=?
               ORDER BY id DESC LIMIT 1""",
            (user_id, notification_type, window_start),
        ).fetchone()
        if existing:
            notification_id = existing["id"]
            group_count = existing["group_count"] + 1
            conn.execute(
                """INSERT INTO notification_group_items(notification_id,title,text,practice_id,created_at)
                   VALUES(?,?,?,?,?)""",
                (notification_id, title, text, practice_id, created_at),
            )
            grouped_text = _group_summary_text(conn, notification_type, group_count, notification_id)
            conn.execute(
                """UPDATE notifications SET title=?,text=?,created_at=?,group_count=?,payload=?
                   WHERE id=?""",
                (title, grouped_text, created_at, group_count,
                 json.dumps(payload, ensure_ascii=False), notification_id),
            )
            push_text = grouped_text
        else:
            cur = conn.execute(
                """INSERT INTO notifications(user_id,actor_user_id,title,text,type,practice_id,created_at,payload)
                   VALUES(?,?,?,?,?,?,?,?)""",
                (user_id, actor_user_id, title, text, notification_type, practice_id, created_at,
                 json.dumps(payload, ensure_ascii=False)),
            )
            notification_id = cur.lastrowid
            group_count = 1
            conn.execute(
                """INSERT INTO notification_group_items(notification_id,title,text,practice_id,created_at)
                   VALUES(?,?,?,?,?)""",
                (notification_id, title, text, practice_id, created_at),
            )
            push_text = text
        subscriptions = conn.execute(
            "SELECT id,endpoint,p256dh,auth FROM push_subscriptions WHERE user_id=?", (user_id,)
        ).fetchall()
        # un'azione rapida ha senso solo su un'occorrenza singola: una volta
        # raggruppata, non è più chiaro a quale elemento si applicherebbe.
        push_data = {"title": notification_push_title(notification_type, title), "body": push_text, "icon": "/assets/pwa-192.png", **payload,
                     "badge": "/assets/favicon-32.png", "tag": f"ppm-group-{notification_id}",
                     "type": notification_type, "notification_id": notification_id,
                     "priority": priority, "sticky": priority == "critica",
                     "url": f"/notifiche/{notification_id}/apri"}
        if group_count == 1 and action_url and action_label:
            push_data["action_url"] = action_url
            push_data["action_label"] = action_label
        for subscription in subscriptions:
            queued.append({
                "notification_id": notification_id,
                "subscription_id": subscription["id"],
                "subscription": {"endpoint": subscription["endpoint"], "keys": {
                    "p256dh": subscription["p256dh"], "auth": subscription["auth"]}},
                "data": push_data,
            })
    if queued and db_path:
        threading.Thread(target=_deliver_batch, args=(str(db_path), queued), daemon=True).start()
    return [item["notification_id"] for item in queued]


def _deliver_batch(db_path: str, queued: list[dict]) -> None:
    private_key = os.environ.get("VAPID_PRIVATE_KEY", "").strip()
    subject = os.environ.get("VAPID_SUBJECT", "mailto:assistenza@petparadise.it").strip()
    try:
        from pywebpush import WebPushException, webpush
    except Exception:
        WebPushException = Exception
        webpush = None
    for item in queued:
        success = 0
        error = ""
        remove_subscription = False
        try:
            if not private_key:
                raise RuntimeError("VAPID_PRIVATE_KEY non configurata")
            if webpush is None:
                raise RuntimeError("dipendenza pywebpush non disponibile")
            webpush(
                subscription_info=item["subscription"],
                data=json.dumps(item["data"], ensure_ascii=False),
                vapid_private_key=private_key,
                vapid_claims={"sub": subject},
                timeout=10,
            )
            success = 1
        except WebPushException as exc:
            status = getattr(getattr(exc, "response", None), "status_code", None)
            error = f"Web Push HTTP {status}" if status else f"Web Push {type(exc).__name__}"
            remove_subscription = status in (404, 410)
        except Exception as exc:
            error = f"Web Push {type(exc).__name__}: {str(exc)[:180]}"
        try:
            with sqlite3.connect(db_path, timeout=15) as conn:
                conn.execute(
                    "INSERT INTO notification_delivery_log(notification_id,subscription_id,success,error,created_at) VALUES(?,?,?,?,?)",
                    (item["notification_id"], item["subscription_id"], success, error,
                     _rome_now().isoformat(timespec="seconds")),
                )
                if remove_subscription:
                    conn.execute("DELETE FROM push_subscriptions WHERE id=?", (item["subscription_id"],))
                elif error:
                    conn.execute("UPDATE push_subscriptions SET last_error=? WHERE id=?", (error, item["subscription_id"]))
                else:
                    conn.execute("UPDATE push_subscriptions SET last_error='' WHERE id=?", (item["subscription_id"],))
        except Exception as exc:
            print(f"[PUSH] log invio non salvato: {type(exc).__name__}", flush=True)


def process_scheduled_notifications(conn, db_path) -> int:
    """Crea una sola volta i promemoria imminenti e i saldi attualmente dovuti."""
    current = _rome_now()
    today = current.date().isoformat()
    # SELECT ristretto alle sole colonne lette nel corpo sottostante (mai
    # "SELECT *"): audit RAM (richiesta esplicita dell'utente), stessa
    # identica condizione/risultato, solo meno dati trasferiti per riga.
    rows = conn.execute("""SELECT id,owner_first_name,owner_last_name,animal_name,practice_number,
                                  destination_branch,pickup_time FROM practices
                           WHERE (deleted_at IS NULL OR deleted_at='') AND pickup_date=?""", (today,)).fetchall()
    created = 0
    for row in rows:
        owner = " ".join(x for x in (row["owner_first_name"], row["owner_last_name"]) if x).strip()
        base = push_bullets(row["animal_name"] or row["practice_number"], owner or None, row["destination_branch"] or None)
        time_text = (row["pickup_time"] or "")[:5]
        if time_text and len(time_text) == 5:
            try:
                due = datetime.fromisoformat(f"{today}T{time_text}") - timedelta(minutes=30)
                if due <= current < due + timedelta(minutes=15):
                    created += _scheduled_once(conn, db_path, f"pickup-30m-{row['id']}-{today}-{time_text}", "pickup_30m",
                                               "Ritiro tra 30 minuti", base, row["id"])
            except ValueError:
                pass
    # Stesso principio: solo id/numero pratica/sede servono per il corpo
    # della notifica "Pratica urgente" sotto - mai importi/dati economici
    # (quella notifica non mostra ne' calcola alcun importo).
    unpaid = conn.execute("""SELECT id,practice_number,destination_branch FROM practices
                             WHERE (deleted_at IS NULL OR deleted_at='')
                             AND status='Consegnato' AND COALESCE(payment_status,'Da saldare')='Da saldare'""").fetchall()
    for row in unpaid:
        day = current.date().isoformat()
        urgent_body = push_bullets(row["practice_number"], f'Ritiro {row["destination_branch"]}' if row["destination_branch"] else None)
        created += _scheduled_once(conn, db_path, f"payment-due-{row['id']}-{day}", "payment_due",
                                   "Pratica urgente", urgent_body, row["id"])
    return created


def process_calendar_notifications(conn, db_path, current=None) -> int:
    """Deliver due calendar reminders and the idempotent 09:00 daily summary."""
    current=current or _rome_now();stamp=current.isoformat(timespec="seconds");created=0
    tables={row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "calendar_events" not in tables:return 0
    conn.execute("""UPDATE calendar_event_notifications SET status='annullato',error='Evento non piu attivo'
      WHERE status='programmato' AND event_id IN (SELECT id FROM calendar_events
      WHERE deleted_at IS NOT NULL OR COALESCE(event_status,'') IN ('Annullato','Completato'))""")
    due=conn.execute("""SELECT n.id,n.notification_type,e.id event_id,e.title,e.start_at,e.all_day,e.event_type FROM calendar_event_notifications n
      JOIN calendar_events e ON e.id=n.event_id WHERE n.status='programmato' AND n.scheduled_at<=?
      AND (e.deleted_at IS NULL OR e.deleted_at='') AND COALESCE(e.event_status,'')!='Annullato' ORDER BY n.scheduled_at LIMIT 100""",(stamp,)).fetchall()
    for row in due:
        changed=conn.execute("UPDATE calendar_event_notifications SET status='in_invio' WHERE id=? AND status='programmato'",(row["id"],)).rowcount
        if not changed:continue
        try:
            if str(row["notification_type"] or "").startswith("calendar_remember_"):
                minutes=row["notification_type"].rsplit("_",1)[-1]
                when=(row["start_at"] or "")[11:16]
                when_text="tutto il giorno" if row["all_day"] else (f"alle {when}" if when else "")
                emit_notification(conn,"calendar_remember",f"{event_type_emoji(row['event_type'])} Ricorda · {event_reminder_label(minutes)}",push_bullets(row["title"],when_text),payload={"url":f'/calendario/{row["event_id"]}'},db_path=db_path)
            else:
                emit_notification(conn,"calendar_reminder_30m",f"{event_type_emoji(row['event_type'])} Evento tra 30 minuti",row["title"],payload={"url":f'/calendario/{row["event_id"]}'},db_path=db_path)
            conn.execute("UPDATE calendar_event_notifications SET status='inviato',sent_at=?,error='' WHERE id=?",(stamp,row["id"]));created+=1
        except Exception as exc:
            conn.execute("UPDATE calendar_event_notifications SET status='fallito',error=? WHERE id=?",(f"{type(exc).__name__}: {exc}"[:500],row["id"]))
    today=current.date().isoformat()
    if current.hour==9:
        rows=conn.execute("""SELECT id,title,start_at FROM calendar_events WHERE start_at<=? AND end_at>=?
          AND (deleted_at IS NULL OR deleted_at='') AND COALESCE(event_status,'') NOT IN ('Annullato','Completato') ORDER BY start_at""",(today+"T23:59:59",today+"T00:00:00")).fetchall()
        if rows:
            key=f"calendar-daily-summary-{today}"
            if not conn.execute("SELECT 1 FROM scheduled_notification_events WHERE event_key=?",(key,)).fetchone():
                conn.execute("INSERT INTO scheduled_notification_events(event_key,created_at) VALUES(?,?)",(key,stamp))
                if len(rows)==1:
                    text=push_bullets((rows[0]["start_at"] or "")[11:16],rows[0]["title"])
                else:
                    first_time=(rows[0]["start_at"] or "")[11:16]
                    text=push_bullets(f"{len(rows)} eventi",f"dalle {first_time}" if first_time else None)
                emit_notification(conn,"calendar_daily_summary","Eventi di oggi",text,payload={"url":f"/calendario?data={today}"},db_path=db_path);created+=1
    return created


def _scheduled_once(conn, db_path, key, kind, title, text, practice_id):
    if conn.execute("SELECT 1 FROM scheduled_notification_events WHERE event_key=?", (key,)).fetchone():
        return 0
    conn.execute("INSERT INTO scheduled_notification_events(event_key,created_at) VALUES(?,?)",
                 (key, _rome_now().isoformat(timespec="seconds")))
    emit_notification(conn, kind, title, text, practice_id=practice_id, db_path=db_path)
    return 1


def _daily_summary_counts(conn, today: str) -> tuple[int, int, int, int]:
    ritiri = conn.execute(
        """SELECT count(*) n FROM practices WHERE (deleted_at IS NULL OR deleted_at='')
           AND status='In programma' AND pickup_date=?""", (today,),
    ).fetchone()["n"]
    consegne = conn.execute(
        """SELECT count(*) n FROM practices WHERE (deleted_at IS NULL OR deleted_at='')
           AND status='Consegnato' AND date(updated_at)=?""", (today,),
    ).fetchone()["n"]
    incomplete = conn.execute(
        """SELECT count(*) n FROM practices WHERE (deleted_at IS NULL OR deleted_at='')
           AND data_complete=0 AND status!='Consegnato'""",
    ).fetchone()["n"]
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "reminders" in tables:
        other_reminders = conn.execute(
            "SELECT count(*) n FROM reminders WHERE completed_at IS NULL AND reminder_type!='practice_incomplete'",
        ).fetchone()["n"]
    else:
        other_reminders = 0
    return ritiri, consegne, incomplete, other_reminders


def _format_daily_summary(ritiri: int, consegne: int, incomplete: int, other_reminders: int) -> str:
    """Solo le categorie con almeno un elemento compaiono nel corpo, separate
    da '•': un riepilogo a zero voci non deve elencare zeri irrilevanti."""
    def plural(n, singular, plural_form):
        return f"{n} {singular if n == 1 else plural_form}"
    parts = []
    if ritiri:
        parts.append(plural(ritiri, "ritiro", "ritiri"))
    if consegne:
        parts.append(plural(consegne, "consegna", "consegne"))
    if incomplete:
        parts.append(plural(incomplete, "pratica da completare", "pratiche da completare"))
    if other_reminders:
        parts.append(plural(other_reminders, "promemoria", "promemoria"))
    return push_bullets(*parts) if parts else "Nessuna attività da segnalare"


TIME_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def process_daily_summaries(conn, db_path, current=None) -> int:
    """Invia a ciascun operatore il proprio 'Riepilogo del giorno', una sola
    volta al giorno, all'orario che ha impostato in Personalizza. Se non ha
    attivato esplicitamente l'interruttore, non riceve nulla. Controllato
    dallo stesso poll ogni 5 minuti del cron WhatsApp: una finestra di 10
    minuti assorbe l'imprecisione di quel poll senza mai inviarne due."""
    current = current or _rome_now()
    today = current.date().isoformat()
    rows = conn.execute(
        """SELECT user_id,
                  MAX(CASE WHEN key='daily_summary_enabled' THEN value END) enabled,
                  MAX(CASE WHEN key='daily_summary_time' THEN value END) time_value
           FROM user_preferences
           WHERE key IN ('daily_summary_enabled','daily_summary_time')
           GROUP BY user_id""",
    ).fetchall()
    created = 0
    for row in rows:
        if row["enabled"] != "1":
            continue
        time_value = (row["time_value"] or "").strip()
        if not TIME_HHMM_RE.match(time_value):
            continue
        try:
            configured = datetime.fromisoformat(f"{today}T{time_value}:00")
        except ValueError:
            continue
        if not (configured <= current < configured + timedelta(minutes=10)):
            continue
        key = f"daily-summary-{row['user_id']}-{today}"
        if conn.execute("SELECT 1 FROM scheduled_notification_events WHERE event_key=?", (key,)).fetchone():
            continue
        conn.execute(
            "INSERT INTO scheduled_notification_events(event_key,created_at) VALUES(?,?)",
            (key, current.isoformat(timespec="seconds")),
        )
        ritiri, consegne, incomplete, other_reminders = _daily_summary_counts(conn, today)
        text = _format_daily_summary(ritiri, consegne, incomplete, other_reminders)
        emit_notification(
            conn, "daily_summary", "Riepilogo di oggi", text,
            target_user_ids=[row["user_id"]], payload={"url": "/"}, db_path=db_path,
        )
        created += 1
    return created


# Etichette (singolare, plurale) per i 4 "tipo" prodotti da
# ai_assistant._tool_anomalie - mai una descrizione/soglia diversa da
# quella gia' verificata li' (vedi _ANOMALY_STALE_DAYS in ai_assistant.py):
# qui solo la forma compatta per il corpo di una notifica push.
_DAILY_ANOMALY_LABELS = {
    "saldo_aperto_da_troppo_tempo": ("saldo aperto da troppo tempo", "saldi aperti da troppo tempo"),
    "ritiro_o_riconsegna_in_ritardo": ("ritiro/riconsegna in ritardo", "ritiri/riconsegne in ritardo"),
    "smaltimento_in_sospeso_da_troppo_tempo": ("smaltimento in sospeso", "smaltimenti in sospeso"),
    "ordine_fornitore_fallito": ("ordine fornitore fallito", "ordini fornitore falliti"),
}


def _format_daily_anomalies(anomalie: list) -> str:
    """Corpo sintetico per la notifica push, stesso stile di
    _format_daily_summary: solo le categorie con almeno un elemento,
    separate da '•'. Un tipo imprevisto (nessuna modifica futura a
    _tool_anomalie aggiunta qui per errore) viene comunque contato in una
    voce generica, mai perso silenziosamente."""
    def plural(n, singular, plural_form):
        return f"{n} {singular if n == 1 else plural_form}"
    counts: dict = {}
    altro = 0
    for a in anomalie:
        tipo = a.get("tipo")
        if tipo in _DAILY_ANOMALY_LABELS:
            counts[tipo] = counts.get(tipo, 0) + 1
        else:
            altro += 1
    parts = [plural(counts[t], *_DAILY_ANOMALY_LABELS[t]) for t in _DAILY_ANOMALY_LABELS if counts.get(t)]
    if altro:
        parts.append(plural(altro, "altra anomalia", "altre anomalie"))
    return push_bullets(*parts) if parts else "Nessuna anomalia trovata"


_DAILY_ANOMALIES_DEFAULT_TIME = "08:00"
# Domanda posta automaticamente a Mau AI quando si apre la notifica
# (richiesta esplicita dell'utente: "piu' interattivo, non solo la
# classica notifica giornaliera") - stessa frase che un utente scriverebbe
# a mano in chat, nessuna scorciatoia che aggiri lo strumento reale.
DAILY_ANOMALIES_CHAT_QUESTION = "Mostrami le anomalie di oggi"


def process_partner_pending(conn, db_path, current=None) -> int:
    """Promemoria ripetuti per le richieste del portale ancora "da confermare".

    Urgenti: dopo 15 minuti e poi ogni 15 minuti (ogni 30 dopo le prime 2 ore),
    a qualunque ora. Normali: dopo 30 minuti e poi ogni ora (ogni 3 ore dopo
    le prime 6), solo dalle 07:00 alle 21:00. Ogni scadenza genera una sola
    notifica (chiave univoca); se la richiesta viene confermata o annullata i
    promemoria si fermano da soli."""
    current = current or _rome_now()
    objects = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
    if "partner_request_status" not in objects or "scheduled_notification_events" not in objects:
        return 0
    rows = conn.execute(
        """SELECT r.id,r.urgent,r.created_at,r.animal_name,r.species,
                  COALESCE(NULLIF(v.short_name,''),v.clinic_name) AS clinic
           FROM partner_requests r
           JOIN partner_request_status s ON s.request_id=r.id
           JOIN partner_clinics pc ON pc.id=r.clinic_id
           JOIN veterinarians v ON v.id=pc.veterinarian_id
           WHERE s.public_status='ricevuta'""").fetchall()
    created = 0
    for row in rows:
        try:
            born = datetime.strptime(row["created_at"], "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=ZoneInfo("UTC")).astimezone(ROME_TZ).replace(tzinfo=None)
        except ValueError:
            continue
        age = (current - born).total_seconds() / 60
        urgent = bool(row["urgent"])
        if urgent:
            if age < 15:
                continue
            bucket = 1 + int((age - 15) // 15) if age < 120 else 100 + int((age - 120) // 30)
        else:
            if age < 30 or not (7 <= current.hour < 21):
                continue
            bucket = 1 + int((age - 30) // 60) if age < 360 else 100 + int((age - 360) // 180)
        key = f"partner-pending-{row['id']}-{bucket}"
        if conn.execute("SELECT 1 FROM scheduled_notification_events WHERE event_key=?", (key,)).fetchone():
            continue
        conn.execute("INSERT INTO scheduled_notification_events(event_key,created_at) VALUES(?,?)",
                     (key, current.isoformat(timespec="seconds")))
        minutes = int(age)
        waiting = f"{minutes} min" if minutes < 120 else f"{minutes // 60} h"
        emit_notification(
            conn, "partner_request_reminder", f"{PORTAL_BRAND} · ANCORA DA CONFERMARE",
            push_bullets(row["clinic"], row["animal_name"] or row["species"], f"in attesa da {waiting}",
                         "URGENTE" if urgent else None),
            payload={"url": "/richieste-portale"}, db_path=db_path)
        created += 1
    return created


def process_daily_anomalies(conn, db_path, current=None) -> int:
    """Invia a ciascun utente ATTIVO il riepilogo giornaliero delle anomalie
    gia' rilevate dallo strumento 'anomalie' di Mau AI
    (ai_assistant._tool_anomalie - stessi 4 controlli, stessa soglia,
    nessun criterio nuovo inventato qui), una sola volta al giorno,
    all'orario configurato - stesso meccanismo di process_daily_summaries
    (finestra di 10 minuti, idempotenza via scheduled_notification_events).

    A differenza di process_daily_summaries, attivo PER DEFAULT per ogni
    utente (richiesta esplicita dell'utente: nessuna azione richiesta per
    iniziare a riceverlo) - un utente che non ha mai toccato "Il mio
    profilo" lo riceve comunque, all'orario di default
    _DAILY_ANOMALIES_DEFAULT_TIME; disattivarlo o cambiare orario resta
    possibile li', esattamente come il riepilogo del giorno. Aprendo la
    notifica (url con 'mau_ai_chiedi', letto lato client in APP_JS) la chat
    di Mau AI si apre gia' con la domanda posta e la risposta in corso -
    richiesta esplicita dell'utente di renderlo "piu' interattivo", non
    solo un testo statico."""
    current = current or _rome_now()
    today = current.date().isoformat()
    rows = conn.execute(
        """SELECT u.id AS user_id,
                  MAX(CASE WHEN up.key='daily_anomalies_enabled' THEN up.value END) enabled,
                  MAX(CASE WHEN up.key='daily_anomalies_time' THEN up.value END) time_value
           FROM users u
           LEFT JOIN user_preferences up ON up.user_id=u.id AND up.key IN ('daily_anomalies_enabled','daily_anomalies_time')
           WHERE u.active=1
           GROUP BY u.id""",
    ).fetchall()
    created = 0
    risultato = None
    for row in rows:
        if row["enabled"] == "0":  # esplicitamente disattivato - default e' attivo
            continue
        time_value = (row["time_value"] or _DAILY_ANOMALIES_DEFAULT_TIME).strip()
        if not TIME_HHMM_RE.match(time_value):
            continue
        try:
            configured = datetime.fromisoformat(f"{today}T{time_value}:00")
        except ValueError:
            continue
        if not (configured <= current < configured + timedelta(minutes=10)):
            continue
        key = f"daily-anomalies-{row['user_id']}-{today}"
        if conn.execute("SELECT 1 FROM scheduled_notification_events WHERE event_key=?", (key,)).fetchone():
            continue
        conn.execute(
            "INSERT INTO scheduled_notification_events(event_key,created_at) VALUES(?,?)",
            (key, current.isoformat(timespec="seconds")),
        )
        if risultato is None:
            # Stesso controllo per tutti gli utenti di questo stesso giro
            # di cron (stesso istante): calcolato una volta sola, non
            # ricalcolato per ogni destinatario con lo stesso orario.
            risultato = ai_assistant._tool_anomalie(conn, None, current, {"limite": 10})
        text = _format_daily_anomalies(risultato["anomalie"])
        emit_notification(
            conn, "daily_anomalies", "Controllo anomalie di Mau AI", text,
            target_user_ids=[row["user_id"]],
            payload={"url": f"/?mau_ai_chiedi={quote(DAILY_ANOMALIES_CHAT_QUESTION)}"},
            db_path=db_path,
        )
        created += 1
    return created


def archive_old_notifications(conn, current=None) -> int:
    """Sposta in archivio (non più nell'elenco principale di /notifiche, ma
    recuperabile col filtro 'Mostra archiviate') le notifiche lette da più
    di 30 giorni, per non far crescere all'infinito l'elenco principale."""
    current = current or _rome_now()
    cutoff = (current - timedelta(days=30)).isoformat(timespec="seconds")
    changed = conn.execute(
        """UPDATE notifications SET archived_at=?
           WHERE archived_at IS NULL AND is_read=1 AND read_at IS NOT NULL AND read_at<=?""",
        (current.isoformat(timespec="seconds"), cutoff),
    ).rowcount
    return changed
