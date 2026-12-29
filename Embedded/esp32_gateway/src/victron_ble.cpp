/*
 * Session Bluetooth avec un appareil Victron : voir victron_ble.h.
 */
#include <Arduino.h>
#include <NimBLEDevice.h>
#include "victron_ble.h"
#include "debug.h"
#include "config.h"

static const uint16_t VICTRON_COMPANY_ID = 0x02E1;

// ---------------- Notifications ----------------
// Recopiees dans une file : le decodage ne se fait pas dans la tache Bluetooth.
enum Source : uint8_t { FROM_CTRL, FROM_LAST, FROM_MORE };
struct Packet { uint8_t source; uint8_t len; uint8_t data[252]; };   // MTU de 255 au plus
static QueueHandle_t g_queue = nullptr;

static void push(Source source, const uint8_t* data, size_t len) {
  Packet p;
  if (len > sizeof(p.data)) { DEBUG_PRINTF("[VICTRON] Notification trop longue (%u octets) : ignoree.\n", (unsigned)len); return; }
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
  DEBUG_PRINTF("[VICTRON] %s", label);
  for (size_t i = 0; i < len; i++) DEBUG_PRINTF(" %02X", d[i]);
  DEBUG_PRINTLN();
#endif
}

// ---------------- Session ----------------
struct VictronSession {
  const VictronDevice*        device = nullptr;
  NimBLEClient*               client = nullptr;
  NimBLERemoteCharacteristic* ctrl = nullptr;
  NimBLERemoteCharacteristic* last = nullptr;
  uint8_t instance = 0;
  uint8_t chunk[1024];      // paquet en cours de reassemblage
  size_t  chunkLen = 0;
};
static VictronSession g_s;

class PinCallbacks : public NimBLEClientCallbacks {
  void onPassKeyEntry(NimBLEConnInfo& info) override {
    DEBUG_PRINTLN("[VICTRON] Code PIN demande : envoi.");
    NimBLEDevice::injectPassKey(info, g_s.device->pin);
  }
};
static PinCallbacks g_pinCallbacks;

