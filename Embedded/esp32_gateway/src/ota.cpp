/*
 * Mise a jour a distance du firmware : voir ota.h.
 */
#include <Arduino.h>
#include <Preferences.h>
#include <esp_ota_ops.h>
#include <esp_partition.h>
#include <esp_task_wdt.h>
#include <mbedtls/md.h>
#include "ota.h"
#include "network.h"
#include "version.h"
#include "debug.h"
#include "config.h"

static const size_t SECTOR_SIZE = 4096;   // effacement minimal de la flash
static_assert(OTA_CHUNK_SIZE % SECTOR_SIZE == 0, "OTA_CHUNK_SIZE : multiple de 4096");

// Le coeur Arduino valide d'office toute nouvelle version avant setup(), sauf si cette
// fonction (definie "faible" dans esp32-hal-misc.c) renvoie true : c'est otaEndOfCycle() qui valide.
extern "C" bool verifyRollbackLater() { return true; }

// ---------------- Etat ----------------
// Cles NVS. Le format est relu par l'ancienne version apres un retour arriere : ne pas
// changer le sens d'une cle existante.
static const char* NVS_NAMESPACE = "ota";
static const char* KEY_HEADER    = "header";    // en-tete du paquet en cours (160 octets)
static const char* KEY_POSITION  = "position";  // octets de l'image deja ecrits
static const char* KEY_SESSIONS  = "sessions";  // cycles de telechargement utilises
static const char* KEY_TRIAL     = "trial";     // version installee, pas encore validee
static const char* KEY_ERROR     = "error";     // "<version>:<code>" a rapporter
static const char* KEY_PROBATION = "probation"; // struct Probation

struct Probation {
  char     version[OTA_VERSION_SIZE];
  uint32_t silenceS;       // duree des reveils depuis le dernier rapport accepte
  uint32_t reports;        // cycles avec rapport accepte
};

static Preferences g_prefs;
static bool        g_onTrial     = false;
static uint32_t    g_trialCycles = 0;
static bool        g_downloading = false;
static Probation   g_probation   = {};          // version vide : pas de probation
static char        g_error[OTA_VERSION_SIZE + 16] = "";
static uint8_t     g_buf[SECTOR_SIZE];

static void removeKey(const char* key) {
  if (g_prefs.isKey(key)) g_prefs.remove(key);
}

static bool onProbation() { return g_probation.version[0] != '\0'; }

static void endProbation() {
  g_probation = {};
  removeKey(KEY_PROBATION);
}

static void startProbation() {
  strcpy(g_probation.version, FIRMWARE_VERSION);
  g_probation.silenceS = 0;
  g_probation.reports  = 0;
  g_prefs.putBytes(KEY_PROBATION, &g_probation, sizeof(g_probation));
}

static void forgetDownload() {
  g_downloading = false;
  removeKey(KEY_HEADER);
  removeKey(KEY_POSITION);
  removeKey(KEY_SESSIONS);
}

static void setError(const char* version, const char* code) {
  snprintf(g_error, sizeof(g_error), "%s:%s", version, code);
  g_prefs.putString(KEY_ERROR, g_error);
  DEBUG_PRINTF("[OTA] Echec de la mise a jour : %s\n", g_error);
}

// Erreur definitive : la mise a jour est abandonnee et le serveur en est averti.
static void failUpdate(const char* version, const char* code) {
  setError(version, code);
  forgetDownload();
}

// ---------------- Demarrage, essai et probation ----------------
// Redemarre sur l'ancienne version, qui reconnaitra l'echec grace a KEY_TRIAL.
// Ne rend la main que si l'ancienne version n'est plus utilisable.
static void rollback() {
  DEBUG_PRINTLN("[OTA] Retour a l'ancienne version.");
  DEBUG_FLUSH();
  if (esp_ota_check_rollback_is_possible()) {
    g_prefs.putString(KEY_TRIAL, FIRMWARE_VERSION);
    esp_ota_mark_app_invalid_rollback_and_reboot();
  }
  DEBUG_PRINTLN("[OTA] Retour impossible : version actuelle gardee.");
  removeKey(KEY_TRIAL);
}

static void countSilence() {
  // Un redemarrage hors veille (plantage) compte peu : la veille qui le suit comptera.
  // Il compte quand meme, pour sortir aussi d'une boucle de redemarrages sans veille.
  g_probation.silenceS += esp_reset_reason() == ESP_RST_DEEPSLEEP ? CYCLE_INTERVAL_MS / 1000 : 60;
  g_prefs.putBytes(KEY_PROBATION, &g_probation, sizeof(g_probation));
  if (g_probation.silenceS < OTA_FALLBACK_SILENCE_S) return;
  DEBUG_PRINTLN("[OTA] Aucun rapport accepte depuis trop longtemps.");
  endProbation();          // avant le retour : une seule tentative
  rollback();
}

