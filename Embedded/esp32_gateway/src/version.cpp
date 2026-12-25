#include "version.h"

// "used" ne protege que du compilateur : l'editeur de liens (--gc-sections) ne les
// garde que parce que otaBegin() les reference.
const char VERSION_MARKER[] __attribute__((used)) = "HABGW_VERSION=" FIRMWARE_VERSION ";";
const char BOARD_MARKER[]   __attribute__((used)) = "HABGW_BOARD=" OTA_BOARD ";";
