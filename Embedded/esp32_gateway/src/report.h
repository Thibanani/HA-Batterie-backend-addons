/*
 * Echanges HTTPS avec le serveur (add-on Home Assistant), au-dessus de la liaison
 * ouverte par networkConnect(). Le certificat du serveur est verifie par l'ESP32.
 */
#pragma once
#include "types.h"
#include "ota_package.h"
#include "mppt.h"
#include "battery_protect.h"

// Volet "mise a jour a distance" d'un rapport.
struct FirmwareExchange {
  const char* error = "";                  // envoi : derniere erreur "<version>:<code>", "" si aucune
  bool        answered = false;            // reception : le serveur s'est prononce
  char        version[OTA_VERSION_SIZE] = "";  // reception : version a installer, "" si aucune
  uint32_t    size = 0;                    // reception : taille du paquet, en-tete compris
};

// Envoie un rapport ; renvoie true si le serveur a repondu 200.
// cmdOut recoit la commande eventuellement renvoyee par le serveur.
// firmware : nullptr, ou echange a joindre au rapport (premier rapport accepte du cycle).
bool postReport(const BatteryConfig &cfg, const BatteryReading &r, Cmd &cmdOut,
                FirmwareExchange* firmware);

// Envoie le resultat de la lecture du MPPT (mesures ou code d'erreur) ; true si reponse 200.
bool postMppt(const MpptResult &r, VictronCmd &cmdOut);

// Meme chose pour le Smart BatteryProtect.
bool postProtect(const ProtectResult &r, VictronCmd &cmdOut);

// Demande un bloc du paquet de mise a jour, sur la meme connexion que les rapports.
// true si le serveur annonce exactement length octets, a lire ensuite avec firmwareRead().
bool firmwareOpen(const char* version, uint32_t offset, uint32_t length);

// Lit exactement length octets du bloc. false (connexion fermee) si la liaison coupe, reste
// muette pendant HTTP_TIMEOUT_MS, ou si plus de maxMs millisecondes s'ecoulent.
bool firmwareRead(uint8_t* buf, size_t length, uint32_t maxMs);

// Ferme la connexion gardee entre les rapports (inutile avant un deep sleep).
void reportClose();
