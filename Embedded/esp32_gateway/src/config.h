/*
 * Configuration de la passerelle.
 * Les valeurs a personnaliser sont dans config.cpp (serveur, APN) et
 * include/secrets.h (cle API, WiFi, batteries, MPPT, BatteryProtect).
 */
#pragma once
#include "types.h"

// ---------------- A personnaliser (definis dans config.cpp) ----------------
extern const char* WIFI_SSID;          // secrets : include/secrets.h (WiFi : banc de test)
extern const char* WIFI_PASSWORD;
extern const char* GSM_APN;            // LTE-M : APN de l'operateur (Things Mobile : "TM")
extern const char* GSM_SIM_PIN;        // secrets : "" si le code PIN de la SIM est desactive
extern const char* SERVER_HOST;        // serveur HTTPS (add-on Home Assistant)
extern const char* SERVER_PATH;
extern const char* FIRMWARE_PATH;      // mise a jour a distance : blocs du paquet
static const uint16_t SERVER_PORT = 443;
extern const char* SERVER_ROOT_CA;     // certificats racines acceptes (nullptr = pas de verification)
extern const char* API_KEY;            // identique a l'option "api_key" de l'add-on
extern const char* OTA_PUBLIC_KEY;     // cle publique des paquets .ota ("" = mise a jour a distance desactivee)

extern const char* MPPT_PATH;          // rapports du MPPT
extern const char* MPPT_BLE_ADDRESS;   // MPPT Victron ; "" = pas encore connu (voir secrets.example.h)
extern const uint32_t MPPT_PIN;        // secrets : code PIN Bluetooth du MPPT

extern const char* PROTECT_PATH;       // rapports du BatteryProtect
extern const char* PROTECT_BLE_ADDRESS;   // Smart BatteryProtect Victron ; "" = pas encore connu
extern const uint32_t PROTECT_PIN;     // secrets : code PIN Bluetooth du BatteryProtect

extern const BatteryConfig BATTERIES[];   // secrets : liste des batteries
extern const size_t        BATTERY_COUNT;
static const size_t        MAX_BATTERIES = 4;   // au-dela, les batteries suivantes sont ignorees

// ---------------- Reglages ----------------
// Duree entre deux reveils : 15 min. En LTE-M, chaque cycle avec rapport consomme
// quelques Ko de data facturee (surtout la negociation TLS) et relance
// l'inscription du modem.
static const uint32_t CYCLE_INTERVAL_MS      = 900000UL;

