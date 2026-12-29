/*
 * PASSERELLE ESP32 — lit la batterie en BLE, remonte les donnees au serveur
 * (add-on Home Assistant) et applique les commandes recues.
 *
 * Cycle execute toutes les CYCLE_INTERVAL_MS :
 *   1. lecture BLE de chaque batterie (connexion, requete de statut, deconnexion)
 *   2. POST /report au serveur pour chaque batterie ; la reponse peut
 *      contenir une commande ("discharge_off" / "discharge_on")
 *   3. si une commande est recue : connexion BLE, ecriture de la commande,
 *      relecture du statut pour verifier, puis nouveau rapport de
 *      confirmation (Home Assistant se met a jour sans attendre le cycle suivant)
 *   4. MPPT Victron : POST /mppt, puis arret / remise en marche du chargeur si demande
 *   5. BatteryProtect Victron : POST /protect, puis coupure / remise en marche de la sortie si demande
 *   6. si le serveur demande une mise a jour : telechargement et installation (ota.h)
 *
 * Organisation du code (src/) :
 *   config.h/.cpp       reglages, reseau, serveur, liste des batteries (A PERSONNALISER)
 *   types.h             structures communes
 *   debug.h             macros de traces serie (mode debug / release)
 *   ble_battery.h/.cpp  dialogue Bluetooth avec le BMS
 *   mppt.h/.cpp         dialogue Bluetooth avec le MPPT Victron
 *   battery_protect.h/.cpp  dialogue Bluetooth avec le Smart BatteryProtect Victron
 *   victron_ble.h/.cpp  session Bluetooth commune aux appareils Victron
 *   victron_protocol.h  messages et registres Victron (sans Arduino, teste sur PC)
 *   network.h           liaison internet (transport TCP), une implementation par
 *                       transport : network_gsm.cpp (LTE-M), network_wifi.cpp (banc)
 *   report.h/.cpp       echanges HTTPS avec le serveur (communs a tous les transports)
 *   ota.h/.cpp          mise a jour a distance : telechargement, essai, retour arriere
 *   ota_package.h/.cpp  en-tete signe des paquets de mise a jour
 *   version.h/.cpp      version du firmware
 *   buffered_client.h   regroupe la requete HTTP en un seul envoi
 *   main.cpp            cycle complet et mise en veille
 *
 * Modes de compilation (voir platformio.ini) :
 *   *-debug    traces serie actives
 *   *-release  aucune trace serie
 *
 * Dependances (declarees dans platformio.ini) : NimBLE-Arduino 2.x, ArduinoJson 6.x.
 */

#include <Arduino.h>
#include <esp_task_wdt.h>
#include "ble_battery.h"
#include "mppt.h"
#include "battery_protect.h"
#include "debug.h"
#include "network.h"
#include "report.h"
#include "ota.h"
#include "config.h"

// Pile de la tache loop() : la negociation TLS (mbedtls) plus HTTP, et en GSM le
// pilote du modem, depassent confortablement les 8 Ko par defaut.
SET_LOOP_TASK_STACK_SIZE(16 * 1024);

// Etat d'une batterie pendant un cycle.
struct BatterySlot {
  BatteryReading reading;
  bool           needsReport;
  Cmd            pending;
  bool           unconfirmed;   // commande appliquee, resultat pas encore accepte par le serveur
  BatterySlot() : needsReport(false), pending(Cmd::None), unconfirmed(false) {}
};

// ---------------- Economie de data : rapport seulement si utile ----------------
// Dernieres valeurs acceptees par le serveur, conservees pendant le deep sleep.
struct SentState {
  bool     valid;
  float    voltage_v;
  float    current_a;
  uint16_t soc;
  uint16_t soh;
  bool     dischargeOff;
};
static RTC_DATA_ATTR SentState g_sent[MAX_BATTERIES];
static RTC_DATA_ATTR uint32_t  g_cyclesSinceReport = 0;

static size_t batteryCount() {
  return BATTERY_COUNT < MAX_BATTERIES ? BATTERY_COUNT : MAX_BATTERIES;
}

static bool changedSinceLastReport(size_t i, const BatteryReading &r) {
  const SentState &s = g_sent[i];
  return !s.valid
      || r.dischargeOff != s.dischargeOff
      || r.soh != s.soh
      || abs((int)r.soc - (int)s.soc) >= REPORT_DELTA_SOC
      || fabsf(r.voltage_v - s.voltage_v) >= REPORT_DELTA_VOLTAGE_V
      || fabsf(r.current_a - s.current_a) >= REPORT_DELTA_CURRENT_A;
}

