// Programme PC de test_ota_package.py : appelle le module de la passerelle tel quel.
//   ota_check paquet <fichier.ota> <cle publique> <carte> <version en service> <taille max>
//   ota_check version <a> [<b>]
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include "../src/ota_package.h"

int main(int argc, char** argv) {
  if (argc == 7 && strcmp(argv[1], "paquet") == 0) {
    uint8_t raw[OTA_HEADER_SIZE];
    FILE* f = fopen(argv[2], "rb");
    if (f == nullptr || fread(raw, 1, sizeof(raw), f) != sizeof(raw)) return 2;
    fclose(f);
    OtaHeader h;
    const char* error = otaCheckHeader(raw, argv[3], argv[4], argv[5], strtoul(argv[6], nullptr, 10), h);
    if (error != nullptr) {
      puts(error);
      return 0;
    }
    printf("ok %s %s %u ", h.version, h.board, (unsigned)h.imageSize);
    for (uint8_t b : h.sha256) printf("%02x", b);
    puts("");
    return 0;
  }
  if (argc == 3 && strcmp(argv[1], "version") == 0) {
    puts(otaVersionValid(argv[2]) ? "valide" : "invalide");
    return 0;
  }
  if (argc == 4 && strcmp(argv[1], "version") == 0) {
    int c = otaCompareVersions(argv[2], argv[3]);
    puts(c < 0 ? "<" : c > 0 ? ">" : "=");
    return 0;
  }
  return 2;
}
