# Hannah — lokaler Sprachassistent für Smart Home und ioBroker

Hannah ist ein **selbst gehosteter, deutschsprachiger Sprachassistent** für das Smart Home: eine Alternative zu Amazon Alexa und Google Assistant, die im eigenen Netz läuft. Spracherkennung und Befehlsverständnis arbeiten **lokal und ohne Cloud-Zwang**, gesteuert wird dein Zuhause über [ioBroker](https://www.iobroker.net/). Gesprochen wird mit Hannah über eigene ESP32-S3-Satelliten mit Wake-Word, per Telegram, Microsoft Teams oder im Terminal.

📖 **Dokumentation:** [hannah-docs.leonie.network](https://hannah-docs.leonie.network) — Installation, Einrichtung und Bedienung
💬 **Austausch:** [Hannah-Thread im ioBroker-Forum](https://forum.iobroker.net/topic/84378/hannah-open-source-smart-home-sprachassistentin)

---

## Was kann der Sprachassistent?

- **Smart Home per Sprache steuern:** Licht, Steckdosen, Heizung, Klimageräte, Rollläden über ioBroker
- **Fragen beantworten:** Temperatur, Fenster und Türen, Wetter, Gerätezustände
- **Timer, Wecker und Nachrichten** zwischen den Bewohnern
- **Automatisierungen:** Trigger, die auf Ereignisse im Haus reagieren
- **Gespräche mit einem Sprachmodell (optional):** lokal per Ollama oder über OpenAI, Groq, Mistral
- **Sprechererkennung (optional):** erkennt, wer spricht, und vergibt Rechte je nach Person
- **Anwesenheit:** Wer ist zu Hause, wer schläft, auch per Bluetooth-Tag
- **Musik (optional):** Satelliten als Lautsprecher in [Music Assistant](https://music-assistant.io/)
- **Sprachausgabe nach Wahl:** Piper (lokal, offline), Azure oder Amazon Polly

---

## Wie funktioniert Hannah?

```
ESP32-S3-Satellit ── UDP ──→ [ Proxy (optional) ] ──→ Hannah Core
                                                       ├─ Spracherkennung (faster-whisper)
                                                       ├─ Befehlsverständnis (regelbasiert)
                                                       ├─ Sprachmodell (optional)
                                                       └─ Sprachausgabe (Piper / Azure / Polly)

Hannah Core ←─ gRPC ─→ ioBroker-Adapter, WebUI, Telegram, Teams, Timer, VoiceID
```

---

## Installation: Docker oder nativ

**Docker (Schnellstart):** Der [Compose-Generator in der Dokumentation](https://hannah-docs.leonie.network/manual/installation/) erzeugt nach ein paar Klicks eine fertige `docker-compose.yml`. Dort steht auch die vollständige Compose-Datei zum selbst Anpassen.

**Native Installation** auf Linux (z. B. Raspberry Pi), ohne Docker:

```bash
curl -fsSL https://raw.githubusercontent.com/NurPech/hannah/master/core/deploy/install.sh | sudo bash
```

Die [Installationsanleitung](https://hannah-docs.leonie.network/manual/installation/) beschreibt Konfiguration, weitere Komponenten und Updates.

**Du brauchst:** einen Linux-Server für Hannah Core, eine ioBroker-Instanz, einen MQTT-Broker und mindestens einen Satelliten.

---

## Komponenten

| Komponente | Aufgabe |
|---|---|
| [Core](https://hannah-docs.leonie.network/components/core/) | Herzstück: Spracherkennung, Befehlsverständnis, Sprachausgabe, Gerätesteuerung |
| [WebUI](https://hannah-docs.leonie.network/components/webui/) | Einstellungen und Nutzerverwaltung im Browser |
| [ioBroker-Adapter](https://hannah-docs.leonie.network/components/iobroker-adapter/) | Verbindet Hannah mit deinem Smart Home |
| [Satellit](https://hannah-docs.leonie.network/components/satellite/) | Mikrofon und Lautsprecher im Raum |
| [Asset Server](https://hannah-docs.leonie.network/components/asset-server/) | Sounds für die Satelliten |
| [Proxy](https://hannah-docs.leonie.network/components/proxy/) | Entlastet Core bei vielen Satelliten |
| [VoiceID](https://hannah-docs.leonie.network/components/voiceid/) | Sprechererkennung |
| [Timer](https://hannah-docs.leonie.network/components/timer/) | Timer und Wecker |
| [Telegram](https://hannah-docs.leonie.network/components/telegram/), [Teams](https://hannah-docs.leonie.network/components/msteams/), [Chat](https://hannah-docs.leonie.network/components/chat/) | Hannah per Text |
| [LogCollector](https://hannah-docs.leonie.network/components/logcollector/) | Logs aller Komponenten an einem Ort |
| [AutoDeploy](https://hannah-docs.leonie.network/components/autodeploy/) | Automatische Updates bei nativer Installation |

---

## Hardware: ESP32-S3-Satellit

Der Satellit ist eine eigene runde Platine mit ESP32-S3, vier Mikrofonen, Lautsprecher-Verstärker und LED-Ring. Das Wake-Word wird direkt auf dem Gerät erkannt. Die Platine lässt sich [fertig bestückt bei PCBWay bestellen](https://hannah-docs.leonie.network/components/satellite/pcb-order/).

Noch keine Hardware? Der [Lite-Satellit](https://hannah-docs.leonie.network/components/satellite/lite/) macht deinen PC zum Ausprobieren zum Satelliten.

---

## Mitmachen

Hannah ist ein Hobbyprojekt. Fragen, Ideen und Fehlerberichte gerne als [GitHub Issue](https://github.com/NurPech/hannah/issues). Pull Requests sind willkommen. Dieses Repository ist ein Mirror: Die Entwicklung findet an anderer Stelle statt, PRs werden manuell zurück übernommen.

Änderungen je Version stehen im [CHANGELOG](CHANGELOG.md).
