/**
 * hannah_net — WiFi (STA mit AP-Fallback), MQTT-Discovery, UDP-Audio-Stream
 *
 * Ablauf:
 *   1. Credentials aus NVS laden (hannah_config)
 *   2a. Credentials vorhanden → WiFi STA
 *   2b. Keine Credentials oder max. Versuche erreicht → AP-Modus "Hannah-Setup-XXXX"
 *   3. STA: MQTT-Client → "hannah/server" → UDP-Socket + Register
 *   4. UDP-Receive-Task: TTS + Status empfangen
 *   5. Heartbeat-Task: alle N Sekunden an Proxy senden
 *
 * UDP-Protokoll (1-Byte Type-Prefix):
 *   0x01 + JSON  = Control  (beide Richtungen)
 *   0x02 + PCM   = Audio    (Satellit → Proxy)
 *   0x03 + PCM   = TTS      (Proxy → Satellit)
 */

#include "hannah_net.h"
#include "hannah_config.h"

#include <string.h>
#include <stdio.h>

#include "esp_log.h"
#include "esp_mac.h"
#include "esp_wifi.h"
#include "esp_event.h"
#include "esp_netif.h"
#include "esp_netif_sntp.h"
#include "esp_sntp.h"
#include "esp_system.h"
#include "esp_ota_ops.h"
#include "esp_heap_caps.h"
#include "esp_timer.h"
#include "esp_task_wdt.h"
#include "nvs.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "freertos/event_groups.h"
#include "freertos/timers.h"
#include "lwip/sockets.h"
#include "lwip/netdb.h"
#include "mqtt_client.h"
#include "mbedtls/platform.h"
#include "cJSON.h"

/* Diagnose der LED-Datenleitung, hannah_led.c. Schwach gebunden: hannah_net haengt nicht von hannah_led ab. */
extern void hannah_led_pin_test(const char *mode) __attribute__((weak));

static const char *TAG = "hannah_net";

#define TYPE_CONTROL    0x01
#define TYPE_AUDIO      0x02
#define TYPE_TTS        0x03
#define UDP_RX_BUF_SIZE 65536
#define WIFI_CONNECTED_BIT  BIT0
#define WIFI_FAIL_BIT       BIT1
#define NET_SNTP_SYNCED_BIT BIT0
#define AP_RECOVERY_INTERVAL_MS (10 * 60 * 1000)  /* Retry-Intervall fürs Original-Netz im AP-Setup-Modus */

/* ── Zustand ─────────────────────────────────────────────────────────────── */

static volatile bool           s_muted      = false;
static hannah_net_hw_mute_cb_t s_hw_mute_cb = NULL;
static int                     s_udp_sock   = -1;
static struct sockaddr_in      s_proxy_addr;
static bool                    s_proxy_ready = false;
static int                     s_wifi_retry  = 0;
static char                    s_proxy_host[64] = {0};
static int                     s_proxy_port     = 0;
static volatile bool           s_ap_mode        = false;
static volatile bool           s_ap_pending_exit = false;  /* Recovery erfolgreich, wartet auf letzten AP-Client */
static bool                    s_sntp_started   = false;
static volatile int64_t        s_last_net_activity_ms = 0;  /* Netzwerk-Watchdog, siehe net_activity_mark() */
static volatile bool           s_register_unconfirmed = false;  /* Register gesendet, Core/Proxy hat noch nicht geantwortet (#516) */

/* Neustart-Diagnose (#165) — siehe hannah_net.h für die öffentliche API. */
#define DIAG_NVS_NAMESPACE  "diag"
#define DIAG_NVS_KEY_COUNT  "restart_count"
#define DIAG_NVS_KEY_SRC    "restart_src"
static uint32_t  s_restart_count  = 0;
static char      s_restart_reason[16] = "unbekannt";

static EventGroupHandle_t        s_wifi_event_group;
static EventGroupHandle_t        s_net_events  = NULL;
static TimerHandle_t             s_sntp_retry  = NULL;
static TimerHandle_t             s_ap_recovery_retry = NULL;
static esp_mqtt_client_handle_t  s_mqtt_client = NULL;
static volatile bool             s_mqtt_stopped = false;  /* Client existiert, ist aber gestoppt (AP-Modus) */
static volatile bool             s_mqtt_connected = false; /* Verbindung zum Broker steht (Netzwerk-Watchdog, #517) */
static volatile int              s_mqtt_outbox_size = -1; /* Cache fürs Heap-Log, siehe on_mqtt_event() */
static esp_netif_t              *s_sta_netif   = NULL;
static esp_netif_t              *s_ap_netif    = NULL;

static hannah_net_status_cb_t   s_status_cb   = NULL;
static hannah_net_tts_cb_t      s_tts_cb      = NULL;
static hannah_net_tts_end_cb_t  s_tts_end_cb  = NULL;
static hannah_net_playback_cb_t s_playback_cb = NULL;
static hannah_net_ota_ok_cb_t          s_ota_ok_cb          = NULL;
static hannah_net_registered_cb_t      s_registered_cb      = NULL;
static hannah_net_ble_watchlist_cb_t   s_ble_watchlist_cb   = NULL;
static char s_ble_watchlist_cache[512];
static int  s_ble_watchlist_cache_len = 0;
static hannah_net_asset_relevant_cb_t  s_asset_relevant_cb  = NULL;
static char s_asset_relevant_cache[512];
static int  s_asset_relevant_cache_len = 0;
static hannah_net_volume_cb_t          s_volume_cb          = NULL;
static hannah_net_volume_cb_t          s_music_volume_cb    = NULL;
static hannah_net_volume_cb_t          s_led_brightness_cb  = NULL;
static int                             s_led_brightness_cache = 0;
static bool                            s_led_brightness_cache_valid = false;
static hannah_net_sampling_cb_t        s_sampling_cb        = NULL;
static hannah_net_virtual_ptt_cb_t        s_virtual_ptt_cb        = NULL;
static hannah_net_play_asset_cb_t         s_play_asset_cb         = NULL;
static hannah_net_start_listening_cb_t    s_start_listening_cb    = NULL;
static hannah_net_notifications_pending_cb_t s_notifications_pending_cb    = NULL;
static bool                                  s_notifications_pending_cache = false;
static bool                                  s_notifications_pending_cache_valid = false;
static hannah_net_syslog_target_cb_t         s_syslog_target_cb          = NULL;
static hannah_net_timer_cb_t                 s_timer_cb                  = NULL;
static char                                  s_syslog_target_cache_host[64];
static uint16_t                              s_syslog_target_cache_port  = 0;
static bool                                  s_syslog_target_cache_valid = false;

/* ── Hilfsfunktionen ─────────────────────────────────────────────────────── */

/* Markiert ein bestätigtes Netzwerk-Lebenszeichen (IP bezogen, MQTT verbunden
 * oder Daten empfangen) für den Netzwerk-Watchdog in heartbeat_task(). Bewusst
 * nicht an WIFI_EVENT_STA_DISCONNECTED gekoppelt — im "Zombie"-WLAN-Fall
 * feuert genau dieses Event nicht mehr, daher braucht es ein aktives Signal. */
static void net_activity_mark(void)
{
    s_last_net_activity_ms = esp_timer_get_time() / 1000;
}

static void send_control(const char *json_str)
{
    if (s_udp_sock < 0 || !s_proxy_ready) return;
    size_t json_len = strlen(json_str);
    size_t pkt_len  = 1 + json_len;
    uint8_t *pkt    = malloc(pkt_len);
    if (!pkt) return;
    pkt[0] = TYPE_CONTROL;
    memcpy(pkt + 1, json_str, json_len);
    sendto(s_udp_sock, pkt, pkt_len, 0,
           (struct sockaddr *)&s_proxy_addr, sizeof(s_proxy_addr));
    free(pkt);
}

static void send_register(void)
{
    const hannah_config_t *cfg = hannah_config_get();

    /* Eigene LAN-IP mitschicken (#535): hinter einer NAT (Docker-Bridge) sieht
     * der Empfänger als Absender nur das NAT-Gateway, der Adapter braucht für
     * "Konfigurieren" und NVS-Updates aber die echte Adresse. Additives Feld;
     * Audio und TTS laufen weiter über die gesehene Absenderadresse (#351). */
    char ip[16];
    hannah_net_get_ip_str(ip, sizeof(ip));

    char msg[400];
    if (cfg->seed[0]) {
        snprintf(msg, sizeof(msg),
                 "{\"type\":\"register\",\"device\":\"%s\","
                 "\"listen_port\":%d,\"ip\":\"%s\",\"seed\":\"%s\"}",
                 cfg->device_id, CONFIG_HANNAH_UDP_LISTEN_PORT,
                 ip, cfg->seed);
    } else {
        snprintf(msg, sizeof(msg),
                 "{\"type\":\"register\",\"device\":\"%s\","
                 "\"listen_port\":%d,\"ip\":\"%s\"}",
                 cfg->device_id, CONFIG_HANNAH_UDP_LISTEN_PORT, ip);
    }
    send_control(msg);
    ESP_LOGI(TAG, "Register: device=%s ip=%s port=%d%s",
             cfg->device_id, ip, CONFIG_HANNAH_UDP_LISTEN_PORT,
             cfg->seed[0] ? " (mit Seed)" : "");
}