// ---------------- Economie de data ----------------
// La batterie est lue a chaque cycle, mais le reseau n'est utilise que si une
// valeur a change d'au moins un seuil ci-dessous (etat de decharge ou SOH : tout
// changement), ou pour un rapport de vie toutes les REPORT_HEARTBEAT_S secondes.
// L'ecart maximal entre deux rapports (REPORT_HEARTBEAT_S, ou CYCLE_INTERVAL_MS
// s'il est plus grand) doit rester bien inferieur a l'option "sensor_expire_after"
// de l'add-on (10800 s par defaut), sinon les capteurs passent "indisponible"
// entre deux rapports. Les commandes de Home Assistant sont recuperees aux
// rapports : avec des valeurs stables, elles attendent jusqu'a REPORT_HEARTBEAT_S.
// 0 = rapport a chaque cycle.
static const uint32_t REPORT_HEARTBEAT_S     = 3600;
static const float    REPORT_DELTA_VOLTAGE_V = 0.05f;
static const float    REPORT_DELTA_CURRENT_A = 1.0f;
static const int      REPORT_DELTA_SOC       = 1;      // en points de %
static const uint32_t BLE_CONNECT_TIMEOUT_MS = 5000;
static const uint32_t WIFI_CONNECT_TIMEOUT_MS = 15000;
#ifdef NETWORK_GSM
static const uint32_t HTTP_TIMEOUT_MS        = 20000;  // TCP, TLS et reponse (latence LTE-M)
static const uint32_t MAX_CYCLE_DURATION_S   = 420;    // demarrage modem + inscription compris
#else
static const uint32_t HTTP_TIMEOUT_MS        = 10000;  // TCP, TLS et reponse
static const uint32_t MAX_CYCLE_DURATION_S   = 180;    // au-dela, le watchdog redemarre la carte
#endif
static const int      BLE_CONNECT_ATTEMPTS   = 2;
static const uint32_t STATUS_TIMEOUT_MS      = 4000;   // attente maximale de la trame de statut
static const int      STATUS_ATTEMPTS        = 2;      // requetes de statut par connexion BLE
static const uint32_t NOTIFY_SETTLE_MS       = 200;    // pause entre l'abonnement FFE1 et la 1re requete
static const uint32_t FRAME_QUIET_MS         = 150;    // silence apres le dernier morceau = trame complete
static const uint32_t AFTER_COMMAND_DELAY_MS = 800;    // pause entre l'ecriture d'une commande et la relecture
static const int      MAX_ROUNDS             = 3;      // rapports successifs par cycle (rapport + confirmations)
static const size_t   MAX_RESPONSE_SIZE      = 512;    // taille maximale lue dans une reponse du serveur
// Trame au checksum faux : rejetee. Passer a false (avec DEBUG_DUMP_FRAME) seulement
// pour diagnostiquer une batterie dont le checksum ne suivrait pas bms_protocol.h.
static const bool     STRICT_FRAME_CHECKSUM  = true;
static const float    MAX_VOLTAGE_V          = 70.0f;   // bornes de validite d'une lecture,
static const float    MAX_CURRENT_A          = 1000.0f; // identiques a celles de l'add-on
// ---------------- Appareils Victron : MPPT et BatteryProtect (victron_ble.cpp) ----------------
static const uint32_t VICTRON_SCAN_MS            = 5000;
static const uint32_t VICTRON_CONNECT_TIMEOUT_MS = 8000;
static const uint32_t VICTRON_REPLY_TIMEOUT_MS   = 4000;
static const uint32_t VICTRON_REGISTER_TIMEOUT_MS = 2000; // reponse a la demande d'un seul registre
static const uint32_t VICTRON_STEP_DELAY_MS      = 300;   // pause entre les ecritures d'ouverture
static const uint32_t VICTRON_AFTER_COMMAND_MS   = 2000;  // reaction de l'appareil avant la relecture
// Remise en marche du BatteryProtect : attente de la sortie (reconnexion du mode Li-ion : 30 s).
static const uint32_t PROTECT_OUTPUT_WAIT_MS     = 35000;
static const uint32_t PROTECT_OUTPUT_POLL_MS     = 1000;

// ---------------- Modem LTE-M (-DNETWORK_GSM) ----------------
// AT+CMNB : 1 = LTE-M (Cat-M1), 2 = NB-IoT, 3 = les deux. Le SIM7080G ne fait ni
// 2G ni 4G classique : l'operateur doit proposer l'une de ces technologies sur place.
static const uint8_t  GSM_RADIO_MODE             = 1;
static const uint32_t MODEM_BOOT_TIMEOUT_MS      = 10000;  // reponse AT apres l'impulsion PWRKEY
static const uint32_t NETWORK_REG_TIMEOUT_MS     = 90000;  // inscription (itinerance : parfois long)
static const uint32_t DATA_ACTIVATION_TIMEOUT_MS = 30000;  // AT+CNACT
static const uint32_t MODEM_POWEROFF_TIMEOUT_MS  = 8000;   // AT+CPOWD=1

// ---------------- Mise a jour a distance (ota.cpp, ARCHITECTURE.md paragraphe 8) ----------------
static const uint32_t OTA_CHUNK_SIZE         = 32768;  // octets par requete ; multiple de 4096, <= MAX_FIRMWARE_CHUNK de l'add-on
static const uint32_t OTA_MAX_DURATION_S     = 900;    // telechargement par cycle, puis reprise au cycle suivant
static const uint32_t OTA_MAX_SESSIONS       = 10;     // cycles de telechargement avant abandon
static const uint32_t OTA_TRIAL_CYCLES       = 3;      // essais d'une nouvelle version avant retour arriere
static const uint32_t OTA_TRIAL_RETRY_S      = 60;     // pause entre deux essais (sans deep sleep)
static const uint32_t OTA_FALLBACK_SILENCE_S = 43200;  // periode probatoire : sans rapport accepte, retour arriere
static const uint32_t OTA_PROBATION_REPORTS  = 48;     // cycles avec rapport accepte qui closent la periode probatoire

static const bool     DEBUG_DUMP_FRAME       = false;  // true : affiche chaque trame recue en hexadecimal (build debug seulement)
                                                        // (utile pour valider les offsets sur la vraie batterie)
