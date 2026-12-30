"""
Hannah Settings Manager

Verwaltet, über hannah.models, Persistenz für konfigurierbare Werte, die aus
config.yaml in die DB gewandert sind (nlu.*, llm.system_prompt). iobroker.state_names
war hier bis #257 auch dabei — der Adapter löst die semantische Rolle eines States
inzwischen selbst über common.role auf (AgentDevice.canonical_key), state_names ist
seit #522 ganz entfallen (auch der hartkodierte Fallback für Adapter <1.1.0).
ble.tags/cars haben seit #115 eigene Modelle + CRUD (siehe hannah.ble_tags/hannah.car_registry)
statt hier als JSON-Blob zu laufen. Zwei Tabellen:
  - settings_category: hierarchisch (self-referencing parent), name = voller
    Punkt-Pfad (z.B. "llm")
  - settings: Wert als JSON-Text, gehört zu genau einer Kategorie
"""
import sqlite3
from typing import Callable, Optional

from hannah.models.settings_category import SettingsCategory
from hannah.models.setting import Setting

# Generische, installationsunabhängige Defaults für Kategorien, die früher als
# Beispielwerte in config.example.yaml lagen (#114). llm.system_prompt wird mit ""
# geseedet statt mit einem Text-Default — core/hannah/llm.py's `if system_prompt:`-Guard
# behandelt das als No-Op (kein Persona-Prompt, aber auch kein Fehler), #115.
DEFAULT_NLU_SETTINGS: dict = {
    "turn_on_words": [
        "an", "einschalten", "anschalten", "anmachen", "einmachen", "starte", "aktiviere",
    ],
    "turn_off_words": [
        "aus", "ausschalten", "ausmachen", "ausdrehen", "stoppe", "deaktiviere",
    ],
    "category_words": {
        "licht": "light", "lichter": "light", "lampe": "light", "lampen": "light",
        "stecker": "socket", "strom": "socket",
        "heizung": "thermostat", "heizungen": "thermostat",
        "temperatur": "temperature_sensor", "temperaturen": "temperature_sensor", "warm": "temperature_sensor",
        "fenster": "window",
        "tuer": "door", "tueren": "door",
        "rollladen": "blind", "rolladen": "blind", "rolllaeden": "blind", "rollaeden": "blind",
        "luftqualitaet": "air_quality_sensor", "iaq": "air_quality_sensor", "co2": "air_quality_sensor",
        "voc": "air_quality_sensor", "luftguete": "air_quality_sensor", "luft": "air_quality_sensor",
        "raumluft": "air_quality_sensor",
        "luftfeuchtigkeit": "humidity_sensor", "luftfeuchte": "humidity_sensor",
        "feuchtigkeit": "humidity_sensor", "feuchte": "humidity_sensor",
        "helligkeit": "illuminance_sensor", "lux": "illuminance_sensor",
        "watt": "socket", "leistung": "socket",
    },
    "query_words": ["ist", "sind", "wie", "was", "welche", "wieviel", "status"],
    "temperature_units": ["grad", "°c", "°", "celsius"],
    "percentage_units": ["prozent", "%"],
    # Kategorie-spezifisches Vokabular für die Dispatch-Tabelle in NLU._category_finders
    # (#272) — vorher teils/ganz hartkodierte Literale in nlu.py._find_climate_mode/
    # _find_fan_speed. "hoch"/"runter" sind bewusst gleichzeitig hier (Rolladen: öffnen/
    # schließen) UND in fan_speed_words (Lüfterstufe voll/niedrig) vertreten — die
    # Kategorie-Dispatch-Tabelle entscheidet anhand der Zielkategorie, welche Bedeutung gilt.
    "blind_open_words": ["oeffne", "oeffnen", "rauf", "hoch", "hochfahren"],
    "blind_close_words": ["schliesse", "schliessen", "runter", "herunter", "runterfahren"],
    "climate_mode_words": {
        "cool":     ["kuehlen", "kuehl", "kuehlung", "kuehlmodus"],
        "heat":     ["heizen", "heizbetrieb", "aufwaermen"],
        "dry":      ["trocknen", "trocken", "entfeuchten", "dry"],
        "fan_only": ["lueften", "lueftung", "ventilator", "fan"],
        "auto":     ["auto"],
    },
    "fan_speed_words": {
        "low":    ["leise", "langsam", "niedrig", "schwach"],
        "medium": ["mittel", "mittelschnell"],
        "high":   ["schnell", "stark", "hoch", "voll", "maximum", "maximal"],
        "auto":   ["auto"],
    },
}