/* ── UDP ─────────────────────────────────────────────────────────────────── */

static void udp_connect(const char *host, int port)
{
    if (s_udp_sock >= 0) {
        close(s_udp_sock);
        s_udp_sock = -1;
        s_proxy_ready = false;
    }

    memset(&s_proxy_addr, 0, sizeof(s_proxy_addr));
    s_proxy_addr.sin_family = AF_INET;
    s_proxy_addr.sin_port   = htons(port);
    if (inet_aton(host, &s_proxy_addr.sin_addr) == 0) {
        ESP_LOGE(TAG, "Ungültige Proxy-IP: %s", host);
        return;
    }

    s_udp_sock = socket(AF_INET, SOCK_DGRAM, IPPROTO_UDP);
    if (s_udp_sock < 0) {
        ESP_LOGE(TAG, "socket() fehlgeschlagen: errno=%d", errno);
        return;
    }

    struct sockaddr_in local = {
        .sin_family      = AF_INET,
        .sin_port        = htons(CONFIG_HANNAH_UDP_LISTEN_PORT),
        .sin_addr.s_addr = INADDR_ANY,
    };
    if (bind(s_udp_sock, (struct sockaddr *)&local, sizeof(local)) < 0) {
        ESP_LOGE(TAG, "bind(%d) fehlgeschlagen: errno=%d",
                 CONFIG_HANNAH_UDP_LISTEN_PORT, errno);
        close(s_udp_sock);
        s_udp_sock = -1;
        return;
    }

    struct timeval tv = {
        .tv_sec  = 0,
        .tv_usec = CONFIG_HANNAH_UDP_TIMEOUT_MS * 1000,
    };
    setsockopt(s_udp_sock, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    s_proxy_ready = true;
    ESP_LOGI(TAG, "UDP-Socket → Proxy %s:%d (listen :%d)",
             host, port, CONFIG_HANNAH_UDP_LISTEN_PORT);
    send_register();
    /* #516: "registriert" heißt, dass Core oder der Proxy geantwortet haben, nicht, dass die
     * Anmeldung abgeschickt wurde. UDP kennt keine Verbindung, und der Broker hält hannah/server
     * retained, die Meldung kommt also nach jedem Boot an, auch wenn niemand mehr zuhört. Der
     * Callback (Connect-Sound) feuert deshalb erst beim ersten heartbeat_ack, siehe
     * udp_receive_task(). */
    s_register_unconfirmed = true;
}

static void udp_receive_task(void *arg)
{
    uint8_t *buf = malloc(UDP_RX_BUF_SIZE);
    if (!buf) { vTaskDelete(NULL); return; }

    while (1) {
        if (s_udp_sock < 0) { vTaskDelay(pdMS_TO_TICKS(200)); continue; }

        int len = recv(s_udp_sock, buf, UDP_RX_BUF_SIZE, 0);
        if (len < 2) continue;

        uint8_t  type    = buf[0];
        uint8_t *payload = buf + 1;
        size_t   plen    = len - 1;

        if (type == TYPE_TTS) {
            if (s_tts_cb) s_tts_cb(payload, plen);

        } else if (type == TYPE_CONTROL) {
            buf[len] = '\0';
            cJSON *root = cJSON_ParseWithLength((char *)payload, plen);
            if (!root) continue;

            const cJSON *jtype = cJSON_GetObjectItemCaseSensitive(root, "type");
            if (!cJSON_IsString(jtype)) { cJSON_Delete(root); continue; }

            if (strcmp(jtype->valuestring, "status") == 0) {
                const cJSON *jstate = cJSON_GetObjectItemCaseSensitive(root, "state");
                if (cJSON_IsString(jstate) && s_status_cb)
                    s_status_cb(jstate->valuestring);

            } else if (strcmp(jtype->valuestring, "tts_end") == 0) {
                int sr = 16000;
                const cJSON *jsr = cJSON_GetObjectItemCaseSensitive(root, "sample_rate");
                if (cJSON_IsNumber(jsr)) sr = (int)jsr->valuedouble;
                if (s_tts_end_cb) s_tts_end_cb(sr);

            } else if (strcmp(jtype->valuestring, "stop")   == 0 ||
                       strcmp(jtype->valuestring, "pause")  == 0 ||
                       strcmp(jtype->valuestring, "resume") == 0) {
                if (s_playback_cb) s_playback_cb(jtype->valuestring);

            } else if (strcmp(jtype->valuestring, "start_listening") == 0) {
                if (s_start_listening_cb) s_start_listening_cb();

            } else if (strcmp(jtype->valuestring, "paired") == 0) {
                ESP_LOGI(TAG, "Pairing bestätigt.");
                hannah_config_clear_seed();

            } else if (strcmp(jtype->valuestring, "reregister") == 0) {
                ESP_LOGW(TAG, "Re-Registrierung angefordert.");
                send_register();

            } else if (strcmp(jtype->valuestring, "heartbeat_ack") == 0) {
                net_activity_mark();
                if (s_register_unconfirmed) {
                    /* Erste Antwort von Core oder Proxy seit udp_connect() (#516) */
                    s_register_unconfirmed = false;
                    ESP_LOGI(TAG, "Core/Proxy hat geantwortet — als registriert gemeldet.");
                    if (s_registered_cb) s_registered_cb();
                }
            }

            cJSON_Delete(root);
        }
    }
    free(buf);
    vTaskDelete(NULL);
}

/* ── Heartbeat ───────────────────────────────────────────────────────────── */

/* Hängt heartbeat_task an den Task-Watchdog (TWDT) — deckt einen Hang der
 * Task selbst ab, nicht nur "WLAN tot" (siehe Netzwerk-Watchdog unten). Die
 * Idle-Tasks sind bereits per CONFIG_ESP_TASK_WDT_INIT mit
 * CONFIG_ESP_TASK_WDT_TIMEOUT_S (Default 5s) subscribed; da heartbeat_task
 * nur einmal pro CONFIG_HANNAH_HEARTBEAT_INTERVAL_S (bis zu 300s) füttert,
 * muss das TWDT-Timeout auf einen Wert über diesem Intervall angehoben
 * werden — das gilt dann für alle subscribten Tasks (TWDT hat nur ein
 * gemeinsames Timeout), die Idle-Task-Hang-Erkennung wird also entsprechend
 * länger, statt bei den Default-5s zu bleiben. */
static void heartbeat_task_wdt_setup(void)
{
    uint32_t idle_mask = 0;
#if CONFIG_ESP_TASK_WDT_CHECK_IDLE_TASK_CPU0
    idle_mask |= (1 << 0);
#endif
#if CONFIG_ESP_TASK_WDT_CHECK_IDLE_TASK_CPU1
    idle_mask |= (1 << 1);
#endif
    esp_task_wdt_config_t wdt_cfg = {
        .timeout_ms     = (CONFIG_HANNAH_HEARTBEAT_INTERVAL_S + 5) * 1000,
        .idle_core_mask = idle_mask,
        .trigger_panic  = true,
    };
    esp_task_wdt_reconfigure(&wdt_cfg);
    esp_task_wdt_add(NULL);
}

#if CONFIG_HANNAH_TASK_STACK_REPORT
/* Stack-Verbrauch aller Tasks (#469): usStackHighWaterMark ist der kleinste
 * freie Stack seit dem Start in Byte. Die dauerhaften Task-Stacks sind einer
 * der großen Posten im knappen internen RAM (OTA 20 KB, Asset-Sync 16 KB, ...);
 * erst mit echten Werten lässt sich entscheiden, welche sich verkleinern oder
 * ins PSRAM verlegen lassen. Die Task-Liste liegt kurz im PSRAM, nicht im
 * internen Heap, den wir hier gerade vermessen. */
static void log_task_stacks(void)
{
    UBaseType_t cap = uxTaskGetNumberOfTasks() + 4;
    TaskStatus_t *tasks = heap_caps_malloc(cap * sizeof(TaskStatus_t),
                                           MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
    if (!tasks) {
        ESP_LOGW(TAG, "Task-Stacks: kein PSRAM für die Task-Liste.");
        return;
    }
    UBaseType_t n = uxTaskGetSystemState(tasks, cap, NULL);
    ESP_LOGI(TAG, "Task-Stacks: %u Tasks, frei = kleinster freier Stack seit Start (Byte)",
             (unsigned)n);
    for (UBaseType_t i = 0; i < n; i++) {
        ESP_LOGI(TAG, "Stack: %-16s frei=%u prio=%u",
                 tasks[i].pcTaskName,
                 (unsigned)tasks[i].usStackHighWaterMark,
                 (unsigned)tasks[i].uxCurrentPriority);
    }
    heap_caps_free(tasks);
}
#endif

static void heartbeat_task(void *arg)
{
    heartbeat_task_wdt_setup();

#if CONFIG_HANNAH_TASK_STACK_REPORT
    /* Erster Bericht nach 10 Minuten (alle Init-Tasks laufen, die Start-
     * Spitzen von MQTT und Sendspin sind vorbei), danach stündlich. */
    int64_t next_stack_report_s = 600;
#endif

    while (1) {
        vTaskDelay(pdMS_TO_TICKS(CONFIG_HANNAH_HEARTBEAT_INTERVAL_S * 1000));
        esp_task_wdt_reset();

        if (s_proxy_ready) {
            char msg[96];
            snprintf(msg, sizeof(msg),
                     "{\"type\":\"heartbeat\",\"device\":\"%s\"}",
                     hannah_config_get()->device_id);
            send_control(msg);
            ESP_LOGD(TAG, "Heartbeat.");
        }

        /* Periodisches Heap-Logging — Diagnose für Ressourcenerschöpfungs-
         * Verdachtsfälle (#150): ein Satellit kann UDP-Heartbeats weiter
         * verarbeiten (bereits offener Socket, keine neue Allokation nötig),
         * während OTA (HTTPS/TLS) oder der Webserver (neue eingehende
         * Verbindung) an einem fragmentierten/erschöpften Heap scheitern.
         * Landet im Ringpuffer und damit in /log/last. intern=... zeigt
         * zusätzlich gezielt das MALLOC_CAP_INTERNAL-Freiheap (#184) — der
         * kombinierte Wert (frei=) ist seit #191 von PSRAM dominiert und
         * damit für die Kalibrierung des Heap-Watchdog-Schwellwerts unten
         * nutzlos, da er selbst bei fast leerem internen DRAM kaum sinkt.
         * outbox=... (#266): esp-mqtt hält für jede Subscription/Publish
         * einen Eintrag in seiner internen, intern-DRAM-allokierten Outbox
         * bis das Ack vom Broker zurückkommt — bei schnell aufeinander-
         * folgenden Reconnects (MQTT_EVENT_CONNECTED resubscribt alle Topics)
         * ist ein wachsender Outbox-Stand der Verdacht für das Leck. Der Wert
         * kommt aus dem Cache in on_mqtt_event(), nicht aus einem direkten
         * esp_mqtt_client_get_outbox_size()-Aufruf: der nimmt den API-Lock
         * des MQTT-Tasks, und der hält ihn während eines ganzen Connect-
         * Versuchs (bis zu 2x network_timeout_ms = 20 s) — länger als die 5 s
         * Reserve des TWDT hier, der Task-Watchdog löste aus (#449). */
        /* intern8=/dma=/blk8= (#563): intern= zählt auch den 32-KB-Pool (SPIRAM_MALLOC_RESERVE_INTERNAL), der nur für
         * DMA-Allokationen taugt. intern8= ist das, was eine normale interne Allokation (MALLOC_CAP_INTERNAL|8BIT, zum
         * Beispiel der AEC-Zustand) tatsächlich bekommen kann, dma= das DMA-fähige interne Freiheap, blk8= der größte
         * zusammenhängende Block dafür. Die Felder stehen am Ende, die bisherigen bleiben unverändert. */
        ESP_LOGI(TAG, "Heap: frei=%lu min_je=%lu intern=%lu outbox=%d intern8=%lu dma=%lu blk8=%lu",
                 (unsigned long)esp_get_free_heap_size(),
                 (unsigned long)esp_get_minimum_free_heap_size(),
                 (unsigned long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL),
                 s_mqtt_outbox_size,
                 (unsigned long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT),
                 (unsigned long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL | MALLOC_CAP_DMA),
                 (unsigned long)heap_caps_get_largest_free_block(MALLOC_CAP_INTERNAL | MALLOC_CAP_8BIT));

#if CONFIG_HANNAH_TASK_STACK_REPORT
        int64_t uptime_s = esp_timer_get_time() / 1000000;
        if (uptime_s >= next_stack_report_s) {
            log_task_stacks();
            next_stack_report_s = uptime_s + 3600;
        }
#endif

        /* GOT_IP/MQTT_CONNECTED feuern nur einmal pro Verbindung, MQTT_DATA nur
         * bei eingehenden Befehlen — im ruhigen Idle-Betrieb kommt sonst über
         * lange Strecken kein einziges Lebenszeichen mehr rein. Der obige
         * Heartbeat schließt genau diese Lücke: Proxy/Core bestätigen jeden
         * Heartbeat mit "heartbeat_ack" (siehe udp_task-Handler oben), was
         * net_activity_mark() auslöst — eine echte, serverbestätigte
         * Zustellung statt nur eines lokalen Treiberzustands. (Vorher wurde
         * hier zusätzlich esp_wifi_sta_get_ap_info() geprüft — verworfen,
         * weil das nur den WiFi-Treiberzustand abfragt und im "Zombie"-Fall
         * genau dann fälschlich "verbunden" meldet, wenn es nicht stimmt.) */

        /* Netzwerk-Watchdog: greift aktiv ein, falls seit dem letzten
         * bestätigten Lebenszeichen zu viel Zeit vergangen ist — deckt den
         * "Zombie"-WLAN-Fall ab, bei dem WIFI_EVENT_STA_DISCONNECTED nie
         * feuert und die reaktive Reconnect-Logik in on_wifi_event() daher
         * untätig bleibt. Im AP-Setup-Modus bewusst inaktiv (kein reguläres
         * STA-Netz erwartet). */
        /* Fällt Core/Proxy aus, kommt kein heartbeat_ack mehr und im Idle auch keine
         * MQTT-Daten — das Netz ist dann aber in Ordnung, ein Neustart hilft nicht
         * und schickt jeden Satelliten alle ~4 Minuten in eine Neustart-Schleife,
         * solange Core fehlt (#517). Eine stehende MQTT-Verbindung ist selbst ein
         * Lebenszeichen: esp-mqtt bestätigt sie per Keepalive und meldet sonst
         * MQTT_EVENT_DISCONNECTED. Im "Zombie"-WLAN-Fall bricht die Verbindung
         * deshalb weg, das Flag fällt, und der Watchdog greift nach dem Timeout
         * wie bisher. */
        if (s_mqtt_connected) net_activity_mark();

        if (!s_ap_mode && s_last_net_activity_ms > 0) {
            int64_t elapsed_ms = esp_timer_get_time() / 1000 - s_last_net_activity_ms;
            if (elapsed_ms > (int64_t)CONFIG_HANNAH_NET_WATCHDOG_TIMEOUT_S * 1000) {
                ESP_LOGE(TAG, "Netzwerk-Watchdog: %lld s ohne Lebenszeichen — Neustart.",
                         elapsed_ms / 1000);
                /* Erst vom TWDT abmelden — sonst kann der ordentliche Shutdown
                 * (WiFi/MQTT stoppen, Log-Flush in hannah_webserver via
                 * esp_register_shutdown_handler()) selbst den Task-Watchdog
                 * auslösen und landet als harter Panic-Reset statt eines
                 * sauberen esp_restart(), der den Shutdown-Handler-Chain
                 * überspringt (persist_log_to_flash() liefe dann nie durch). */
                esp_task_wdt_delete(NULL);
                esp_restart();
            }
        }

        /* Heap-Watchdog (#184, Follow-up zu #150/#161): der Netzwerk-Watchdog
         * oben deckt nur Netzwerk-Liveness ab — genau die blieb in allen drei
         * bisherigen Vorfällen intakt, während ressourcenlastige Pfade
         * (Webserver, TLS/OTA, zuletzt auch MQTT-Befehlsverarbeitung, siehe
         * #184) bereits an einem erschöpften internen Heap scheiterten.
         * Reagiert direkt auf das interne (MALLOC_CAP_INTERNAL) Freiheap,
         * bevor der Satellit komplett unerreichbar wird — über denselben
         * geordneten Neustart-Pfad wie oben, damit anders als beim
         * EN-Pin-Hard-Reset in #184 der Log-Trail (persist_log_to_flash())
         * diesmal erhalten bleibt. Reine Diagnose-/Rejuvenation-Maßnahme,
         * kein Fix der eigentlichen Fragmentierungsursache. */
        if (CONFIG_HANNAH_HEAP_WATCHDOG_THRESHOLD_BYTES > 0) {
            size_t free_internal = heap_caps_get_free_size(MALLOC_CAP_INTERNAL);
            if (free_internal < CONFIG_HANNAH_HEAP_WATCHDOG_THRESHOLD_BYTES) {
                ESP_LOGE(TAG, "Heap-Watchdog: %lu Byte internes Freiheap < Schwellwert %d — Neustart.",
                         (unsigned long)free_internal, CONFIG_HANNAH_HEAP_WATCHDOG_THRESHOLD_BYTES);
                hannah_net_mark_restart_source("heap");
                esp_task_wdt_delete(NULL);
                esp_restart();
            }
        }
    }
}

/* ── MQTT ────────────────────────────────────────────────────────────────── */

static void on_mqtt_event(void *handler_arg, esp_event_base_t base,
                          int32_t event_id, void *event_data)
{
    esp_mqtt_event_handle_t event = (esp_mqtt_event_handle_t)event_data;

    /* Läuft im MQTT-Task, der den API-Lock (rekursiv) schon hält — der Aufruf
     * blockiert hier nie. Gelesen wird der Wert im heartbeat_task(). */
    s_mqtt_outbox_size = esp_mqtt_client_get_outbox_size(s_mqtt_client);

    switch (event_id) {
    case MQTT_EVENT_CONNECTED: {
        ESP_LOGI(TAG, "MQTT verbunden.");
        s_mqtt_connected = true;
        net_activity_mark();
        esp_ota_mark_app_valid_cancel_rollback();
        esp_mqtt_client_subscribe(s_mqtt_client, "hannah/server", 0);
        esp_mqtt_client_subscribe(s_mqtt_client, "hannah/syslog", 0);
        char topic[128];
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/mute/set",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/volume/set",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/music_volume/set",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/led_brightness/set",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/led_pin_test/set",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/ota/ok",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/ble/watchlist",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/assets/relevant",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/sampling",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/ptt",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/play_asset",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/listen",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/notifications_pending",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/restart",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        snprintf(topic, sizeof(topic), "hannah/satellite/%s/timer",
                 hannah_config_get()->device_id);
        esp_mqtt_client_subscribe(s_mqtt_client, topic, 0);
        break;
    }

    case MQTT_EVENT_DISCONNECTED:
        ESP_LOGW(TAG, "MQTT getrennt.");
        s_mqtt_connected = false;
        break;

    case MQTT_EVENT_DATA: {
        net_activity_mark();
        char topic[128] = {0};
        int  tlen = event->topic_len < (int)sizeof(topic) - 1
                    ? event->topic_len : (int)sizeof(topic) - 1;
        memcpy(topic, event->topic, tlen);

        char data[256] = {0};
        int  dlen = event->data_len < (int)sizeof(data) - 1
                    ? event->data_len : (int)sizeof(data) - 1;
        memcpy(data, event->data, dlen);

        if (strcmp(topic, "hannah/server") == 0) {
            char host[64] = {0};
            int  port     = 0;
            cJSON *root = cJSON_ParseWithLength(data, dlen);
            if (root) {
                const cJSON *jh = cJSON_GetObjectItemCaseSensitive(root, "host");
                const cJSON *jp = cJSON_GetObjectItemCaseSensitive(root, "port");
                if (cJSON_IsString(jh) && cJSON_IsNumber(jp)) {
                    strncpy(host, jh->valuestring, sizeof(host) - 1);
                    port = (int)jp->valuedouble;
                }
                cJSON_Delete(root);
            }
            if (port == 0) sscanf(data, "%63[^:]:%d", host, &port);
            if (host[0] && port > 0) {
                if (strcmp(host, s_proxy_host) == 0 && port == s_proxy_port && s_proxy_ready) {
                    ESP_LOGD(TAG, "Proxy %s:%d unverändert.", host, port);
                } else {
                    strncpy(s_proxy_host, host, sizeof(s_proxy_host) - 1);
                    s_proxy_port = port;
                    udp_connect(host, port);
                }
            }
        } else if (strcmp(topic, "hannah/syslog") == 0) {
            /* Retained, Core-gepflegt (#418): {"host": "...", "port": 5514}, "" und 0 = kein Ziel.
             * Cache-and-replay wie notifications_pending. */
            cJSON *sroot = cJSON_ParseWithLength(data, dlen);
            if (!sroot) {
                ESP_LOGW(TAG, "hannah/syslog: kein gültiges JSON, ignoriert.");
            } else {
                char host[sizeof(s_syslog_target_cache_host)] = {0};
                int  port = 0;
                const cJSON *jh = cJSON_GetObjectItemCaseSensitive(sroot, "host");
                const cJSON *jp = cJSON_GetObjectItemCaseSensitive(sroot, "port");
                if (cJSON_IsString(jh) && jh->valuestring) strncpy(host, jh->valuestring, sizeof(host) - 1);
                if (cJSON_IsNumber(jp)) port = (int)jp->valuedouble;
                cJSON_Delete(sroot);
                if (port < 0 || port > 65535) port = 0;
                if (s_syslog_target_cb) {
                    s_syslog_target_cb(host, (uint16_t)port);
                } else {
                    memcpy(s_syslog_target_cache_host, host, sizeof(host));
                    s_syslog_target_cache_port  = (uint16_t)port;
                    s_syslog_target_cache_valid = true;
                }
            }

        } else if (strstr(topic, "/mute/set")) {
            bool muted = (data[0] == '1') || (strncmp(data, "true", 4) == 0);
            hannah_net_set_mute(muted);

        } else if (strstr(topic, "/notifications_pending")) {
            /* Retained, Core-gepflegt (#234) — Cache-and-replay wie assets/relevant,
             * falls der Callback erst nach hannah_net_init() registriert wird. */
            bool pending = (data[0] == '1') || (strncmp(data, "true", 4) == 0);
            if (s_notifications_pending_cb) {
                s_notifications_pending_cb(pending);
            } else {
                s_notifications_pending_cache = pending;
                s_notifications_pending_cache_valid = true;
            }

        } else if (strstr(topic, "/timer")) {
            /* #599 — nicht retained, Core wiederholt: kein Cache nötig */
            cJSON *troot = cJSON_ParseWithLength(data, dlen);
            if (troot) {
                const cJSON *jr = cJSON_GetObjectItemCaseSensitive(troot, "remaining_s");
                const cJSON *jw = cJSON_GetObjectItemCaseSensitive(troot, "window_s");
                if (cJSON_IsNumber(jr) && cJSON_IsNumber(jw) && s_timer_cb
                    && jr->valuedouble >= 0 && jw->valuedouble >= 0) {
                    s_timer_cb((uint32_t)jr->valuedouble, (uint32_t)jw->valuedouble);
                }
                cJSON_Delete(troot);
            }

        } else if (strstr(topic, "/led_pin_test/set")) {
            /* Diagnose der LED-Datenleitung, hannah_led.c. Schwach gebunden, damit hannah_net
             * nicht von hannah_led abhaengt. */
            if (hannah_led_pin_test) hannah_led_pin_test(data);

        } else if (strstr(topic, "/led_brightness/set")) {
            /* Refs #452 — strtol statt atoi: ein ungültiger Payload darf den Ring nicht auf 0 schalten */
            char *end = NULL;
            long  pct = strtol(data, &end, 10);
            if (end == data) {
                ESP_LOGW(TAG, "led_brightness/set: ungültiger Wert '%s', ignoriert.", data);
            } else {
                if (pct < 0)   pct = 0;
                if (pct > 100) pct = 100;
                if (s_led_brightness_cb) {
                    s_led_brightness_cb((int)pct);
                } else {
                    /* Das retained set kommt gleich nach dem MQTT-Connect, der Callback wird in
                     * main.c aber erst nach hannah_net_init() registriert — Cache-and-replay
                     * wie bei notifications_pending (#453). */
                    s_led_brightness_cache = (int)pct;
                    s_led_brightness_cache_valid = true;
                }
            }

        } else if (strstr(topic, "/music_volume/set")) {
            /* Refs #532 — strtol statt atoi (wie led_brightness): ein leerer Wert, den ein Broker
             * beim Verbinden abspielt, darf die Lautstärke nicht auf 0 setzen. */
            char *end = NULL;
            long  vol = strtol(data, &end, 10);
            if (end == data) {
                ESP_LOGW(TAG, "music_volume/set: ungültiger Wert '%s', ignoriert.", data);
            } else {
                if (vol < 0)   vol = 0;
                if (vol > 100) vol = 100;
                if (s_music_volume_cb) s_music_volume_cb((int)vol);
            }

        } else if (strstr(topic, "/volume/set")) {
            /* Refs #532 — wie music_volume/set */
            char *end = NULL;
            long  vol = strtol(data, &end, 10);
            if (end == data) {
                ESP_LOGW(TAG, "volume/set: ungültiger Wert '%s', ignoriert.", data);
            } else {
                if (vol < 0)   vol = 0;
                if (vol > 100) vol = 100;
                if (s_volume_cb) s_volume_cb((int)vol);
            }

        } else {
            char ota_ok_topic[128];
            snprintf(ota_ok_topic, sizeof(ota_ok_topic), "hannah/satellite/%s/ota/ok",
                     hannah_config_get()->device_id);
            if (strcmp(topic, ota_ok_topic) == 0) {
                ESP_LOGI(TAG, "OTA-ok empfangen.");
                if (s_ota_ok_cb) s_ota_ok_cb();
            } else {
                char ble_topic[128];
                snprintf(ble_topic, sizeof(ble_topic), "hannah/satellite/%s/ble/watchlist",
                         hannah_config_get()->device_id);
                if (strcmp(topic, ble_topic) == 0) {
                    if (s_ble_watchlist_cb) {
                        s_ble_watchlist_cb(event->data, event->data_len);
                    } else {
                        int len = event->data_len < (int)sizeof(s_ble_watchlist_cache)
                                  ? event->data_len : (int)sizeof(s_ble_watchlist_cache);
                        memcpy(s_ble_watchlist_cache, event->data, len);
                        s_ble_watchlist_cache_len = len;
                        ESP_LOGD(TAG, "BLE-Watchlist zwischengespeichert (%d Bytes).", len);
                    }
                } else {
                    char asset_relevant_topic[128];
                    snprintf(asset_relevant_topic, sizeof(asset_relevant_topic),
                             "hannah/satellite/%s/assets/relevant",
                             hannah_config_get()->device_id);
                    if (strcmp(topic, asset_relevant_topic) == 0) {
                        if (s_asset_relevant_cb) {
                            s_asset_relevant_cb(event->data, event->data_len);
                        } else {
                            int len = event->data_len < (int)sizeof(s_asset_relevant_cache)
                                      ? event->data_len : (int)sizeof(s_asset_relevant_cache);
                            memcpy(s_asset_relevant_cache, event->data, len);
                            s_asset_relevant_cache_len = len;
                            ESP_LOGD(TAG, "Asset-Relevanzliste zwischengespeichert (%d Bytes).", len);
                        }
                    } else {
                        char sampling_topic[128];
                        snprintf(sampling_topic, sizeof(sampling_topic),
                                 "hannah/satellite/%s/sampling",
                                 hannah_config_get()->device_id);
                        /* Refs #532 — ein leerer Payload hat keine Aussage (event->data ist dann
                         * NULL, der strstr-Fallback unten stürzte darauf ab): ignorieren. */
                        if (strcmp(topic, sampling_topic) == 0 && s_sampling_cb && dlen > 0) {
                            /* Payload: {"enabled":true,"type":"noise"|"hey_hannah"} */
                            bool enabled = false;
                            char sample_type[32] = "noise";
                            cJSON *sroot = cJSON_ParseWithLength(event->data, event->data_len);
                            if (sroot) {
                                const cJSON *jen = cJSON_GetObjectItemCaseSensitive(sroot, "enabled");
                                const cJSON *jty = cJSON_GetObjectItemCaseSensitive(sroot, "type");
                                if (cJSON_IsBool(jen))   enabled = cJSON_IsTrue(jen);
                                if (cJSON_IsString(jty)) strncpy(sample_type, jty->valuestring, sizeof(sample_type) - 1);
                                cJSON_Delete(sroot);
                            } else {
                                /* data ist die NUL-terminierte Kopie von oben, event->data ist es nicht */
                                enabled = (strstr(data, "\"enabled\":true") != NULL ||
                                           strstr(data, "\"enabled\": true") != NULL);
                            }
                            ESP_LOGI(TAG, "Sampling-Modus: %s (type=%s)", enabled ? "an" : "aus", sample_type);
                            s_sampling_cb(enabled, sample_type);
                        } else {
                            char ptt_topic[128];
                            snprintf(ptt_topic, sizeof(ptt_topic),
                                     "hannah/satellite/%s/ptt",
                                     hannah_config_get()->device_id);
                            if (strcmp(topic, ptt_topic) == 0 && s_virtual_ptt_cb) {
                                bool active = (strncmp(data, "true", 4) == 0 || data[0] == '1');
                                ESP_LOGI(TAG, "Virtual PTT: %s", active ? "AN" : "AUS");
                                s_virtual_ptt_cb(active);
                            } else {
                                char play_asset_topic[128];
                                snprintf(play_asset_topic, sizeof(play_asset_topic),
                                         "hannah/satellite/%s/play_asset",
                                         hannah_config_get()->device_id);
                                if (strcmp(topic, play_asset_topic) == 0 && s_play_asset_cb) {
                                    char asset_id[64] = {0};
                                    cJSON *proot = cJSON_ParseWithLength(event->data, event->data_len);
                                    if (proot) {
                                        const cJSON *jid = cJSON_GetObjectItemCaseSensitive(proot, "asset_id");
                                        if (cJSON_IsString(jid))
                                            strncpy(asset_id, jid->valuestring, sizeof(asset_id) - 1);
                                        cJSON_Delete(proot);
                                    }
                                    if (asset_id[0]) {
                                        ESP_LOGI(TAG, "PlayAsset: %s", asset_id);
                                        s_play_asset_cb(asset_id);
                                    }
                                } else {
                                    char listen_topic[128];
                                    snprintf(listen_topic, sizeof(listen_topic),
                                             "hannah/satellite/%s/listen",
                                             hannah_config_get()->device_id);
                                    if (strcmp(topic, listen_topic) == 0) {
                                        /* Refs #532 — Core sendet listen und restart nie mit Retain. Eine
                                         * retained Nachricht ist ein alter Wert, den ein Broker beim
                                         * Verbinden abspielt (ioBroker.mqtt): nicht ausführen. */
                                        if (event->retain) {
                                            ESP_LOGW(TAG, "listen: retained Nachricht ignoriert (alter Wert).");
                                        } else {
                                            ESP_LOGI(TAG, "start_listening via MQTT.");
                                            if (s_start_listening_cb) s_start_listening_cb();
                                        }
                                    } else {
                                        char restart_topic[128];
                                        snprintf(restart_topic, sizeof(restart_topic),
                                                 "hannah/satellite/%s/restart",
                                                 hannah_config_get()->device_id);
                                        if (strcmp(topic, restart_topic) == 0 && event->retain) {
                                            /* Refs #532 — wie listen: ein retained restart ist ein alter Wert und
                                             * löste beim Verbinden eine Neustartschleife aus. */
                                            ESP_LOGW(TAG, "restart: retained Nachricht ignoriert (alter Wert).");
                                        } else if (strcmp(topic, restart_topic) == 0) {
                                            /* Geordneter Neustart auf Zuruf (#161) — Diagnose-/
                                             * Rejuvenation-Werkzeug für den Ressourcenerschöpfungs-
                                             * Verdacht aus #150: läuft über denselben Pfad wie der
                                             * Netzwerk-Watchdog oben (erst TWDT abmelden, dann
                                             * esp_restart()), damit der Shutdown-Handler-Chain
                                             * (persist_log_to_flash() in hannah_webserver) durchläuft
                                             * statt in einen harten Panic-Reset zu laufen. */
                                            ESP_LOGW(TAG, "Remote-Neustart via MQTT angefordert.");
                                            hannah_net_mark_restart_source("remote");
                                            esp_task_wdt_delete(NULL);
                                            esp_restart();
                                        }
                                    }
                                }
                            }
                        }
                    }
                }
            }
        }
        break;
    }

    case MQTT_EVENT_ERROR:
        ESP_LOGW(TAG, "MQTT-Fehler.");
        break;

    default: break;
    }
}

static void mqtt_init(void)
{
    /* IP_EVENT_STA_GOT_IP feuert bei jeder (Re-)Assoziation und jedem DHCP-Bind,
     * nicht einmal pro Boot. Ein Aufruf pro Ereignis legte bisher jedes Mal einen
     * neuen Client an und ließ den vorherigen verwaist (Task, Puffer, Socket) im
     * internen DRAM zurück (#421, Ursache der Heap-Watchdog-Neustarts aus #266).
     * Es gibt deshalb genau einen Client: esp-mqtt verbindet über
     * reconnect_timeout_ms selbst neu, nur ein gestoppter Client (AP-Modus)
     * wird wieder gestartet. */
    if (s_mqtt_client) {
        if (s_mqtt_stopped) {
            s_mqtt_stopped = false;
            esp_mqtt_client_start(s_mqtt_client);
            ESP_LOGI(TAG, "MQTT-Client wieder gestartet.");
        } else {
            ESP_LOGI(TAG, "IP erneut bezogen — MQTT-Client läuft bereits, kein Neuaufbau (intern frei %lu Byte).",
                     (unsigned long)heap_caps_get_free_size(MALLOC_CAP_INTERNAL));
        }
        return;
    }

    const hannah_config_t *cfg = hannah_config_get();
    char broker_uri[128];
    snprintf(broker_uri, sizeof(broker_uri),
             "mqtt://%s:%d", cfg->mqtt_broker, cfg->mqtt_port);

    char client_id[72];
    snprintf(client_id, sizeof(client_id), "%s-%04lx",
             cfg->device_id, esp_random() & 0xFFFF);

    esp_mqtt_client_config_t mc = {
        .broker.address.uri                  = broker_uri,
        .credentials.username                = cfg->mqtt_user,
        .credentials.authentication.password = cfg->mqtt_pass,
        .credentials.client_id               = client_id,
        .network.reconnect_timeout_ms        = 5000,
    };

    s_mqtt_client = esp_mqtt_client_init(&mc);
    esp_mqtt_client_register_event(s_mqtt_client, ESP_EVENT_ANY_ID,
                                   on_mqtt_event, NULL);
    esp_mqtt_client_start(s_mqtt_client);
    ESP_LOGI(TAG, "MQTT → %s (id=%s)", broker_uri, client_id);
}

/* ── WiFi ────────────────────────────────────────────────────────────────── */

static void wifi_start_ap(void);

/* Periodischer Versuch, das Original-Netz aus dem AP-Setup-Modus heraus
 * wiederzufinden — läuft parallel zum AP weiter (APSTA), damit eine laufende
 * Konfiguration über das Captive Portal nicht durch einen verschwindenden AP
 * unterbrochen wird. Bei Erfolg übernimmt IP_EVENT_STA_GOT_IP den Cutover. */
static void ap_recovery_retry_cb(TimerHandle_t t)
{
    if (!s_ap_mode) { xTimerStop(t, 0); return; }
    ESP_LOGI(TAG, "AP-Modus: Versuche Original-Netz wiederzufinden...");
    esp_wifi_connect();
}

/* True wenn aktuell jemand mit dem Setup-AP verbunden ist — verhindert, dass
 * der AP mitten in einer laufenden Konfiguration verschwindet. */
static bool ap_has_clients(void)
{
    wifi_sta_list_t sta_list;
    if (esp_wifi_ap_get_sta_list(&sta_list) != ESP_OK) return false;
    return sta_list.num > 0;
}

static void ap_exit_setup_mode(void)
{
    ESP_LOGW(TAG, "AP-Modus: kein Client mehr verbunden — verlasse Setup-Modus.");
    s_ap_pending_exit = false;
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
}

/* Task zum Wechsel in den AP-Modus (nicht direkt aus Event-Handler aufrufen). */
static void ap_switch_task(void *arg)
{
    if (s_mqtt_client && !s_mqtt_stopped) {
        /* Nur stoppen und das Handle behalten (#421): mqtt_init() startet
         * denselben Client nach dem AP-Modus wieder, statt einen neuen
         * anzulegen und den gestoppten zu verwaisen. */
        esp_mqtt_client_stop(s_mqtt_client);
        s_mqtt_stopped = true;
        s_mqtt_connected = false;
    }
    if (s_udp_sock >= 0) { close(s_udp_sock); s_udp_sock = -1; }
    s_proxy_ready = false;

    esp_wifi_stop();
    wifi_start_ap();
    vTaskDelete(NULL);
}

/* Kurztext zum Trennungsgrund der STA (#530). Ohne den Grund sehen ein falsches Passwort, ein
 * abgelehnter Sicherheitsmodus und ein Kanalproblem im Log gleich aus. Nur die Gründe, die bei
 * einer Einrichtung in der Praxis vorkommen, der Rest bleibt eine Zahl (Liste: WIFI_REASON_* in
 * esp_wifi_types_generic.h). */
static const char *wifi_reason_text(uint8_t reason)
{
    switch (reason) {
    case WIFI_REASON_AUTH_EXPIRE:
    case WIFI_REASON_AUTH_FAIL:
    case WIFI_REASON_4WAY_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_HANDSHAKE_TIMEOUT:
    case WIFI_REASON_MIC_FAILURE:
        return "Anmeldung abgelehnt (meist falsches Passwort)";
    case WIFI_REASON_NO_AP_FOUND:
        return "SSID nicht gefunden";
    case WIFI_REASON_NO_AP_FOUND_W_COMPATIBLE_SECURITY:
    case WIFI_REASON_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD:
        return "kein Netz mit passendem Sicherheitsmodus";
    case WIFI_REASON_NO_AP_FOUND_IN_RSSI_THRESHOLD:
        return "Signal zu schwach";
    case WIFI_REASON_ASSOC_FAIL:
    case WIFI_REASON_CONNECTION_FAIL:
        return "Verbindungsaufbau gescheitert";
    case WIFI_REASON_BEACON_TIMEOUT:
        return "Router antwortet nicht mehr";
    case WIFI_REASON_AUTH_LEAVE:
    case WIFI_REASON_ASSOC_LEAVE:
        return "Router hat die Verbindung beendet";
    default:
        return "anderer Grund";
    }
}

static void on_wifi_event(void *arg, esp_event_base_t base,
                          int32_t event_id, void *event_data)
{
    if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_START) {
        esp_wifi_connect();

    } else if (base == WIFI_EVENT && event_id == WIFI_EVENT_STA_DISCONNECTED) {
        if (s_ap_mode) return;   /* AP-Modus aktiv oder Wechsel läuft — ignorieren */

        const wifi_event_sta_disconnected_t *dis = (const wifi_event_sta_disconnected_t *)event_data;
        uint8_t reason = dis ? dis->reason : 0;
        if (s_wifi_retry < CONFIG_HANNAH_WIFI_MAX_RETRY) {
            s_wifi_retry++;
            ESP_LOGW(TAG, "WiFi getrennt — Versuch %d/%d, Grund %u (%s)",
                     s_wifi_retry, CONFIG_HANNAH_WIFI_MAX_RETRY,
                     (unsigned)reason, wifi_reason_text(reason));
            esp_wifi_connect();
        } else {
            ESP_LOGE(TAG, "WiFi: maximale Versuche, letzter Grund %u (%s) — starte AP-Modus.",
                     (unsigned)reason, wifi_reason_text(reason));
            s_ap_mode = true;
            xTaskCreate(ap_switch_task, "ap_switch", 4096, NULL, 5, NULL);
        }
        xEventGroupSetBits(s_wifi_event_group, WIFI_FAIL_BIT);

    } else if (base == WIFI_EVENT && event_id == WIFI_EVENT_AP_STADISCONNECTED) {
        if (s_ap_pending_exit && !ap_has_clients()) ap_exit_setup_mode();

    } else if (base == IP_EVENT && event_id == IP_EVENT_STA_GOT_IP) {
        ip_event_got_ip_t *ev = (ip_event_got_ip_t *)event_data;
        ESP_LOGI(TAG, "IP: " IPSTR, IP2STR(&ev->ip_info.ip));
        s_wifi_retry = 0;
        net_activity_mark();
        if (s_ap_mode) {
            /* Recovery aus dem AP-Setup-Modus: Original-Netz wieder da. AP-Rolle
             * nur sofort abwerfen, wenn niemand mehr am Captive Portal hängt —
             * sonst würde eine laufende Konfiguration (z.B. neuer PSK für einen
             * Netz-Umzug) durch den verschwindenden AP unterbrochen. */
            ESP_LOGW(TAG, "AP-Modus: Original-Netz wiedergefunden.");
            if (s_ap_recovery_retry) xTimerStop(s_ap_recovery_retry, 0);
            s_ap_mode = false;
            if (ap_has_clients()) {
                ESP_LOGW(TAG, "AP-Modus: Client verbunden — AP bleibt bestehen bis Verbindung endet.");
                s_ap_pending_exit = true;
            } else {
                ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
            }
        }
        xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);
        mqtt_init();
        if (s_sntp_retry) xTimerStart(s_sntp_retry, 0);
    }
}

