/*
 * Smart BatteryProtect Victron en Bluetooth : etat, coupure et remise en marche de la sortie.
 * Meme fonctionnement que le MPPT (mppt.h). Jamais de coupure automatique : seulement a la
 * demande du serveur. Les seuils et le mode de protection ne sont jamais modifies.
 */
#pragma once
#include "victron_ble.h"

struct ProtectResult : VictronResult {
  ProtectReading reading;      // valable si reading.valid()
};

ProtectResult readProtect();

// Applique la commande puis relit l'appareil. Apres une remise en marche, attend que la sortie
// soit alimentee, PROTECT_OUTPUT_WAIT_MS au plus ; une sortie restee coupee (protection,
// interrupteur Remote) n'est pas une erreur.
ProtectResult applyProtect(VictronCmd cmd);
