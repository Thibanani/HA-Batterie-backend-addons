/*
 * Echanges avec le serveur en HTTPS : voir report.h.
 *
 * Pile, identique pour tous les transports :
 *   networkTcpClient()  client TCP brut (WiFi ou modem, network_*.cpp)
 *   SSLClient           TLS mbedtls sur l'ESP32 : racines de root_ca.h, SNI et nom d'hote verifies
 *   BufferedClient      la requete part en un seul envoi
 *   ArduinoHttpClient   HTTP/1.1 (Content-Length ou chunked)
 */
#include <Arduino.h>
#include <ArduinoJson.h>
#include <ArduinoHttpClient.h>
#include <SSLClient.h>
#include "report.h"
#include "network.h"
#include "version.h"
#include "buffered_client.h"
#include "debug.h"
#include "config.h"

// Meme User-Agent que l'ancien client HTTP du coeur ESP32, deja accepte par Cloudflare.
static const char* USER_AGENT = "ESP32HTTPClient";

static String buildPayload(const BatteryConfig &cfg, const BatteryReading &r,
                           const FirmwareExchange* firmware) {
  StaticJsonDocument<256> doc;
  doc["battery_mac"]   = cfg.reportId;
  // 2 decimales suffisent (10 mV, 10 mA) : "13.24" au lieu de "13.23799992".
  doc["voltage_v"]     = serialized(String(r.voltage_v, 2));
  doc["current_a"]     = serialized(String(r.current_a, 2));
  doc["soc_pct"]       = r.soc;
  doc["soh_pct"]       = r.soh;
  doc["discharge_off"] = r.dischargeOff;
  if (firmware != nullptr) {
    doc["fw"] = FIRMWARE_VERSION;
    if (firmware->error[0] != '\0') doc["ota_err"] = firmware->error;
  }
  String payload;
  serializeJson(doc, payload);
  return payload;
}

// Mise a jour demandee : "firmware": {"version": "1.1.0", "size": 737056}, ou rien.
static void parseFirmware(JsonVariantConst offer, FirmwareExchange &firmware) {
  if (!offer.isNull()) {
    const char* version = offer["version"].as<const char*>();
    if (version == nullptr || !otaVersionValid(version) || !offer["size"].is<uint32_t>()
        || offer["size"].as<uint32_t>() <= OTA_HEADER_SIZE) {
      DEBUG_PRINTLN("[HTTP] Mise a jour annoncee invalide : ignoree.");
      return;
    }
    strcpy(firmware.version, version);       // longueur bornee par otaVersionValid()
    firmware.size = offer["size"].as<uint32_t>();
  }
  firmware.answered = true;
}

// Extrait la derniere commande de decharge de {"commands": [...]}, et la mise a jour demandee.
static Cmd parseResponse(const String &body, FirmwareExchange* firmware) {
  StaticJsonDocument<384> doc;               // 256 pour les commandes, 128 pour "firmware"
  if (deserializeJson(doc, body)) {
    DEBUG_PRINTLN("[HTTP] Reponse illisible.");
    return Cmd::None;
  }
  if (firmware != nullptr) parseFirmware(doc["firmware"], *firmware);
  Cmd result = Cmd::None;
  for (JsonVariant v : doc["commands"].as<JsonArray>()) {
    const char* action = v.as<const char*>();
    if (action == nullptr) continue;
    if (strcmp(action, "discharge_off") == 0) {
      result = Cmd::DischargeOff;
    } else if (strcmp(action, "discharge_on") == 0) {
      result = Cmd::DischargeOn;
    } else {
      DEBUG_PRINTF("[HTTP] Commande inconnue ignoree : %s\n", action);
    }
  }
  return result;
}

// Une seule connexion TLS par cycle : les rapports suivants (autres batteries,
// confirmation apres une commande) la reutilisent au lieu de refaire une
// negociation complete (~4 Ko de data, surtout la chaine de certificats).
// Elle n'est pas fermee en fin de cycle : l'extinction du modem suffit et evite
// l'echange de fermeture TLS + TCP.
static SSLClient           g_tls;
static BufferedClient<512> g_out(g_tls);
// beginRequest() de la bibliotheque garde les en-tetes de la reponse precedente
// (Content-Length, chunked) : chaque requete repart ici d'un etat vierge.
class CleanHttpClient : public HttpClient {
 public:
  using HttpClient::HttpClient;
  void beginRequest() {
    resetState();
    setHttpResponseTimeout(HTTP_TIMEOUT_MS);
    HttpClient::beginRequest();
  }
};
static CleanHttpClient     g_http(g_out, SERVER_HOST, SERVER_PORT);
static bool                g_httpReady = false;

