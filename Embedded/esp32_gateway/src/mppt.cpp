/*
 * Module MPPT : voir mppt.h.
 */
#include <Arduino.h>
#include "mppt.h"
#include "debug.h"
#include "config.h"

// Instance du chargeur dans l'appareil : 3 d'apres les essais publies, 0 en repli.
static const uint8_t  INSTANCES[] = { 3, 0 };
static const uint16_t REGS[] = {
  VREG_DEVICE_MODE, VREG_DEVICE_STATE, VREG_PANEL_VOLTAGE,
  VREG_PANEL_POWER, VREG_BATTERY_VOLTAGE, VREG_BATTERY_CURRENT,
};
static RTC_DATA_ATTR bool g_pinRejected = false;

static const VictronDevice DEVICE = {
  "MPPT", MPPT_BLE_ADDRESS, MPPT_PIN,
  INSTANCES, sizeof(INSTANCES) / sizeof(INSTANCES[0]),
  REGS, sizeof(REGS) / sizeof(REGS[0]),
  &g_pinRejected,
  false,
};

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
  ReadingSink<MpptReading> sink(r.reading);
  r.error = victronOpen(DEVICE, sink, r);
  victronClose();
  logResult(r);
  return r;
}

MpptResult applyCharger(VictronCmd cmd) {
  const bool wantOff = cmd == VictronCmd::Off;
  MpptResult r;
  ReadingSink<MpptReading> sink(r.reading);
  r.error = victronOpen(DEVICE, sink, r);
  if (r.error[0] == '\0' && !r.reading.isCharger()) r.error = "model";   // adresses inversees ?
  if (r.error[0] == '\0' && r.reading.isOff() != wantOff) {
    DEBUG_PRINTF("[MPPT] Commande : %s du chargeur\n", wantOff ? "ARRET" : "MARCHE");
    victronSetU8(VREG_DEVICE_MODE, wantOff ? VIC_MODE_OFF : VIC_MODE_ON);
    if (!victronReadAll(sink)) r.error = "no_answer";
    else if (r.reading.isOff() != wantOff) r.error = "unchanged";
  }
  victronClose();
  logResult(r);
  return r;
}
