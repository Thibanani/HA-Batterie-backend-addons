/*
 * Version du firmware : a incrementer avant de preparer une mise a jour a distance.
 * X.Y.Z, chaque nombre de 0 a 999.
 */
#pragma once

#define FIRMWARE_VERSION "1.0.1"

#ifndef OTA_BOARD
  #error "Definir la carte dans platformio.ini : -DOTA_BOARD (lilygo ou esp32dev)"
#endif

// Marqueurs lus dans firmware.bin par tools/paquet_ota.py (voir version.cpp).
extern const char VERSION_MARKER[];
extern const char BOARD_MARKER[];