void otaBegin() {
  // Reference reelle aux marqueurs : sans elle, l'editeur de liens les supprimerait.
  asm volatile("" : : "r"(VERSION_MARKER), "r"(BOARD_MARKER));

  g_prefs.begin(NVS_NAMESPACE);
  g_downloading = g_prefs.isKey(KEY_SESSIONS);
  if (g_prefs.isKey(KEY_ERROR)) g_prefs.getString(KEY_ERROR, g_error, sizeof(g_error));

  esp_ota_img_states_t state;
  g_onTrial = esp_ota_get_state_partition(esp_ota_get_running_partition(), &state) == ESP_OK
           && state == ESP_OTA_IMG_PENDING_VERIFY;
  DEBUG_PRINTF("[OTA] Version %s (%s)%s\n", FIRMWARE_VERSION, OTA_BOARD, g_onTrial ? " a l'essai" : "");
  if (g_onTrial) return;

  if (g_prefs.isKey(KEY_TRIAL)) {
    char trial[OTA_VERSION_SIZE] = "";
    g_prefs.getString(KEY_TRIAL, trial, sizeof(trial));
    if (strcmp(trial, FIRMWARE_VERSION) == 0) {
      startProbation();                 // coupure entre la validation et l'ecriture en NVS
    } else {
      setError(trial, "rollback");      // l'essai a echoue : ancienne version de retour
    }
    g_prefs.remove(KEY_TRIAL);
  }

  if (!g_prefs.isKey(KEY_PROBATION)) return;
  g_prefs.getBytes(KEY_PROBATION, &g_probation, sizeof(g_probation));
  if (strcmp(g_probation.version, FIRMWARE_VERSION) == 0) {
    countSilence();
  } else {
    endProbation();                     // probation d'une autre version : sans objet
  }
}

bool otaOnTrial() { return g_onTrial; }

bool otaEndOfCycle(bool reportAccepted) {
  if (!g_onTrial) {
    if (reportAccepted && onProbation()) {
      g_probation.silenceS = 0;
      if (++g_probation.reports >= OTA_PROBATION_REPORTS) {
        DEBUG_PRINTLN("[OTA] Periode probatoire terminee.");
        endProbation();
      } else {
        g_prefs.putBytes(KEY_PROBATION, &g_probation, sizeof(g_probation));
      }
    }
    return false;
  }

  if (!reportAccepted) {
    if (++g_trialCycles < OTA_TRIAL_CYCLES) {
      DEBUG_PRINTF("[OTA] Essai %u / %u sans rapport accepte.\n",
                   (unsigned)g_trialCycles, (unsigned)OTA_TRIAL_CYCLES);
      esp_task_wdt_reset();
      delay(OTA_TRIAL_RETRY_S * 1000);
      esp_task_wdt_reset();
      return true;
    }
    rollback();                         // ne revient que si l'ancienne version est inutilisable
  }

  esp_ota_mark_app_valid_cancel_rollback();
  g_onTrial = false;
  if (reportAccepted) {
    DEBUG_PRINTLN("[OTA] Nouvelle version validee.");
    startProbation();
  }
  removeKey(KEY_TRIAL);
  return false;
}

// ---------------- Echange avec le serveur ----------------
bool otaReportDue() { return g_onTrial || g_downloading || g_error[0] != '\0'; }

const char* otaPendingError() { return g_error; }

void otaReportAccepted(const FirmwareExchange& firmware) {
  if (g_error[0] != '\0') {
    g_error[0] = '\0';
    removeKey(KEY_ERROR);
  }
  if (g_downloading && firmware.answered && firmware.version[0] == '\0') {
    DEBUG_PRINTLN("[OTA] Mise a jour annulee par le serveur.");
    forgetDownload();
  }
}

// ---------------- Telechargement ----------------
static uint32_t remainingMs(uint32_t start) {
  uint32_t elapsed = millis() - start;
  return elapsed < OTA_MAX_DURATION_S * 1000 ? OTA_MAX_DURATION_S * 1000 - elapsed : 0;
}

static bool imageHashValid(const esp_partition_t* part, const OtaHeader& header) {
  uint8_t hash[32];
  mbedtls_md_context_t md;
  mbedtls_md_init(&md);
  bool ok = mbedtls_md_setup(&md, mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), 0) == 0
         && mbedtls_md_starts(&md) == 0;
  for (uint32_t pos = 0; ok && pos < header.imageSize; pos += SECTOR_SIZE) {
    size_t n = min((size_t)(header.imageSize - pos), SECTOR_SIZE);
    ok = esp_partition_read(part, pos, g_buf, n) == ESP_OK && mbedtls_md_update(&md, g_buf, n) == 0;
  }
  ok = ok && mbedtls_md_finish(&md, hash) == 0;
  mbedtls_md_free(&md);
  return ok && memcmp(hash, header.sha256, sizeof(hash)) == 0;
}

