/*
 * En-tete des paquets de mise a jour (.ota) : analyse et verification.
 * Format : ARCHITECTURE.md, paragraphe 8.1 ; produit par tools/paquet_ota.py.
 *
 * Aucune dependance Arduino ni ESP-IDF (mbedtls et libc seulement) : ce module est
 * aussi compile et teste sur PC (tests/test_ota_package.py).
 */
#pragma once
#include <stddef.h>
#include <stdint.h>

static const size_t OTA_HEADER_SIZE  = 160;
static const size_t OTA_VERSION_SIZE = 32;    // zero final compris
static const size_t OTA_BOARD_SIZE   = 16;    // zero final compris

struct OtaHeader {
  uint32_t imageSize;
  char     version[OTA_VERSION_SIZE];
  char     board[OTA_BOARD_SIZE];
  uint8_t  sha256[32];
};

// Version "X.Y.Z" stricte : trois nombres de 0 a 999, sans zero inutile en tete.
bool otaVersionValid(const char* version);

// < 0, 0 ou > 0 selon que a est inferieure, egale ou superieure a b (versions valides).
int otaCompareVersions(const char* a, const char* b);

// Controle un en-tete, dans l'ordre : format, signature, carte, version strictement
// superieure a currentVersion, taille <= maxImageSize. publicKeyHex : point P-256 non
// compresse (130 caracteres hexadecimaux). Renvoie nullptr si tout est bon (out est alors
// rempli), sinon le code d'erreur : "header", "signature", "board", "version", "space".
const char* otaCheckHeader(const uint8_t raw[OTA_HEADER_SIZE], const char* publicKeyHex,
                           const char* board, const char* currentVersion,
                           size_t maxImageSize, OtaHeader& out);