static void wifi_driver_init(void)
{
    s_wifi_event_group = xEventGroupCreate();

    ESP_ERROR_CHECK(esp_netif_init());
    ESP_ERROR_CHECK(esp_event_loop_create_default());

    s_sta_netif = esp_netif_create_default_wifi_sta();
    s_ap_netif  = esp_netif_create_default_wifi_ap();

    wifi_init_config_t init_cfg = WIFI_INIT_CONFIG_DEFAULT();
    ESP_ERROR_CHECK(esp_wifi_init(&init_cfg));

    /* Ländercode setzen (#530): ohne gilt der IDF-Standard mit den Kanälen 1 bis 11, ein Router
     * auf Kanal 12/13 (in Deutschland erlaubt) bliebe unsichtbar. Fest (false), damit ein
     * abweichender Ländercode im Beacon des Routers den Wert nicht überschreibt. Ein Fehler hier
     * ist nicht fatal: der Treiber läuft dann mit dem Standard weiter. */
    esp_err_t cc_err = esp_wifi_set_country_code(CONFIG_HANNAH_WIFI_COUNTRY, false);
    if (cc_err != ESP_OK) {
        ESP_LOGW(TAG, "WiFi-Ländercode '%s' nicht gesetzt: %s",
                 CONFIG_HANNAH_WIFI_COUNTRY, esp_err_to_name(cc_err));
    }

    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        WIFI_EVENT, ESP_EVENT_ANY_ID, on_wifi_event, NULL, NULL));
    ESP_ERROR_CHECK(esp_event_handler_instance_register(
        IP_EVENT, IP_EVENT_STA_GOT_IP, on_wifi_event, NULL, NULL));
}