static void setupHttp() {
  if (g_httpReady) return;
  g_tls.setClient(&networkTcpClient());
  // Pas de g_tls.setTimeout() : SSLClient attendrait que le client TCP annonce tout
  // l'enregistrement TLS d'un coup, ce que le client du modem (TinyGSM, tampon de
  // 1 Ko) ne fait jamais : blocage puis coupure par le serveur. Sans delai, il lit
  // ce qui est arrive et mbedtls assemble les morceaux.
  g_tls.setHandshakeTimeout(HTTP_TIMEOUT_MS / 1000);   // en secondes
  if (SERVER_ROOT_CA != nullptr) {
    g_tls.setCACert(SERVER_ROOT_CA);         // chaine de certificats ET nom d'hote verifies
  } else {
    g_tls.setInsecure();
    DEBUG_PRINTLN("[HTTP] ATTENTION : certificat du serveur NON verifie (SERVER_ROOT_CA = nullptr).");
  }
  g_http.noDefaultRequestHeaders();          // Host et User-Agent ecrits ci-dessous
  g_http.connectionKeepAlive();              // reconnexion automatique si le serveur a ferme
  g_httpReady = true;
}

// Envoie une requete (GET si payload est nullptr) et renvoie le code HTTP de la reponse,
// ou une valeur negative en cas d'echec de la liaison. La connexion n'est gardee que pour un 200.
static int sendRequest(const char* path, const String* payload) {
  HttpClient &http = g_http;
  uint32_t start = millis();
  g_http.beginRequest();
  int err = payload != nullptr ? http.post(path) : http.get(path);
  if (err != HTTP_SUCCESS) {
    DEBUG_PRINTF("[HTTP] Connexion au serveur impossible (%d).\n", err);
#ifdef DEBUG_ENABLE
    char errBuf[128];
    g_tls.lastError(errBuf, sizeof(errBuf));
    DEBUG_PRINTF("[HTTP] Detail TLS : %s\n", errBuf);
#endif
    http.stop();
    return -1;
  }
  http.sendHeader("Host", SERVER_HOST);
  http.sendHeader("User-Agent", USER_AGENT);
  http.sendHeader("X-API-Key", API_KEY);
  if (payload != nullptr) {
    http.sendHeader("Content-Type", "application/json");
    http.sendHeader("Content-Length", (int)payload->length());
  }
  http.beginBody();
  if (payload != nullptr) http.print(*payload);
  http.endRequest();

  int code = http.responseStatusCode();
  DEBUG_PRINTF("[HTTP] Reponse : %d (%u ms)\n", code, (unsigned)(millis() - start));
  if (code != 200) http.stop();
  return code;
}

// Le serveur a pu fermer la connexion gardee depuis la requete precedente :
// dans ce cas seulement, un second essai sur une connexion neuve.
static int sendWithRetry(const char* path, const String* payload) {
  bool reused = g_out.connected();
  int code = sendRequest(path, payload);
  if (code < 0 && reused) {
    DEBUG_PRINTLN("[HTTP] Connexion gardee perdue : nouvel essai.");
    code = sendRequest(path, payload);
  }
  return code;
}

// Envoie un JSON et lit la reponse ; true si le serveur a repondu 200. body reste vide si la
// reponse est trop grande (rapport accepte, mais sans commande exploitable).
static bool postJson(const char* path, const String &payload, String &body) {
  if (!networkIsConnected()) {
    DEBUG_PRINTLN("[HTTP] Pas de reseau : rapport ignore.");
    return false;
  }
  setupHttp();

  DEBUG_PRINTLN("[HTTP] POST " + payload);
  if (sendWithRetry(path, &payload) != 200) return false;

  // Reponse attendue : {"commands": [...]}, quelques dizaines d'octets.
  // Une reponse plus grande n'est pas lue (protection de la memoire).
  long size = g_http.contentLength();        // -1 si inconnue (reponse chunked)
  if (size > (long)MAX_RESPONSE_SIZE) {
    DEBUG_PRINTF("[HTTP] Reponse trop grande (%ld octets) : ignoree.\n", size);
    g_http.stop();
    return true;
  }
  body = g_http.responseBody();              // connexion gardee pour la requete suivante
  DEBUG_PRINTLN("[HTTP] " + body);
  if (body.length() > MAX_RESPONSE_SIZE) body = "";
  return true;
}

bool postReport(const BatteryConfig &cfg, const BatteryReading &r, Cmd &cmdOut,
                FirmwareExchange* firmware) {
  cmdOut = Cmd::None;
  String body;
  if (!postJson(SERVER_PATH, buildPayload(cfg, r, firmware), body)) return false;
  if (body.length() > 0) cmdOut = parseResponse(body, firmware);
  return true;
}