// Image complete : verification, puis redemarrage sur la nouvelle version.
static void install(const esp_partition_t* part, const OtaHeader& header) {
  if (!imageHashValid(part, header)) {
    failUpdate(header.version, "hash");
    return;
  }
  // Version a l'essai notee avant de changer de partition : si le courant coupe entre les
  // deux, l'echec est rapporte au lieu de tout telecharger de nouveau en boucle.
  if (g_prefs.putString(KEY_TRIAL, header.version) == 0) {
    failUpdate(header.version, "flash");
    return;
  }
  if (esp_ota_set_boot_partition(part) != ESP_OK) {   // verifie aussi le format de l'image
    removeKey(KEY_TRIAL);
    failUpdate(header.version, "boot");
    return;
  }
  forgetDownload();
  DEBUG_PRINTF("[OTA] Version %s installee : redemarrage.\n", header.version);
  DEBUG_FLUSH();
  networkStop();
  esp_restart();
}

void otaUpdate(const FirmwareExchange& firmware) {
  if (g_onTrial || firmware.version[0] == '\0') return;
  if (OTA_PUBLIC_KEY[0] == '\0') {
    failUpdate(firmware.version, "no_key");
    return;
  }
  uint32_t start    = millis();
  uint32_t sessions = g_prefs.getUInt(KEY_SESSIONS, 0) + 1;
  if (sessions > OTA_MAX_SESSIONS) {
    failUpdate(firmware.version, "download");
    return;
  }
  if (g_prefs.putUInt(KEY_SESSIONS, sessions) == 0) {   // sans NVS, le nombre d'essais serait illimite
    failUpdate(firmware.version, "flash");
    return;
  }
  g_downloading = true;
  esp_task_wdt_reset();                 // un rapport vient d'etre accepte : cycle non bloque

  // 1. En-tete, controle avant de telecharger (et d'ecrire) quoi que ce soit d'autre.
  uint8_t   raw[OTA_HEADER_SIZE];
  OtaHeader header;
  if (!firmwareOpen(firmware.version, 0, sizeof(raw))
      || !firmwareRead(raw, sizeof(raw), remainingMs(start))) return;
  const esp_partition_t* part = esp_ota_get_next_update_partition(NULL);
  const char* error = otaCheckHeader(raw, OTA_PUBLIC_KEY, OTA_BOARD, FIRMWARE_VERSION,
                                     part != nullptr ? part->size : 0, header);
  // Paquet signe, mais pas celui que le serveur a annonce.
  if (error == nullptr && (strcmp(header.version, firmware.version) != 0
                           || header.imageSize != firmware.size - OTA_HEADER_SIZE)) error = "header";
  if (error != nullptr) {
    failUpdate(firmware.version, error);
    return;
  }

  // 2. Meme paquet qu'au cycle precedent : reprise ; sinon depart de zero.
  uint8_t  saved[OTA_HEADER_SIZE] = {};
  uint32_t pos = 0;
  if (g_prefs.isKey(KEY_HEADER)) g_prefs.getBytes(KEY_HEADER, saved, sizeof(saved));
  if (memcmp(saved, raw, sizeof(raw)) == 0) {
    pos = g_prefs.getUInt(KEY_POSITION, 0);
  } else {
    // En-tete en dernier : c'est lui qui rend la position valable.
    if (g_prefs.putUInt(KEY_POSITION, 0) == 0 || g_prefs.putUInt(KEY_SESSIONS, 1) == 0
        || g_prefs.putBytes(KEY_HEADER, raw, sizeof(raw)) != sizeof(raw)) {
      failUpdate(header.version, "flash");   // sinon : nouveau depart a chaque cycle, sans limite
      return;
    }
  }
  if (onProbation()) endProbation();    // l'ancienne version va etre ecrasee
  DEBUG_PRINTF("[OTA] Version %s : %u octets, depart a %u (cycle %u).\n", header.version,
               (unsigned)header.imageSize, (unsigned)pos, (unsigned)sessions);

  // 3. Blocs. Le modem ne livre des octets que sur demande : rien n'arrive sur l'UART
  // pendant l'ecriture en flash, qui bloque les interruptions.
  while (pos < header.imageSize) {
    uint32_t chunk = min(header.imageSize - pos, OTA_CHUNK_SIZE);
    if (remainingMs(start) == 0) {
      DEBUG_PRINTF("[OTA] Duree maximale atteinte a %u octets : suite au prochain cycle.\n", (unsigned)pos);
      return;
    }
    if (!firmwareOpen(firmware.version, OTA_HEADER_SIZE + pos, chunk)) return;
    for (uint32_t done = 0; done < chunk; done += SECTOR_SIZE) {
      size_t n = min((size_t)(chunk - done), SECTOR_SIZE);
      if (!firmwareRead(g_buf, n, remainingMs(start))) return;
      if (esp_partition_erase_range(part, pos + done, SECTOR_SIZE) != ESP_OK
          || esp_partition_write(part, pos + done, g_buf, n) != ESP_OK) {
        failUpdate(header.version, "flash");
        return;
      }
      esp_task_wdt_reset();             // progres reel seulement
    }
    pos += chunk;
    g_prefs.putUInt(KEY_POSITION, pos);
  }
  install(part, header);
}