static void wifi_start_sta(void)
{
    const hannah_config_t *cfg = hannah_config_get();
    /* Alle Kanäle scannen und den AP mit dem besten Signal nehmen (#293, #420). Der
     * ESP-IDF-Standard WIFI_FAST_SCAN nimmt den ersten AP der SSID, den er findet, auch einen
     * weit entfernten — und ein laufendes Roaming gibt es nicht, der Satellit bliebe dort.
     * Gilt für jedes spätere esp_wifi_connect() (Wiederverbinden, AP-Recovery) mit, die
     * Config wird nur hier gesetzt. */
    wifi_config_t wifi_cfg = {
        .sta = {
            .threshold.authmode = WIFI_AUTH_WPA2_PSK,
            .scan_method        = WIFI_ALL_CHANNEL_SCAN,
            .sort_method        = WIFI_CONNECT_AP_BY_SIGNAL,
        },
    };
    strncpy((char *)wifi_cfg.sta.ssid,     cfg->wifi_ssid, sizeof(wifi_cfg.sta.ssid)     - 1);
    strncpy((char *)wifi_cfg.sta.password, cfg->wifi_pass, sizeof(wifi_cfg.sta.password) - 1);

    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_STA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_STA, &wifi_cfg));
    ESP_ERROR_CHECK(esp_wifi_start());
    ESP_LOGI(TAG, "WiFi STA → SSID: %s", cfg->wifi_ssid);
}

