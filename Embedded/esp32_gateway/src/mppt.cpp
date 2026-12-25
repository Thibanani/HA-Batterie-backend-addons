/*
 * Module MPPT : voir mppt.h.
 */
#include <Arduino.h>
#include <NimBLEDevice.h>
#include "mppt.h"
#include "debug.h"
#include "config.h"

static const uint16_t VICTRON_COMPANY_ID = 0x02E1;
// Instance du chargeur dans l'appareil : 3 d'apres les essais publies, 0 en repli.
static const uint8_t  INSTANCES[] = { 3, 0 };
static const uint16_t ALL_REGS[] = {
  VREG_DEVICE_MODE, VREG_DEVICE_STATE, VREG_PANEL_VOLTAGE,
  VREG_PANEL_POWER, VREG_BATTERY_VOLTAGE, VREG_BATTERY_CURRENT,
};
static const uint8_t ALL_REGS_COUNT = sizeof(ALL_REGS) / sizeof(ALL_REGS[0]);

// Code PIN refuse : plus d'essai avant une coupure d'alimentation ou un nouveau firmware
// (la memoire RTC ne survit qu'au deep sleep).
static RTC_DATA_ATTR bool g_pinRejected = false;

// ---------------- Notifications ----------------
// Recopiees dans une file : le decodage ne se fait pas dans la tache Bluetooth.
enum Source : uint8_t { FROM_CTRL, FROM_LAST, FROM_MORE };
struct Packet { uint8_t source; uint8_t len; uint8_t data[252]; };   // MTU de 255 au plus
static QueueHandle_t g_queue = nullptr;

static void push(Source source, const uint8_t* data, size_t len) {
  Packet p;
  if (len > sizeof(p.data)) { DEBUG_PRINTF("[MPPT] Notification trop longue (%u octets) : ignoree.\n", (unsigned)len); return; }
  p.source = source;
  p.len = len;
  memcpy(p.data, data, len);
  xQueueSend(g_queue, &p, 0);
}
static void onCtrl(NimBLERemoteCharacteristic*, uint8_t* d, size_t n, bool) { push(FROM_CTRL, d, n); }
static void onLast(NimBLERemoteCharacteristic*, uint8_t* d, size_t n, bool) { push(FROM_LAST, d, n); }
static void onMore(NimBLERemoteCharacteristic*, uint8_t* d, size_t n, bool) { push(FROM_MORE, d, n); }

static void printHex(const char* label, const uint8_t* d, size_t len) {
#ifdef DEBUG_ENABLE
  DEBUG_PRINTF("[MPPT] %s", label);
  for (size_t i = 0; i < len; i++) DEBUG_PRINTF(" %02X", d[i]);
  DEBUG_PRINTLN();
#endif
}

// ---------------- Session ----------------
class PinCallbacks : public NimBLEClientCallbacks {
  void onPassKeyEntry(NimBLEConnInfo& info) override {
    DEBUG_PRINTLN("[MPPT] Code PIN demande : envoi.");
    NimBLEDevice::injectPassKey(info, MPPT_PIN);
  }
};
static PinCallbacks g_pinCallbacks;

struct MpptSession {
  NimBLEClient*               client = nullptr;
  NimBLERemoteCharacteristic* ctrl = nullptr;
  NimBLERemoteCharacteristic* last = nullptr;
  uint8_t instance = 0;
  uint8_t chunk[1024];      // paquet en cours de reassemblage
  size_t  chunkLen = 0;
};
static MpptSession g_s;

static void closeSession() {
  if (g_s.client) {
    if (g_s.client->isConnected()) g_s.client->disconnect();
    NimBLEDevice::deleteClient(g_s.client);
  }
  g_s.client = nullptr;
  g_s.ctrl = g_s.last = nullptr;
  // Reglages par defaut de NimBLE : les batteries se lisent sans appairage.
  NimBLEDevice::setSecurityIOCap(BLE_HS_IO_NO_INPUT_OUTPUT);
  NimBLEDevice::setSecurityAuth(false, false, false);
  delay(200);
}

static bool send(NimBLERemoteCharacteristic* chr, const uint8_t* d, size_t len) {
  printHex(chr == g_s.ctrl ? "-> ctrl" : "-> cmd", d, len);
  return chr->writeValue(d, len, false);
}

