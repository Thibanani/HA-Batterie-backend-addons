/*
 * En-tete des paquets de mise a jour : voir ota_package.h.
 */
#include "ota_package.h"
#include <string.h>
#include <mbedtls/ecdsa.h>
#include <mbedtls/md.h>

static const char     MAGIC[]           = "HABGWOTA";
static const uint32_t FORMAT_VERSION    = 1;
static const size_t   SIGNED_SIZE       = 96;    // octets couverts par la signature
static const size_t   PUBLIC_KEY_SIZE   = 65;    // 04 || X || Y

// ---------------- Versions ----------------
static bool parseVersion(const char* s, int parts[3]) {
  for (int i = 0; i < 3; i++) {
    int digits = 0;
    parts[i] = 0;
    while (*s >= '0' && *s <= '9') {
      if (++digits > 3 || (digits > 1 && parts[i] == 0)) return false;   // "1000", "01"
      parts[i] = parts[i] * 10 + (*s++ - '0');
    }
    if (digits == 0) return false;
    if (*s++ != (i < 2 ? '.' : '\0')) return false;
  }
  return true;
}

bool otaVersionValid(const char* version) {
  int parts[3];
  return parseVersion(version, parts);
}

int otaCompareVersions(const char* a, const char* b) {
  int pa[3], pb[3];
  parseVersion(a, pa);
  parseVersion(b, pb);
  for (int i = 0; i < 3; i++) {
    if (pa[i] != pb[i]) return pa[i] - pb[i];
  }
  return 0;
}

// ---------------- Lecture des champs ----------------
static uint32_t readU32(const uint8_t* p) {
  return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

// Texte complete par des octets nuls : au moins un, et rien apres le premier.
static bool readText(const uint8_t* p, size_t size, char* out) {
  size_t len = strnlen((const char*)p, size);
  if (len == 0 || len == size) return false;
  for (size_t i = len; i < size; i++) {
    if (p[i] != 0) return false;
  }
  memcpy(out, p, size);
  return true;
}

// ---------------- Signature ----------------
static int hexDigit(char c) {
  if (c >= '0' && c <= '9') return c - '0';
  if (c >= 'a' && c <= 'f') return c - 'a' + 10;
  return -1;
}

static bool parsePublicKey(const char* hex, uint8_t key[PUBLIC_KEY_SIZE]) {
  if (strlen(hex) != 2 * PUBLIC_KEY_SIZE) return false;
  for (size_t i = 0; i < PUBLIC_KEY_SIZE; i++) {
    int hi = hexDigit(hex[2 * i]), lo = hexDigit(hex[2 * i + 1]);
    if (hi < 0 || lo < 0) return false;
    key[i] = (uint8_t)(hi << 4 | lo);
  }
  return true;
}

static bool signatureValid(const uint8_t raw[OTA_HEADER_SIZE], const char* publicKeyHex) {
  uint8_t key[PUBLIC_KEY_SIZE], hash[32];
  if (!parsePublicKey(publicKeyHex, key)) return false;
  if (mbedtls_md(mbedtls_md_info_from_type(MBEDTLS_MD_SHA256), raw, SIGNED_SIZE, hash) != 0) return false;

  mbedtls_ecp_group group;
  mbedtls_ecp_point point;
  mbedtls_mpi r, s;
  mbedtls_ecp_group_init(&group);
  mbedtls_ecp_point_init(&point);
  mbedtls_mpi_init(&r);
  mbedtls_mpi_init(&s);
  bool ok = mbedtls_ecp_group_load(&group, MBEDTLS_ECP_DP_SECP256R1) == 0
         && mbedtls_ecp_point_read_binary(&group, &point, key, sizeof(key)) == 0
         && mbedtls_ecp_check_pubkey(&group, &point) == 0
         && mbedtls_mpi_read_binary(&r, raw + SIGNED_SIZE, 32) == 0
         && mbedtls_mpi_read_binary(&s, raw + SIGNED_SIZE + 32, 32) == 0
         && mbedtls_ecdsa_verify(&group, hash, sizeof(hash), &point, &r, &s) == 0;
  mbedtls_mpi_free(&s);
  mbedtls_mpi_free(&r);
  mbedtls_ecp_point_free(&point);
  mbedtls_ecp_group_free(&group);
  return ok;
}

// ---------------- Controle complet ----------------
const char* otaCheckHeader(const uint8_t raw[OTA_HEADER_SIZE], const char* publicKeyHex,
                           const char* board, const char* currentVersion,
                           size_t maxImageSize, OtaHeader& out) {
  if (memcmp(raw, MAGIC, 8) != 0 || readU32(raw + 8) != FORMAT_VERSION) return "header";
  // Rien d'autre n'est interprete avant la verification de la signature.
  if (!signatureValid(raw, publicKeyHex)) return "signature";

  out.imageSize = readU32(raw + 12);
  memcpy(out.sha256, raw + 64, sizeof(out.sha256));
  if (out.imageSize == 0
      || !readText(raw + 16, OTA_VERSION_SIZE, out.version) || !otaVersionValid(out.version)
      || !readText(raw + 48, OTA_BOARD_SIZE, out.board)) return "header";

  if (strcmp(out.board, board) != 0) return "board";
  if (otaCompareVersions(out.version, currentVersion) <= 0) return "version";
  if (out.imageSize > maxImageSize) return "space";
  return nullptr;
}