static void wifi_start_ap(void)
{
    uint8_t mac[6];
    esp_wifi_get_mac(WIFI_IF_STA, mac);

    wifi_config_t ap_cfg = {
        .ap = {
            .max_connection = 3,
            .authmode       = WIFI_AUTH_OPEN,
        },
    };
    snprintf((char *)ap_cfg.ap.ssid, sizeof(ap_cfg.ap.ssid),
             "Hannah-Setup-%02x%02x", mac[4], mac[5]);
    ap_cfg.ap.ssid_len = strlen((char *)ap_cfg.ap.ssid);

    /* APSTA statt AP — ermöglicht WiFi-Scan im Setup-Modus */
    ESP_ERROR_CHECK(esp_wifi_set_mode(WIFI_MODE_APSTA));
    ESP_ERROR_CHECK(esp_wifi_set_config(WIFI_IF_AP, &ap_cfg));
    ESP_ERROR_CHECK(esp_wifi_start());

    /* AP hat statische IP 192.168.4.1 — kein GOT_IP-Event, daher hier setzen */
    s_ap_mode = true;
    xEventGroupSetBits(s_wifi_event_group, WIFI_CONNECTED_BIT);

    ESP_LOGW(TAG, "AP-Modus: SSID=%s  IP=192.168.4.1", (char *)ap_cfg.ap.ssid);
    ESP_LOGW(TAG, "Webinterface: http://192.168.4.1/");

    /* Nur retrien wenn überhaupt ein Original-Netz bekannt ist — bei
     * Erstinbetriebnahme ohne Credentials wäre das sinnlos. */
    if (hannah_config_has_wifi()) {
        if (!s_ap_recovery_retry) {
            s_ap_recovery_retry = xTimerCreate(
                "ap_recovery", pdMS_TO_TICKS(AP_RECOVERY_INTERVAL_MS),
                pdTRUE, NULL, ap_recovery_retry_cb);
        }
        if (s_ap_recovery_retry) xTimerStart(s_ap_recovery_retry, 0);
    }
}

