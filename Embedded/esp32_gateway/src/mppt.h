/*
 * MPPT Victron SmartSolar en Bluetooth : mesures, arret et remise en marche du chargeur.
 * Protocole non officiel, voir victron_protocol.h. Chaque appel ouvre sa propre connexion
 * et la referme ; un echec est decrit par un code, sans effet sur les batteries.
 */
#pragma once
#include "victron_ble.h"

struct MpptResult : VictronResult {
  MpptReading reading;      // valable si reading.hasMode
};

MpptResult readMppt();

// Applique la commande puis relit le MPPT : le resultat porte l'etat reellement relu.
MpptResult applyCharger(VictronCmd cmd);
