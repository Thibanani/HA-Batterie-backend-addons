/*
 * Module BatteryProtect : voir battery_protect.h.
 */
#include <Arduino.h>
#include "battery_protect.h"
#include "debug.h"
#include "config.h"

static const uint8_t  INSTANCES[] = { 0 };
static const uint16_t REGS[] = {
  VREG_PROTECT_PRODUCT, VREG_PROTECT_MODE, VREG_PROTECT_OUTPUT,
  VREG_PROTECT_INPUT_V, VREG_PROTECT_OUTPUT_V, VREG_PROTECT_OFF_REASON,
};
static RTC_DATA_ATTR bool g_pinRejected = false;

static const VictronDevice DEVICE = {
  "BatteryProtect", PROTECT_BLE_ADDRESS, PROTECT_PIN,
  INSTANCES, sizeof(INSTANCES) / sizeof(INSTANCES[0]),
  REGS, sizeof(REGS) / sizeof(REGS[0]),
  &g_pinRejected,
  true,
};

typedef ReadingSink<ProtectReading> ProtectSink;

// N'attend que la sortie alimentee ; une notification spontanee suffit.
struct OutputSink : ProtectSink {
  using ProtectSink::ProtectSink;
  bool complete() const override { return r.outputOn; }
};

static const char* checkReading(const ProtectReading &r) {
  if (r.wrongModel()) return "model";
  return r.valid() ? "" : "no_answer";
}

static const char* openAndRead(ProtectSink &sink, ProtectResult &r) {
  const char* error = victronOpen(DEVICE, sink, r);
  return error[0] ? error : checkReading(r.reading);
}

static void waitOutput(ProtectReading &r) {
  static const uint16_t OUTPUT_REG[] = { VREG_PROTECT_OUTPUT };
  OutputSink sink(r);
  uint32_t start = millis();
  while (!r.outputOn && victronConnected() && millis() - start < PROTECT_OUTPUT_WAIT_MS) {
    if (!victronRequest(OUTPUT_REG, 1, sink, PROTECT_OUTPUT_POLL_MS)) delay(PROTECT_OUTPUT_POLL_MS);
  }
  DEBUG_PRINTF("[PROTECT] Sortie %s apres %u ms\n", r.outputOn ? "alimentee" : "toujours coupee",
               (unsigned)(millis() - start));
  // Tensions et cause d'arret datent d'avant la reconnexion : relues si l'appareil repond encore.
  ProtectReading fresh;
  ProtectSink freshSink(fresh);
  if (victronConnected() && victronReadAll(freshSink)) r = fresh;
}

static void logResult(const ProtectResult &r) {
  if (r.error[0]) DEBUG_PRINTF("[PROTECT] Echec : %s. Victron entendus : %s\n", r.error, r.seen[0] ? r.seen : "aucun");
  if (r.reading.hasProduct) DEBUG_PRINTF("[PROTECT] Produit 0x%04X\n", (unsigned)r.reading.product);
  if (r.reading.valid()) {
    DEBUG_PRINTF("[PROTECT] Commande %s, sortie %s, entree %.2f V, sortie %.2f V, cause d'arret 0x%X\n",
                 r.reading.switchOn ? "marche" : "ARRET", r.reading.outputOn ? "alimentee" : "COUPEE",
                 r.reading.inputV, r.reading.outputV, (unsigned)r.reading.offReason);
  }
}

ProtectResult readProtect() {
  ProtectResult r;
  ProtectSink sink(r.reading);
  r.error = openAndRead(sink, r);
  victronClose();
  logResult(r);
  return r;
}

ProtectResult applyProtect(VictronCmd cmd) {
  const bool wantOn = cmd == VictronCmd::On;
  ProtectResult r;
  ProtectSink sink(r.reading);
  // Produit et mode relus avant toute ecriture : erreur = aucune ecriture.
  r.error = openAndRead(sink, r);
  if (r.error[0] == '\0' && r.reading.switchOn != wantOn) {
    DEBUG_PRINTF("[PROTECT] Commande : %s de la sortie\n", wantOn ? "MARCHE" : "ARRET");
    victronSetU8(VREG_PROTECT_MODE, wantOn ? PROTECT_MODE_ON : PROTECT_MODE_OFF);
    victronReadAll(sink);
    if (wantOn && r.reading.valid() && r.reading.switchOn && !r.reading.outputOn) waitOutput(r.reading);
    r.error = checkReading(r.reading);
    if (r.error[0] == '\0' && r.reading.switchOn != wantOn) r.error = "unchanged";
  }
  victronClose();
  logResult(r);
  return r;
}