/* ── Öffentliche API ─────────────────────────────────────────────────────── */

void hannah_net_set_status_callback(hannah_net_status_cb_t cb)      { s_status_cb   = cb; }
void hannah_net_set_tts_callback(hannah_net_tts_cb_t cb)            { s_tts_cb      = cb; }
void hannah_net_set_tts_end_callback(hannah_net_tts_end_cb_t cb)    { s_tts_end_cb  = cb; }
void hannah_net_set_playback_callback(hannah_net_playback_cb_t cb)  { s_playback_cb = cb; }

/* ── SNTP ────────────────────────────────────────────────────────────────── */

static void sntp_sync_cb(struct timeval *tv)
{
    if (s_net_events) xEventGroupSetBits(s_net_events, NET_SNTP_SYNCED_BIT);
    if (s_sntp_retry)  xTimerStop(s_sntp_retry, 0);
    time_t now = tv->tv_sec;
    ESP_LOGI(TAG, "SNTP sync OK: %s", ctime(&now));
}

static void sntp_retry_cb(TimerHandle_t t)
{
    if (s_net_events && (xEventGroupGetBits(s_net_events) & NET_SNTP_SYNCED_BIT)) {
        xTimerStop(t, 0);
        return;
    }
    ESP_LOGW(TAG, "SNTP: Wiederhole Sync-Versuch...");
    esp_sntp_restart();
}