static void rememberReport(size_t i, const BatteryReading &r) {
  g_sent[i] = { true, r.voltage_v, r.current_a, r.soc, r.soh, r.dischargeOff };
}

// Nombre de cycles entre deux rapports de vie (au moins 1).
static uint32_t heartbeatCycles() {
  uint32_t n = (uint32_t)((uint64_t)REPORT_HEARTBEAT_S * 1000 / CYCLE_INTERVAL_MS);
  return n > 0 ? n : 1;
}

// ---------------- Appareils Victron ----------------
// Lit l'appareil, envoie le resultat, applique la commande eventuelle et la confirme.
// Renvoie false si une commande a ete appliquee sans que le serveur en ait recu le resultat.
template <class Result>
static bool exchangeVictron(Result (*read)(), Result (*apply)(VictronCmd),
                            bool (*post)(const Result&, VictronCmd&)) {
  Result result = read();
  bool confirmed = true;
  for (int round = 0; round < MAX_ROUNDS; round++) {
    VictronCmd cmd = VictronCmd::None;
    if (!post(result, cmd)) return confirmed;
    confirmed = true;
    esp_task_wdt_reset();                  // rapport accepte : cycle non bloque
    if (cmd == VictronCmd::None) break;    // le serveur garde la commande tant qu'elle n'est pas confirmee
    result = apply(cmd);
    confirmed = false;
  }
  return confirmed;
}

static bool exchangeMppt()    { return exchangeVictron(readMppt, applyCharger, postMppt); }
static bool exchangeProtect() { return exchangeVictron(readProtect, applyProtect, postProtect); }

// ---------------- Cycle complet ----------------
// Renvoie true si au moins un rapport a ete accepte par le serveur.
static bool runCycle() {
  const size_t count = batteryCount();
  BatterySlot slots[MAX_BATTERIES];
  g_cyclesSinceReport++;

  // 1. Lecture BLE de chaque batterie
  bool anyValid = false, anyChange = false;
  for (size_t i = 0; i < count; i++) {
    slots[i].reading = readBattery(BATTERIES[i]);
    slots[i].needsReport = slots[i].reading.valid;
    anyValid = anyValid || slots[i].reading.valid;
    anyChange = anyChange || (slots[i].reading.valid && changedSinceLastReport(i, slots[i].reading));
  }

  // Rien a envoyer : la radio reseau n'est pas allumee (energie et data).
  if (!anyValid) {
    DEBUG_PRINTLN("[CYCLE] Aucune batterie lue : reseau non active.");
    return false;
  }
  // Valeurs stables : rapport seulement quand le rapport de vie est du. Les
  // commandes de Home Assistant attendent donc au plus REPORT_HEARTBEAT_S.
  bool heartbeatDue = g_cyclesSinceReport >= heartbeatCycles();
  if (!anyChange && !heartbeatDue && !otaReportDue()) {
    DEBUG_PRINTF("[CYCLE] Valeurs stables : pas d'envoi (rapport de vie dans %u cycle(s)).\n",
                 (unsigned)(heartbeatCycles() - g_cyclesSinceReport));
    return false;
  }
  if (!networkConnect()) {
    DEBUG_PRINTLN("[CYCLE] Pas de reseau : rapports au prochain cycle.");
    return false;
  }

  // 2 et 3. Rapport, puis commande eventuelle, puis rapport de confirmation.
  // Toutes les batteries lues sont envoyees : la connexion TLS est deja payee.
  bool anySent = false;
  FirmwareExchange firmware;        // joint au premier rapport accepte seulement
  firmware.error = otaPendingError();
  for (int round = 0; round < MAX_ROUNDS; round++) {
    bool anyCommand = false;

    for (size_t i = 0; i < count; i++) {
      if (!slots[i].needsReport) continue;
      Cmd cmd = Cmd::None;
      if (postReport(BATTERIES[i], slots[i].reading, cmd, anySent ? nullptr : &firmware)) {
        rememberReport(i, slots[i].reading);
        if (!anySent) otaReportAccepted(firmware);
        anySent = true;
        slots[i].needsReport = false;
        slots[i].unconfirmed = false;
        slots[i].pending = cmd;
        if (cmd != Cmd::None) anyCommand = true;
      }
    }
    if (!anyCommand) break;

    for (size_t i = 0; i < count; i++) {
      if (slots[i].pending == Cmd::None) continue;
      slots[i].reading = applyCommand(BATTERIES[i], slots[i].pending);
      slots[i].pending = Cmd::None;
      slots[i].unconfirmed = true;
      slots[i].needsReport = slots[i].reading.valid;   // rapport de confirmation au tour suivant
    }
  }
  if (anySent) g_cyclesSinceReport = 0;

  // 4 et 5. MPPT puis BatteryProtect, seulement si un rapport est parti : ils ne declenchent
  // jamais d'envoi a eux seuls (les valeurs du MPPT changent sans cesse au soleil). Lus apres
  // les rapports des batteries, qu'un blocage de ce code ne doit pas empecher. Pas a l'essai
  // d'une nouvelle version : si elle etait remplacee par l'ancienne juste apres un arret du
  // chargeur ou de la sortie, plus rien ne pourrait les relancer a distance.
  bool unconfirmed = false;
  if (anySent && !otaOnTrial()) {
    esp_task_wdt_reset();                  // rapport accepte : cycle non bloque
    if (!exchangeMppt())    unconfirmed = true;
    if (!exchangeProtect()) unconfirmed = true;
  }

  // 6. Mise a jour, en dernier : les commandes passent toujours avant.
  for (size_t i = 0; i < count; i++) unconfirmed = unconfirmed || slots[i].unconfirmed;
  if (anySent && !unconfirmed) otaUpdate(firmware);
  return anySent;
}