static void decodeChunk(MpptReading &r) {
  VicReader reader = { g_s.chunk, g_s.chunkLen, 0 };
  VicMessage m;
  while (vicNext(reader, m)) {
    if (m.op == VIC_OP_VALUE) vicApply(m, r);
    else if (m.op == VIC_OP_ERROR) DEBUG_PRINTF("[MPPT] Registre 0x%04X refuse (code %u)\n", (unsigned)m.reg, (unsigned)m.code);
  }
  if (reader.pos < reader.len) printHex("(non decode)", reader.d + reader.pos, reader.len - reader.pos);
  g_s.chunkLen = 0;
}

// Traite les notifications jusqu'a une lecture complete (si demandee) ou la fin du delai.
static bool receive(MpptReading &r, uint32_t timeoutMs, bool untilComplete) {
  uint32_t start = millis();
  Packet p;
  while (!untilComplete || !r.complete()) {
    if (millis() - start >= timeoutMs || !g_s.client->isConnected()) return false;
    if (xQueueReceive(g_queue, &p, pdMS_TO_TICKS(50)) != pdTRUE) continue;
    printHex(p.source == FROM_CTRL ? "<- ctrl" : p.source == FROM_LAST ? "<- cmd" : "<- suite", p.data, p.len);
    if (p.source == FROM_CTRL) continue;
    if (g_s.chunkLen + p.len > sizeof(g_s.chunk)) { g_s.chunkLen = 0; continue; }
    memcpy(g_s.chunk + g_s.chunkLen, p.data, p.len);
    g_s.chunkLen += p.len;
    if (p.source == FROM_LAST) decodeChunk(r);
  }
  return true;
}

static void drain(uint32_t ms) {
  MpptReading ignored;
  receive(ignored, ms, false);
}

// Demande explicitement tous les registres : la reponse est une lecture fraiche.
// L'etat marche/arret suffit ; les autres mesures peuvent manquer.
static bool requestAll(MpptReading &r) {
  uint8_t msg[3 + 3 * ALL_REGS_COUNT];
  size_t n = vicGet(msg, g_s.instance, ALL_REGS, ALL_REGS_COUNT);
  r = MpptReading();
  if (send(g_s.last, msg, n)) receive(r, MPPT_REPLY_TIMEOUT_MS, true);
  return r.hasMode;
}

static bool isVictron(const NimBLEAdvertisedDevice* d) {
  if (!d->haveManufacturerData()) return false;
  std::string m = d->getManufacturerData();
  return m.size() >= 2 && ((uint8_t)m[0] | (uint8_t)m[1] << 8) == VICTRON_COMPANY_ID;
}

// Ecoute radio : trouve l'adresse configuree (et son type), sinon decrit dans "seen" les
// appareils Victron entendus. Jamais de connexion a un appareil non choisi : au port, ce
// peut etre le MPPT d'un voisin.
static bool findMppt(NimBLEAddress &address, MpptResult &result) {
  NimBLEScan* scan = NimBLEDevice::getScan();
  scan->setActiveScan(true);   // le nom n'est donne que sur demande
  NimBLEScanResults found = scan->getResults(MPPT_SCAN_MS);
  bool ok = false;
  size_t used = 0;
  for (int i = 0; i < found.getCount() && !ok; i++) {
    const NimBLEAdvertisedDevice* d = found.getDevice(i);
    std::string addr = d->getAddress().toString();
    if (strcasecmp(addr.c_str(), MPPT_BLE_ADDRESS) == 0) {
      address = d->getAddress();
      ok = true;
    } else if (isVictron(d)) {
      char item[64];
      int n = snprintf(item, sizeof(item), "%s%.24s %s %d dBm", used ? ", " : "",
                       d->getName().c_str(), addr.c_str(), d->getRSSI());
      if (n <= 0 || (size_t)n >= sizeof(item) || used + n >= sizeof(result.seen)) continue;
      for (int c = 0; c < n; c++) {   // nom recu par radio : ASCII seulement, pour le JSON
        if (item[c] < ' ' || item[c] > '~') item[c] = '?';
      }
      memcpy(result.seen + used, item, n + 1);
      used += n;
    }
  }
  scan->clearResults();
  if (ok) result.seen[0] = '\0';
  return ok;
}

static bool subscribeAll() {
  NimBLERemoteService* svc = g_s.client->getService(VIC_SERVICE_UUID);
  if (!svc) return false;
  g_s.ctrl = svc->getCharacteristic(VIC_CTRL_UUID);
  g_s.last = svc->getCharacteristic(VIC_LAST_UUID);
  NimBLERemoteCharacteristic* more = svc->getCharacteristic(VIC_MORE_UUID);
  return g_s.ctrl && g_s.last && more && g_s.ctrl->subscribe(true, onCtrl)
      && g_s.last->subscribe(true, onLast) && more->subscribe(true, onMore);
}