static void *mbedtls_spiram_calloc(size_t n, size_t size)
{
    return heap_caps_calloc(n, size, MALLOC_CAP_SPIRAM | MALLOC_CAP_8BIT);
}

/* Refs #86 Punkt 2 — hilft nachträglich zu verifizieren, ob ein Reset durch den
 * Netzwerk-Watchdog tatsächlich greift statt an einem Brownout/Panic zu liegen.
 * Nur für "harte" Reset-Gründe relevant — die bewussten esp_restart()-Aufrufer
 * (Watchdog/remote/OTA/heap, dazu die Neustarts des Webservers: Einstellungen, Upload,
 * POST /nvs) liefern hier alle denselben Wert (ESP_RST_SW), siehe diag_init() unten für
 * die eigentliche Unterscheidung. Wer bewusst neu startet, muss vorher
 * hannah_net_mark_restart_source() rufen — der Reset ohne Marker gilt als Watchdog. */
static const char *reset_reason_str(esp_reset_reason_t r)
{
    switch (r) {
    case ESP_RST_POWERON:   return "Power-On";
    case ESP_RST_EXT:       return "Externer Reset";
    case ESP_RST_SW:        return "Software (esp_restart)";
    case ESP_RST_PANIC:     return "Panic";
    case ESP_RST_INT_WDT:   return "Interrupt-Watchdog";
    case ESP_RST_TASK_WDT:  return "Task-Watchdog";
    case ESP_RST_WDT:       return "Sonstiger Watchdog";
    case ESP_RST_DEEPSLEEP: return "Deep-Sleep-Wakeup";
    case ESP_RST_BROWNOUT:  return "Brownout";
    case ESP_RST_SDIO:      return "SDIO";
    default:                return "Unbekannt";
    }
}

/* Liest+inkrementiert den persistenten Neustart-Zähler und den vor dem letzten
 * bewussten esp_restart() gesetzten Marker (falls vorhanden, dann konsumiert/
 * zurückgesetzt) — leitet daraus s_restart_reason ab (#165). Reihenfolge im Boot
 * unkritisch, da hier bewusst nicht geloggt wird (siehe main.c-Kommentar zum
 * Log-Ringpuffer, der erst nach hannah_webserver_start() nutzbar ist). */
static void diag_init(void)
{
    esp_reset_reason_t reason = esp_reset_reason();

    nvs_handle_t h;
    if (nvs_open(DIAG_NVS_NAMESPACE, NVS_READWRITE, &h) == ESP_OK) {
        uint32_t count = 0;
        nvs_get_u32(h, DIAG_NVS_KEY_COUNT, &count);
        count++;
        nvs_set_u32(h, DIAG_NVS_KEY_COUNT, count);
        s_restart_count = count;

        char marker[16] = {0};
        size_t len = sizeof(marker);
        nvs_get_str(h, DIAG_NVS_KEY_SRC, marker, &len);
        nvs_set_str(h, DIAG_NVS_KEY_SRC, "");  /* konsumiert — für den nächsten Boot zurückgesetzt */
        nvs_commit(h);
        nvs_close(h);

        if (marker[0] != '\0') {
            strncpy(s_restart_reason, marker, sizeof(s_restart_reason) - 1);
        } else if (reason == ESP_RST_SW) {
            /* Kein Marker + Software-Reset → einzige verbleibende Aufrufstelle
             * ohne Marker ist der reaktive Netzwerk-Watchdog. */
            strncpy(s_restart_reason, "watchdog", sizeof(s_restart_reason) - 1);
        } else {
            strncpy(s_restart_reason, reset_reason_str(reason), sizeof(s_restart_reason) - 1);
        }
        s_restart_reason[sizeof(s_restart_reason) - 1] = '\0';
    }
}

const char *hannah_net_get_restart_reason(void) { return s_restart_reason; }
uint32_t    hannah_net_get_restart_count(void)  { return s_restart_count; }

void hannah_net_mark_restart_source(const char *source)
{
    nvs_handle_t h;
    if (nvs_open(DIAG_NVS_NAMESPACE, NVS_READWRITE, &h) != ESP_OK) return;
    nvs_set_str(h, DIAG_NVS_KEY_SRC, source);
    nvs_commit(h);
    nvs_close(h);
}