# Wortlisten pro Automation-Key — entkoppelt die gesprochene Phrase vom internen Key
# (z.B. "telegram_autoresponder"), der nie direkt als Sprachbefehl gedacht ist. Über die
# Admin-UI erweiterbar (GetSettings/UpdateConfig sind bereits kategorie-generisch, #138).
DEFAULT_AUTOMATION_WORDS: dict = {
    "telegram_autoresponder": [
        "autoresponder", "automatische antwort", "automatische antworten",
        "automatischen antworten", "automatisch antworten", "automatisch geantwortet",
    ],
}

# Fragen-Pool für den geführten Voice-Enrollment-Dialog (hannah#8) — offene Fragen mit
# unterschiedlicher Satzlänge/Register für Varianz in Tonlage/Sprechtempo, einmalig per
# LLM-Prompt generiert statt zur Laufzeit. target_speech_s/max_questions steuern, wann der
# Dialog abbricht (siehe hannah.voice_enrollment.VoiceEnrollmentManager).
DEFAULT_VOICE_ENROLLMENT_SETTINGS: dict = {
    "questions": [
        "Wie ist gerade das Wetter bei dir?",
        "Was hast du heute schon alles gemacht?",
        "Was machst du eigentlich beruflich?",
        "Erzähl mir von deinem Lieblingsessen.",
        "Wie war dein letzter Urlaub?",
        "Was für Musik hörst du gerne?",
        "Wenn du einen Tag frei hättest, was würdest du machen?",
        "Was war das Erste, was du heute Morgen gemacht hast?",
        "Erzähl mir kurz, wie dein Weg zur Arbeit oder Uni aussieht.",
        "Was ist dein Lieblingsort in deiner Wohnung, und warum?",
        "Wie würdest du dein Zuhause jemandem beschreiben, der es noch nie gesehen hat?",
        "Was hast du dir zuletzt Neues gekauft?",
        "Was machst du normalerweise am Wochenende?",
        "Erzähl mir von einem Hobby, das dir wichtig ist.",
        "Wie sieht für dich ein perfekter Feierabend aus?",
        "Was war das letzte Buch oder die letzte Serie, die dich richtig gefesselt hat?",
        "Wenn du kochen müsstest, was würdest du zubereiten?",
        "Was war heute das Interessanteste, das dir passiert ist?",
    ],
    "target_speech_s": 20.0,
    "max_questions": 10,
}

# Presence-Fusion (hannah#294): globale Fusionsparameter, gelten für alle presence_sources-
# Einträge. Pro-Quelle-Konfidenzen (home_confidence/away_confidence) leben nicht hier,
# sondern eigenständig pro Zeile in presence_sources (hannah.presence_sources.PresenceSourceManager)
# — default_confidence ist nur der Vorbelegungswert beim Anlegen einer neuen Quelle.
DEFAULT_PRESENCE_SETTINGS: dict = {
    "default_confidence": 0.3,
    "grace_period_seconds": 120,
}


# Syslog-Ziel der Satelliten (#417): Läuft der Log-Collector nicht (oder meldet er keinen
# Syslog-Empfänger), geht diese Adresse per MQTT an die Satelliten, zum Beispiel direkt der
# Alloy-Stack. Leerer Host = kein Fallback, die Satelliten senden dann nichts.
DEFAULT_SYSLOG_SETTINGS: dict = {
    "fallback_host": "",
    "fallback_port": 514,
}

# Versionsabgleich (#504): Core fragt beim ersten GetComponentVersions-Call den Version-Aggregator
# nach den öffentlichen Versionen und hält die Antwort cache_ttl_s Sekunden. enabled = false schaltet
# den ausgehenden Abruf ab, url ist der Aggregator-Endpunkt (siehe hannah.version_check).
DEFAULT_VERSION_CHECK_SETTINGS: dict = {
    "enabled": True,
    "url": "https://hannah-versions.leonie.network/versions",
    "cache_ttl_s": 3600,
    # #507: Mailbox-Nachricht an die Admins, wenn ein Update länger als notify_after_h Stunden aussteht
    "notify_admins": True,
    "notify_after_h": 24,
}

# Klingeln von Weckern und Timern (#597): nach so vielen Sekunden hört es von selbst auf. 0 = nie.
# timer_display_max_s (#599): so viel Restzeit eines Timers zeigt der LED-Ring höchstens, 0 = keine Anzeige.
DEFAULT_RINGING_SETTINGS: dict = {
    "alarm_timeout_s": 600,
    "timer_timeout_s": 120,
    "timer_display_max_s": 1800,
}

