/*
 * MPPT Victron SmartSolar en Bluetooth : mesures, arret et remise en marche du chargeur.
 * Protocole non officiel, voir victron_protocol.h. Chaque appel ouvre sa propre connexion
 * et la referme ; un echec est decrit par un code, sans effet sur les batteries.
 */
#pragma once
#include "victron_protocol.h"

struct MpptResult {
  // "" si la lecture a reussi ; sinon un code de MPPT_ERRORS (main.py de l'add-on) :
  // not_configured, not_found, connect, pin, pairing, service, no_answer, unchanged.
  const char*  error;
  MpptReading  reading;      // valable si reading.hasMode
  char         seen[128];    // appareils Victron entendus, si l'adresse n'a pas ete trouvee
  MpptResult() : error("") { seen[0] = '\0'; }
};

// Commande du chargeur renvoyee par le serveur.
enum class ChargerCmd : uint8_t { None, Off, On };

MpptResult readMppt();

// Applique la commande puis relit le MPPT : le resultat porte l'etat reellement relu.
MpptResult applyCharger(ChargerCmd cmd);
