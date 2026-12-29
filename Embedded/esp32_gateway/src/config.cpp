#include <NimBLEDevice.h>   // BLE_ADDR_PUBLIC
#include "config.h"
#include "root_ca.h"

// Secrets et materiel du bord (cle API, WiFi, batteries, MPPT, BatteryProtect) : include/secrets.h, ignore par git.
#if __has_include("secrets.h")
  #include "secrets.h"
#else
  #warning "include/secrets.h absent : valeurs factices de secrets.example.h utilisees (copier le modele et le remplir)"
  #include "secrets.example.h"
#endif
#ifndef SECRET_SIM_PIN               // secrets.h anterieur a la version LTE-M
  #define SECRET_SIM_PIN ""
#endif
#ifndef SECRET_OTA_PUBLIC_KEY        // secrets.h anterieur a la mise a jour a distance
  #define SECRET_OTA_PUBLIC_KEY ""
#endif

#ifndef SECRET_MPPT_PIN              // secrets.h anterieur au MPPT
  #define SECRET_MPPT_PIN 0
#endif
#ifndef SECRET_MPPT_ADDRESS
  #define SECRET_MPPT_ADDRESS ""
#endif
#ifndef SECRET_PROTECT_PIN           // secrets.h anterieur au BatteryProtect
  #define SECRET_PROTECT_PIN 0
#endif
#ifndef SECRET_PROTECT_ADDRESS
  #define SECRET_PROTECT_ADDRESS ""
#endif
// Pas de valeur par defaut : un firmware sans les vraies batteries n'enverrait plus rien.
#ifndef SECRET_BATTERIES
  #error "Ajouter SECRET_BATTERIES dans include/secrets.h (modele : include/secrets.example.h)"
#endif

// ---------------- A CONFIGURER ----------------
const char* WIFI_SSID     = SECRET_WIFI_SSID;
const char* WIFI_PASSWORD = SECRET_WIFI_PASSWORD;
const char* GSM_APN       = "TM";                 // Things Mobile (sans identifiant ni mot de passe)
const char* GSM_SIM_PIN   = SECRET_SIM_PIN;
const char* SERVER_HOST   = "batteries.thibaultbansha.ovh";
const char* SERVER_PATH   = "/report";
const char* FIRMWARE_PATH = "/firmware";
const char* MPPT_PATH     = "/mppt";
const char* PROTECT_PATH  = "/protect";
// Racines de confiance du serveur (src/root_ca.h). nullptr = aucune verification :
// n'importe qui sur le chemin reseau pourrait lire la cle API et forger des commandes.
const char* SERVER_ROOT_CA = ROOT_CA_BUNDLE;
const char* API_KEY       = SECRET_API_KEY;
const char* OTA_PUBLIC_KEY = SECRET_OTA_PUBLIC_KEY;

const char* MPPT_BLE_ADDRESS = SECRET_MPPT_ADDRESS;
const uint32_t MPPT_PIN      = SECRET_MPPT_PIN;

const char* PROTECT_BLE_ADDRESS = SECRET_PROTECT_ADDRESS;
const uint32_t PROTECT_PIN      = SECRET_PROTECT_PIN;

const BatteryConfig BATTERIES[] = { SECRET_BATTERIES };
const size_t BATTERY_COUNT = sizeof(BATTERIES) / sizeof(BATTERIES[0]);