# Stimme je TTS-Backend (#582). Leer = es gilt die Konfiguration (tts.model).
DEFAULT_TTS_SETTINGS: dict = {
    "voices": {"piper": ""},
}


class SettingsManager:
    def __init__(self, db: Callable):
        self._db = db

    def get_categories(self) -> list[dict]:
        return [c.to_dict() for c in SettingsCategory.select(self._db()).all()]

    def get_settings(self) -> list[dict]:
        return [s.to_dict() for s in Setting.select(self._db()).all()]

    def get_category_id(self, path: str) -> Optional[int]:
        cat = SettingsCategory.get(self._db(), name=path)
        return cat.id if cat else None

    def ensure_category(self, path: str) -> int:
        """Get-or-create für eine Kategorie; legt fehlende Ahnen-Kategorien entlang
        des Punkt-Pfads an (z.B. "ble.tags" legt zuerst "ble" an, falls nötig)."""
        db = self._db()
        existing = SettingsCategory.get(db, name=path)
        if existing:
            return existing.id
        parent_id = None
        if "." in path:
            parent_id = self.ensure_category(path.rsplit(".", 1)[0])
        return SettingsCategory.create(db, name=path, parent=parent_id).id

    def create_setting(self, category_id: int, name: str, value) -> Optional[dict]:
        """Legt ein neues Setting an. Gibt None zurück wenn der Name in dieser
        Kategorie bereits existiert."""
        try:
            s = Setting.create(self._db(), category=category_id, name=name, value=value)
        except sqlite3.IntegrityError:
            return None
        return s.to_dict()

    def update_setting_value(self, setting_id: int, value) -> bool:
        s = Setting.get(self._db(), id=setting_id)
        if not s:
            return False
        s.update(value=value)
        return True

    def get_settings_dict(self, category_path: str) -> dict:
        """Rekonstruiert {setting_name: value} für eine Kategorie — für main.py's
        Adapter-Funktionen, die die Legacy-cfg-Shape für NLU/CarTracker/etc. bauen."""
        cat_id = self.get_category_id(category_path)
        if cat_id is None:
            return {}
        return {s["name"]: s["value"] for s in self.get_settings() if s["category"] == cat_id}

    def seed_defaults(self) -> None:
        """Befüllt "nlu" und "llm" (system_prompt) mit generischen Defaults, falls die
        jeweilige Kategorie noch komplett leer ist — für Neuinstallationen mit leerer DB,
        die früher über Beispielwerte in config.example.yaml liefen (#114). Migrierte oder
        per Admin-UI editierte Werte werden nie überschrieben, da nur bei einer leeren
        Kategorie überhaupt geschrieben wird. iobroker.state_names wird seit #257 nicht mehr
        geseedet — nur noch hartkodierter Fallback in hannah.iobroker, nicht editierbar."""
        if not self.get_settings_dict("nlu"):
            cat = self.ensure_category("nlu")
            for name, value in DEFAULT_NLU_SETTINGS.items():
                self.create_setting(cat, name, value)
        if not self.get_settings_dict("automations"):
            cat = self.ensure_category("automations")
            for name, value in DEFAULT_AUTOMATION_WORDS.items():
                self.create_setting(cat, name, value)
        if not self.get_settings_dict("llm"):
            cat = self.ensure_category("llm")
            self.create_setting(cat, "system_prompt", "")
        if not self.get_settings_dict("voice_enrollment"):
            cat = self.ensure_category("voice_enrollment")
            for name, value in DEFAULT_VOICE_ENROLLMENT_SETTINGS.items():
                self.create_setting(cat, name, value)
        if not self.get_settings_dict("presence"):
            cat = self.ensure_category("presence")
            for name, value in DEFAULT_PRESENCE_SETTINGS.items():
                self.create_setting(cat, name, value)
        if not self.get_settings_dict("syslog"):
            cat = self.ensure_category("syslog")
            for name, value in DEFAULT_SYSLOG_SETTINGS.items():
                self.create_setting(cat, name, value)
        if not self.get_settings_dict("version_check"):
            cat = self.ensure_category("version_check")
            for name, value in DEFAULT_VERSION_CHECK_SETTINGS.items():
                self.create_setting(cat, name, value)
        # Fehlende Einzelwerte nachtragen: die Kategorie gibt es auf bestehenden Installationen
        # schon, create_setting() lässt vorhandene Werte stehen.
        cat = self.ensure_category("ringing")
        for name, value in DEFAULT_RINGING_SETTINGS.items():
            self.create_setting(cat, name, value)
        if not self.get_settings_dict("tts"):
            cat = self.ensure_category("tts")
            for name, value in DEFAULT_TTS_SETTINGS.items():
                self.create_setting(cat, name, value)

    def run_data_migrations(self) -> None:
        """Zieht neue Default-Werte einmalig in bestehende Installationen nach — seed_defaults()
        greift nur bei einer leeren Kategorie. Jede Migration läuft genau einmal (Marker in
        applied_migrations), damit ein Wert, den der Nutzer danach bewusst wieder entfernt,
        nicht bei jedem Start zurückkommt. Nach seed_defaults() aufrufen: auf einer frischen
        DB sind die Werte dann schon da, die Migration setzt nur noch ihren Marker."""
        db = self._db()
        applied = {r[0] for r in db.execute('SELECT "name" FROM "applied_migrations"').fetchall()}
        for name, migration in _DATA_MIGRATIONS:
            if name in applied:
                continue
            migration(self)
            db.execute('INSERT INTO "applied_migrations" ("name") VALUES (?)', (name,))
            db.commit()

    def _add_missing_settings(self, category_path: str, defaults: dict) -> None:
        """Legt fehlende Settings einer bestehenden Kategorie mit ihrem Default an — vorhandene
        Werte bleiben unangetastet. Eine fehlende Kategorie bleibt fehlend (sie legt seed_defaults() an)."""
        cat_id = self.get_category_id(category_path)
        if cat_id is None:
            return
        for name, value in defaults.items():
            self.create_setting(cat_id, name, value)

    def _add_missing_category_words(self, words: dict[str, str]) -> None:
        """Ergänzt fehlende Schlüssel in nlu.category_words — vorhandene Einträge (auch
        abweichend gemappte) bleiben unangetastet. Ohne gespeicherte category_words
        greift ohnehin der Fallback in hannah.nlu, dann gibt es nichts zu ergänzen."""
        cat_id = self.get_category_id("nlu")
        if cat_id is None:
            return
        setting = Setting.get(self._db(), category=cat_id, name="category_words")
        if not setting or not isinstance(setting.value, dict):
            return
        missing = {k: v for k, v in words.items() if k not in setting.value}
        if missing:
            setting.update(value={**setting.value, **missing})

    def cleanup_legacy_settings(self) -> None:
        """Entfernt Settings-Categories, die in einer früheren Version noch aus
        config.yaml in die DB migriert wurden, inzwischen aber nicht mehr gelesen
        werden — sonst bleiben sie als scheinbar wirkungslos editierbare Karteileichen
        in der Admin-UI stehen (GetSettings/WebUI zeigen jede DB-Zeile ungefiltert,
        #27 Phase 5). Idempotent, sicher bei jedem Start aufzurufen.

        iobroker.state_names: war bis #257 hier migrierbar (siehe
        deploy/migrate_config_settings.py), ist seit dem ein hartkodierter,
        nicht-editierbarer Fallback in hannah.iobroker — eine schon migrierte Zeile
        würde sonst für immer in der DB liegen bleiben."""
        cat = SettingsCategory.get(self._db(), name="iobroker")
        if cat:
            cat.delete()  # ON DELETE CASCADE räumt zugehörige "settings"-Zeilen mit auf


# Einmalige Datenmigrationen, in Ausführungsreihenfolge — Name ist der Marker in
# applied_migrations und darf nach dem Release nie mehr geändert werden.
_DATA_MIGRATIONS: list[tuple[str, Callable[[SettingsManager], None]]] = [
    # #317: umgangssprachliche Zweifach-L-Schreibweise + Plural für Rollläden
    ("317_blind_category_words", lambda m: m._add_missing_category_words({
        "rolladen": "blind", "rolllaeden": "blind", "rollaeden": "blind",
    })),
    # #507: Admin-Benachrichtigung bei ausstehenden Updates — bestehende version_check-Kategorie
    # bekommt die neuen Schalter, damit sie in der Admin-UI auftauchen
    ("507_version_check_notify_settings", lambda m: m._add_missing_settings("version_check", {
        "notify_admins": DEFAULT_VERSION_CHECK_SETTINGS["notify_admins"],
        "notify_after_h": DEFAULT_VERSION_CHECK_SETTINGS["notify_after_h"],
    })),
]