void victronClose() {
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

bool victronConnected() {
  return g_s.client && g_s.client->isConnected();
}

static bool send(NimBLERemoteCharacteristic* chr, const uint8_t* d, size_t len) {
  printHex(chr == g_s.ctrl ? "-> ctrl" : "-> cmd", d, len);
  return chr->writeValue(d, len, false);
}

static void decodeChunk(VictronSink* sink) {
  VicReader reader = { g_s.chunk, g_s.chunkLen, 0 };
  VicMessage m;
  while (vicNext(reader, m)) {
    if (m.op == VIC_OP_VALUE) { if (sink) sink->apply(m); }
    else if (m.op == VIC_OP_ERROR) DEBUG_PRINTF("[VICTRON] Registre 0x%04X refuse (code %u)\n", (unsigned)m.reg, (unsigned)m.code);
  }
  if (reader.pos < reader.len) printHex("(non decode)", reader.d + reader.pos, reader.len - reader.pos);
  g_s.chunkLen = 0;
}

// Traite les notifications jusqu'a sink->complete() ou la fin du delai ; sink nul : tout le
// delai, valeurs ignorees.
static void receive(VictronSink* sink, uint32_t timeoutMs) {
  uint32_t start = millis();
  Packet p;
  while (!sink || !sink->complete()) {
    if (millis() - start >= timeoutMs || !g_s.client->isConnected()) return;
    if (xQueueReceive(g_queue, &p, pdMS_TO_TICKS(50)) != pdTRUE) continue;
    printHex(p.source == FROM_CTRL ? "<- ctrl" : p.source == FROM_LAST ? "<- cmd" : "<- suite", p.data, p.len);
    if (p.source == FROM_CTRL) continue;
    if (g_s.chunkLen + p.len > sizeof(g_s.chunk)) { g_s.chunkLen = 0; continue; }
    memcpy(g_s.chunk + g_s.chunkLen, p.data, p.len);
    g_s.chunkLen += p.len;
    if (p.source == FROM_LAST) decodeChunk(sink);
  }
}

static void drain(uint32_t ms) {
  receive(nullptr, ms);
}

bool victronRequest(const uint16_t* regs, uint8_t count, VictronSink &sink, uint32_t timeoutMs) {
  uint8_t msg[3 + 3 * VICTRON_MAX_REGS];
  if (count > VICTRON_MAX_REGS) return false;
  size_t n = vicGet(msg, g_s.instance, regs, count);
  if (!send(g_s.last, msg, n)) return false;
  receive(&sink, timeoutMs);
  return true;
}

bool victronReadAll(VictronSink &sink) {
  sink.clear();
  victronRequest(g_s.device->regs, g_s.device->regCount, sink, VICTRON_REPLY_TIMEOUT_MS);
  return sink.answered();
}

void victronSetU8(uint16_t reg, uint8_t value) {
  uint8_t msg[8];
  send(g_s.last, msg, vicSetU8(msg, g_s.instance, reg, value));
  drain(VICTRON_AFTER_COMMAND_MS);
}

// ---------------- Ouverture ----------------
static bool isVictron(const NimBLEAdvertisedDevice* d) {
  if (!d->haveManufacturerData()) return false;
  std::string m = d->getManufacturerData();
  return m.size() >= 2 && ((uint8_t)m[0] | (uint8_t)m[1] << 8) == VICTRON_COMPANY_ID;
}

// Ecoute radio : trouve l'adresse configuree (et son type), sinon decrit dans "seen" les
// appareils Victron entendus. Jamais de connexion a un appareil non choisi : au port, ce
// peut etre celui d'un voisin.
static bool findDevice(NimBLEAddress &address, VictronResult &result) {
  NimBLEScan* scan = NimBLEDevice::getScan();
  scan->setActiveScan(true);   // le nom n'est donne que sur demande
  NimBLEScanResults found = scan->getResults(VICTRON_SCAN_MS);
  bool ok = false;
  size_t used = 0;
  for (int i = 0; i < found.getCount() && !ok; i++) {
    const NimBLEAdvertisedDevice* d = found.getDevice(i);
    std::string addr = d->getAddress().toString();
    if (strcasecmp(addr.c_str(), g_s.device->address) == 0) {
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

const char* victronOpen(const VictronDevice &device, VictronSink &sink, VictronResult &result) {
  DEBUG_PRINTF("[VICTRON] Session %s\n", device.name);
  g_s.device = &device;
  if (!g_queue) g_queue = xQueueCreate(24, sizeof(Packet));
  if (!g_queue) return "connect";
  // Code PIN refuse : plus d'essai avant une coupure d'alimentation ou un nouveau firmware
  // (la memoire RTC ne survit qu'au deep sleep).
  if (*device.pinRejected) return "pin";
  NimBLEAddress address;
  if (!findDevice(address, result)) return device.address[0] ? "not_found" : "not_configured";

  xQueueReset(g_queue);
  g_s.chunkLen = 0;
  NimBLEDevice::setSecurityIOCap(BLE_HS_IO_KEYBOARD_ONLY);   // c'est l'ESP32 qui saisit le code
  NimBLEDevice::setSecurityAuth(true, true, true);           // appairage memorise (NVS), code PIN, LE Secure Connections
  g_s.client = NimBLEDevice::createClient();
  if (!g_s.client) return "connect";
  g_s.client->setClientCallbacks(&g_pinCallbacks, false);
  g_s.client->setConnectTimeout(VICTRON_CONNECT_TIMEOUT_MS);
  if (!g_s.client->connect(address)) return "connect";       // VictronConnect ouvert sur un telephone ?
  if (!g_s.client->secureConnection()) {
    int err = g_s.client->getLastError();
    DEBUG_PRINTF("[VICTRON] Appairage refuse (erreur 0x%X).\n", (unsigned)err);
    *device.pinRejected = err == BLE_HS_ERR_SM_PEER_BASE + BLE_SM_ERR_PASSKEY
                       || err == BLE_HS_ERR_SM_PEER_BASE + BLE_SM_ERR_CONFIRM_MISMATCH
                       || err == BLE_HS_ERR_SM_US_BASE + BLE_SM_ERR_CONFIRM_MISMATCH;
    return *device.pinRejected ? "pin" : "pairing";
  }
  if (!subscribeAll()) return "service";

  NimBLEAttValue info = g_s.ctrl->readValue();
  printHex("ctrl lu :", info.data(), info.size());
  bool sent = send(g_s.ctrl, VIC_INIT_1, sizeof(VIC_INIT_1));
  drain(VICTRON_STEP_DELAY_MS);
  sent = sent && send(g_s.ctrl, VIC_INIT_2, sizeof(VIC_INIT_2));
  drain(VICTRON_STEP_DELAY_MS);
  for (uint8_t i = 0; i < device.instanceCount; i++) {
    if (!sent || !g_s.client->isConnected()) break;
    uint8_t msg[2];
    g_s.instance = device.instances[i];
    send(g_s.last, msg, vicSubscribe(msg, g_s.instance));
    drain(VICTRON_STEP_DELAY_MS);
    if (victronReadAll(sink)) return "";
  }
  return "no_answer";
}