// ---------------- Appareils Victron ----------------
// Envoie le rapport et lit la commande : offAction (arret) ou onAction (marche).
static bool postVictron(const char* path, const JsonDocument &doc, const char* offAction,
                        const char* onAction, VictronCmd &cmdOut) {
  cmdOut = VictronCmd::None;
  String payload, body;
  serializeJson(doc, payload);
  if (!postJson(path, payload, body)) return false;

  StaticJsonDocument<256> answer;
  if (deserializeJson(answer, body)) return true;
  for (JsonVariant v : answer["commands"].as<JsonArray>()) {
    const char* action = v.as<const char*>();
    if (action == nullptr) continue;
    if (strcmp(action, offAction) == 0)     cmdOut = VictronCmd::Off;
    else if (strcmp(action, onAction) == 0) cmdOut = VictronCmd::On;
  }
  return true;
}

static void setError(JsonDocument &doc, const VictronResult &r) {
  if (r.error[0]) doc["error"] = r.error;
  if (r.seen[0])  doc["seen"]  = (const char*)r.seen;
  if (r.error[0] && r.detail[0]) doc["detail"] = (const char*)r.detail;
}

static void setNumber(JsonDocument &doc, const char* key, bool known, float value) {
  if (known) doc[key] = serialized(String(value, 2));
  else       doc[key] = nullptr;
}

bool postMppt(const MpptResult &r, VictronCmd &cmdOut) {
  StaticJsonDocument<512> doc;
  setError(doc, r);
  const MpptReading &m = r.reading;
  if (m.hasMode) {
    doc["charger_off"] = m.isOff();
    if (m.hasState) doc["state"] = m.state;
    else            doc["state"] = nullptr;
    setNumber(doc, "panel_v", m.hasPanelV, m.panelV);
    setNumber(doc, "panel_w", m.hasPanelW, m.panelW);
    setNumber(doc, "battery_v", m.hasBattV, m.battV);
    setNumber(doc, "battery_a", m.hasBattA, m.battA);
  }
  return postVictron(MPPT_PATH, doc, "charger_off", "charger_on", cmdOut);
}

bool postProtect(const ProtectResult &r, VictronCmd &cmdOut) {
  StaticJsonDocument<512> doc;
  setError(doc, r);
  const ProtectReading &p = r.reading;
  if (p.valid()) {
    doc["switch_on"] = p.switchOn;
    doc["output_on"] = p.outputOn;
    setNumber(doc, "input_v", p.hasInputV, p.inputV);
    setNumber(doc, "output_v", p.hasOutputV, p.outputV);
    if (p.hasOffReason) doc["off_reason"] = p.offReason;
    else                doc["off_reason"] = nullptr;
  }
  return postVictron(PROTECT_PATH, doc, "output_off", "output_on", cmdOut);
}

// ---------------- Mise a jour a distance ----------------
bool firmwareOpen(const char* version, uint32_t offset, uint32_t length) {
  if (!networkIsConnected()) return false;
  setupHttp();
  char path[96];
  snprintf(path, sizeof(path), "%s?version=%s&offset=%u&length=%u",
           FIRMWARE_PATH, version, (unsigned)offset, (unsigned)length);
  if (sendWithRetry(path, nullptr) != 200) return false;

  long size = g_http.contentLength();        // lit la fin des en-tetes ; -1 si absente
  if (!g_http.endOfHeadersReached() || g_http.isResponseChunked() || size != (long)length) {
    DEBUG_PRINTF("[HTTP] Bloc refuse : %ld octets annonces au lieu de %u.\n", size, (unsigned)length);
    g_http.stop();
    return false;
  }
  return true;
}

bool firmwareRead(uint8_t* buf, size_t length, uint32_t maxMs) {
  uint32_t start = millis(), lastData = start;
  size_t done = 0;
  while (done < length) {
    int n = g_http.read(buf + done, length - done);
    uint32_t now = millis();
    if (n > 0) {
      done += n;
      lastData = now;
    } else if (!g_out.connected()) {
      break;
    } else {
      delay(10);
    }
    if (now - lastData >= HTTP_TIMEOUT_MS || now - start >= maxMs) break;
  }
  if (done == length) return true;
  DEBUG_PRINTF("[HTTP] Bloc interrompu (%u / %u octets).\n", (unsigned)done, (unsigned)length);
  g_http.stop();
  return false;
}

void reportClose() {
  if (g_httpReady) g_http.stop();
}