void hannah_net_init(void)
{
    diag_init();

    mbedtls_platform_set_calloc_free(mbedtls_spiram_calloc, free);
    wifi_driver_init();

    if (hannah_config_has_wifi()) {
        esp_sntp_config_t sntp_cfg = {
            .smooth_sync                = false,
            .server_from_dhcp           = true,
            .wait_for_sync              = false,
            .start                      = true,
            .renew_servers_after_new_IP = true,
            .ip_event_to_renew          = IP_EVENT_STA_GOT_IP,
            .index_of_first_server      = 1,
            .num_of_servers             = 1,
            .servers                    = { "pool.ntp.org" },
        };
        esp_netif_sntp_init(&sntp_cfg);
        s_sntp_started = true;
        s_net_events = xEventGroupCreate();
        esp_sntp_set_time_sync_notification_cb(sntp_sync_cb);
        s_sntp_retry = xTimerCreate("sntp_retry", pdMS_TO_TICKS(30000), pdTRUE, NULL, sntp_retry_cb);
        ESP_LOGI(TAG, "SNTP gestartet (DHCP-NTP bevorzugt, Fallback: pool.ntp.org, Retry: 30s).");
        wifi_start_sta();
    } else {
        ESP_LOGW(TAG, "Keine WiFi-Config — starte AP-Modus.");
        wifi_start_ap();
    }

    /* 4096 statt 8192 (#472): gemessen 1,2 KB belegt. */
    xTaskCreate(udp_receive_task, "udp_rx",   4096, NULL, 6, NULL);
    xTaskCreate(heartbeat_task,   "heartbeat", 4096, NULL, 3, NULL);
    ESP_LOGI(TAG, "hannah_net initialisiert.");
}

static void send_audio_raw(const uint8_t *pcm, size_t len)
{
    if (s_udp_sock < 0 || !s_proxy_ready) return;
    size_t offset = 0;
    while (offset < len) {
        size_t chunk = len - offset;
        if (chunk > 60000) chunk = 60000;
        uint8_t *pkt = malloc(1 + chunk);
        if (!pkt) return;
        pkt[0] = TYPE_AUDIO;
        memcpy(pkt + 1, pcm + offset, chunk);
        sendto(s_udp_sock, pkt, 1 + chunk, 0,
               (struct sockaddr *)&s_proxy_addr, sizeof(s_proxy_addr));
        free(pkt);
        offset += chunk;
    }
}

void hannah_net_send_audio(const uint8_t *pcm, size_t len)
{
    if (s_muted) return;
    send_audio_raw(pcm, len);
}

/* Wie hannah_net_send_audio, ignoriert aber Mute-Status (für Sampling-Mode). */
void hannah_net_send_audio_sampling(const uint8_t *pcm, size_t len)
{
    send_audio_raw(pcm, len);
}

void hannah_net_send_audio_end(void)
{
    char msg[96];
    snprintf(msg, sizeof(msg),
             "{\"type\":\"audio_end\",\"device\":\"%s\"}",
             hannah_config_get()->device_id);
    send_control(msg);
}

bool hannah_net_is_muted(void) { return s_muted; }

void hannah_net_set_hw_mute_callback(hannah_net_hw_mute_cb_t cb) { s_hw_mute_cb = cb; }

void hannah_net_set_mute(bool muted)
{
    if (muted == s_muted) return;
    s_muted = muted;
    if (s_hw_mute_cb) s_hw_mute_cb(muted);
    ESP_LOGI(TAG, "Mute: %s", muted ? "AN" : "AUS");
    char topic[128];
    snprintf(topic, sizeof(topic), "hannah/satellite/%s/mute/state",
             hannah_config_get()->device_id);
    hannah_net_mqtt_publish(topic, muted ? "true" : "false", 1, 1);
}

bool hannah_net_is_ap_mode(void)
{
    return s_ap_mode;
}

void hannah_net_get_ip_str(char *buf, size_t len)
{
    esp_netif_t     *netif = s_ap_mode ? s_ap_netif : s_sta_netif;
    esp_netif_ip_info_t info;
    if (netif && esp_netif_get_ip_info(netif, &info) == ESP_OK)
        snprintf(buf, len, IPSTR, IP2STR(&info.ip));
    else
        snprintf(buf, len, "0.0.0.0");
}

void hannah_net_set_ota_ok_callback(hannah_net_ota_ok_cb_t cb)        { s_ota_ok_cb        = cb; }
void hannah_net_set_registered_callback(hannah_net_registered_cb_t cb) { s_registered_cb    = cb; }
void hannah_net_set_ble_watchlist_callback(hannah_net_ble_watchlist_cb_t cb)
{
    s_ble_watchlist_cb = cb;
    if (cb && s_ble_watchlist_cache_len > 0) {
        cb(s_ble_watchlist_cache, s_ble_watchlist_cache_len);
        s_ble_watchlist_cache_len = 0;
    }
}
void hannah_net_set_asset_relevant_callback(hannah_net_asset_relevant_cb_t cb)
{
    s_asset_relevant_cb = cb;
    if (cb && s_asset_relevant_cache_len > 0) {
        cb(s_asset_relevant_cache, s_asset_relevant_cache_len);
        s_asset_relevant_cache_len = 0;
    }
}
void hannah_net_set_volume_callback(hannah_net_volume_cb_t cb)        { s_volume_cb        = cb; }
void hannah_net_set_music_volume_callback(hannah_net_volume_cb_t cb)  { s_music_volume_cb  = cb; }
void hannah_net_set_led_brightness_callback(hannah_net_volume_cb_t cb)
{
    s_led_brightness_cb = cb;
    if (cb && s_led_brightness_cache_valid) {
        s_led_brightness_cache_valid = false;
        cb(s_led_brightness_cache);
    }
}
void hannah_net_set_timer_callback(hannah_net_timer_cb_t cb)               { s_timer_cb         = cb; }
void hannah_net_set_sampling_callback(hannah_net_sampling_cb_t cb)       { s_sampling_cb      = cb; }
void hannah_net_set_virtual_ptt_callback(hannah_net_virtual_ptt_cb_t cb)       { s_virtual_ptt_cb        = cb; }
void hannah_net_set_play_asset_callback(hannah_net_play_asset_cb_t cb)         { s_play_asset_cb         = cb; }
void hannah_net_set_start_listening_callback(hannah_net_start_listening_cb_t cb) { s_start_listening_cb  = cb; }
void hannah_net_set_notifications_pending_callback(hannah_net_notifications_pending_cb_t cb)
{
    s_notifications_pending_cb = cb;
    if (cb && s_notifications_pending_cache_valid) {
        cb(s_notifications_pending_cache);
        s_notifications_pending_cache_valid = false;
    }
}

void hannah_net_set_syslog_target_callback(hannah_net_syslog_target_cb_t cb)
{
    s_syslog_target_cb = cb;
    if (cb && s_syslog_target_cache_valid) {
        cb(s_syslog_target_cache_host, s_syslog_target_cache_port);
        s_syslog_target_cache_valid = false;
    }
}

void hannah_net_publish_ptt_pressed(void)
{
    if (!s_mqtt_client) return;
    char topic[128];
    snprintf(topic, sizeof(topic), "hannah/satellite/%s/ptt_pressed",
             hannah_config_get()->device_id);
    /* enqueue statt publish: kommt aus dem mic_task, der nicht auf das Netz warten darf (#544). */
    if (esp_mqtt_client_enqueue(s_mqtt_client, topic, "{}", 0, 1, 0, true) < 0)
        ESP_LOGW(TAG, "mqtt_publish fehlgeschlagen: %s", topic);
}

void hannah_net_publish_volume(int vol)
{
    char topic[128];
    snprintf(topic, sizeof(topic), "hannah/satellite/%s/volume/state",
             hannah_config_get()->device_id);
    char payload[8];
    snprintf(payload, sizeof(payload), "%d", vol);
    hannah_net_mqtt_publish(topic, payload, 1, 1);
}

void hannah_net_publish_music_volume(int vol)
{
    char topic[128];
    snprintf(topic, sizeof(topic), "hannah/satellite/%s/music_volume/state",
             hannah_config_get()->device_id);
    char payload[8];
    snprintf(payload, sizeof(payload), "%d", vol);
    hannah_net_mqtt_publish(topic, payload, 1, 1);
}

void hannah_net_publish_led_brightness(int percent)
{
    char topic[128];
    snprintf(topic, sizeof(topic), "hannah/satellite/%s/led_brightness/state",
             hannah_config_get()->device_id);
    char payload[8];
    snprintf(payload, sizeof(payload), "%d", percent);
    hannah_net_mqtt_publish(topic, payload, 1, 1);
}

bool hannah_net_wait_sntp(uint32_t timeout_ms)
{
    if (s_ap_mode || !s_sntp_started || !s_net_events) return false;
    EventBits_t bits = xEventGroupWaitBits(s_net_events, NET_SNTP_SYNCED_BIT,
                                           pdFALSE, pdTRUE,
                                           pdMS_TO_TICKS(timeout_ms));
    if (!(bits & NET_SNTP_SYNCED_BIT)) {
        ESP_LOGW(TAG, "SNTP sync timeout nach %lu ms.", timeout_ms);
        return false;
    }
    return true;
}

void hannah_net_mqtt_publish(const char *topic, const char *payload, int qos, int retain)
{
    if (!s_mqtt_client) {
        ESP_LOGW(TAG, "mqtt_publish: kein Client — %s", topic);
        return;
    }
    int msg_id = esp_mqtt_client_publish(s_mqtt_client, topic, payload, 0, qos, retain);
    if (msg_id < 0)
        ESP_LOGW(TAG, "mqtt_publish fehlgeschlagen: %s", topic);
    else
        ESP_LOGD(TAG, "mqtt_publish OK (id=%d): %s", msg_id, topic);
}