#define uS_TO_mS_FACTOR 1000ULL

// ---------------- Veille et surveillance ----------------
[[noreturn]] static void goToSleep() {
  DEBUG_PRINTF("Prochain cycle dans %u s\n", (unsigned)(CYCLE_INTERVAL_MS / 1000));
  DEBUG_FLUSH();
  esp_sleep_enable_timer_wakeup(CYCLE_INTERVAL_MS * uS_TO_mS_FACTOR);
  esp_deep_sleep_start();
}

// Un cycle bloque (pile BLE, reseau...) ne doit pas garder l'ESP32 eveille et
// vider la batterie : au-dela de MAX_CYCLE_DURATION_S, le watchdog redemarre la carte.
static void armCycleWatchdog() {
  esp_task_wdt_init(MAX_CYCLE_DURATION_S, true);   // true : redemarrage a l'expiration
  esp_task_wdt_add(NULL);                          // surveille la tache de setup() / loop()
}

static bool lastResetWasAbnormal() {
  switch (esp_reset_reason()) {
    case ESP_RST_TASK_WDT:
    case ESP_RST_INT_WDT:
    case ESP_RST_WDT:
    case ESP_RST_PANIC:
    case ESP_RST_BROWNOUT:
      return true;
    default:
      return false;
  }
}

void setup() {
  DEBUG_BEGIN(115200);
  DEBUG_PRINTLN();
  DEBUG_PRINTLN("=== Passerelle ESP32 <-> batterie BLE <-> serveur ===");
  armCycleWatchdog();
  otaBegin();

  // Apres un blocage, un plantage ou une baisse de tension, on attend le cycle
  // suivant au lieu de recommencer aussitot (pas de boucle de redemarrages).
  // Sauf a l'essai d'une nouvelle version : pas de deep sleep avant validation.
  if (!otaOnTrial() && lastResetWasAbnormal()) {
    DEBUG_PRINTF("[CYCLE] Redemarrage anormal (raison %d) : cycle saute.\n", (int)esp_reset_reason());
    networkStop();   // le modem a pu rester allume par le cycle interrompu
    goToSleep();
  }

  // Le reseau n'est plus allume ici : seulement apres les lectures BLE,
  // et uniquement s'il y a quelque chose a envoyer (voir runCycle).
  bleInit();
}

void loop() {
  DEBUG_PRINTLN("\n--- Nouveau cycle ---");
  bool reported = runCycle();
  if (otaOnTrial()) reportClose();         // sans deep sleep, la connexion survivrait au modem
  networkStop();
  if (otaEndOfCycle(reported)) return;     // essai non concluant : nouveau cycle sans deep sleep
  goToSleep();
}