// Renvoie "" si le chargeur a repondu (session ouverte), sinon le code d'erreur.
static const char* openSession(MpptResult &result) {
  if (!g_queue) g_queue = xQueueCreate(24, sizeof(Packet));
  if (!g_queue) return "connect";
  if (g_pinRejected) return "pin";
  NimBLEAddress address;
  if (!findMppt(address, result)) return MPPT_BLE_ADDRESS[0] ? "not_found" : "not_configured";

  xQueueReset(g_queue);
  g_s.chunkLen = 0;
  NimBLEDevice::setSecurityIOCap(BLE_HS_IO_KEYBOARD_ONLY);   // c'est l'ESP32 qui saisit le code
  NimBLEDevice::setSecurityAuth(true, true, true);           // appairage memorise (NVS), code PIN, LE Secure Connections
  g_s.client = NimBLEDevice::createClient();
  if (!g_s.client) return "connect";
  g_s.client->setClientCallbacks(&g_pinCallbacks, false);
  g_s.client->setConnectTimeout(MPPT_CONNECT_TIMEOUT_MS);
  if (!g_s.client->connect(address)) return "connect";       // VictronConnect ouvert sur un telephone ?
  if (!g_s.client->secureConnection()) {
    int err = g_s.client->getLastError();
    DEBUG_PRINTF("[MPPT] Appairage refuse (erreur 0x%X).\n", (unsigned)err);
    g_pinRejected = err == BLE_HS_ERR_SM_PEER_BASE + BLE_SM_ERR_PASSKEY
                 || err == BLE_HS_ERR_SM_PEER_BASE + BLE_SM_ERR_CONFIRM_MISMATCH
                 || err == BLE_HS_ERR_SM_US_BASE + BLE_SM_ERR_CONFIRM_MISMATCH;
    return g_pinRejected ? "pin" : "pairing";
  }
  if (!subscribeAll()) return "service";

  NimBLEAttValue info = g_s.ctrl->readValue();
  printHex("ctrl lu :", info.data(), info.size());
  bool sent = send(g_s.ctrl, VIC_INIT_1, sizeof(VIC_INIT_1));
  drain(MPPT_STEP_DELAY_MS);
  sent = sent && send(g_s.ctrl, VIC_INIT_2, sizeof(VIC_INIT_2));
  drain(MPPT_STEP_DELAY_MS);
  for (uint8_t instance : INSTANCES) {
    if (!sent || !g_s.client->isConnected()) break;
    uint8_t msg[2];
    g_s.instance = instance;
    send(g_s.last, msg, vicSubscribe(msg, instance));
    drain(MPPT_STEP_DELAY_MS);
    if (requestAll(result.reading)) return "";
  }
  return "no_answer";
}

static void logResult(const MpptResult &r) {
  if (r.error[0]) DEBUG_PRINTF("[MPPT] Echec : %s. Victron entendus : %s\n", r.error, r.seen[0] ? r.seen : "aucun");
  if (r.reading.hasMode) {
    DEBUG_PRINTF("[MPPT] Panneaux %.2f V / %.1f W, batterie %.2f V / %.1f A, %s, chargeur %s\n",
                 r.reading.panelV, r.reading.panelW, r.reading.battV, r.reading.battA,
                 vicStateName(r.reading.state), r.reading.isOff() ? "ARRETE" : "en marche");
  }
}

MpptResult readMppt() {
  MpptResult r;
  r.error = openSession(r);
  closeSession();
  logResult(r);
  return r;
}

MpptResult applyCharger(ChargerCmd cmd) {
  const bool wantOff = cmd == ChargerCmd::Off;
  MpptResult r;
  r.error = openSession(r);
  if (r.error[0] == '\0' && r.reading.isOff() != wantOff) {
    uint8_t msg[8];
    size_t n = vicSetU8(msg, g_s.instance, VREG_DEVICE_MODE, wantOff ? VIC_MODE_OFF : VIC_MODE_ON);
    DEBUG_PRINTF("[MPPT] Commande : %s du chargeur\n", wantOff ? "ARRET" : "MARCHE");
    send(g_s.last, msg, n);
    drain(MPPT_AFTER_COMMAND_MS);
    // Seule une relecture compte : certains modeles accusent reception sans obeir.
    if (!requestAll(r.reading)) r.error = "no_answer";
    else if (r.reading.isOff() != wantOff) r.error = "unchanged";
  }
  closeSession();
  logResult(r);
  return r;
}
