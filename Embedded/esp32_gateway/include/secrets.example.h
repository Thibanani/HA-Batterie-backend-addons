/*
 * MODELE des secrets de la passerelle (versionne, valeurs factices).
 *
 * Copier ce fichier en include/secrets.h et y mettre les vraies valeurs :
 * secrets.h est ignore par git et ne doit jamais etre commite.
 * Tant que secrets.h n'existe pas, la compilation utilise ce modele et
 * affiche un avertissement.
 */
#pragma once

// WiFi : utilise seulement par les environnements esp32dev-* (banc de test).
#define SECRET_WIFI_SSID     "TON_WIFI"
#define SECRET_WIFI_PASSWORD "TON_MOT_DE_PASSE"

// Code PIN de la carte SIM ("" si desactive, cas par defaut des SIM Things Mobile).
// Un code refuse n'est pas retente avant un redemarrage complet (protection PUK).
#define SECRET_SIM_PIN       ""

// Identique a l'option "api_key" de l'add-on Home Assistant.
// Generer une valeur longue et aleatoire, par exemple :
//   python -c "import secrets; print(secrets.token_urlsafe(32))"
#define SECRET_API_KEY       "TON_API_KEY"

// Mise a jour a distance : cle publique qui verifie les paquets .ota ("" = desactivee).
// Ligne complete affichee par : python tools/paquet_ota.py cle
#define SECRET_OTA_PUBLIC_KEY ""

// MPPT Victron : code PIN Bluetooth demande par VictronConnect. Ecrire le nombre SANS
// zero au debut : 012345 s'ecrit 12345, et 000000 s'ecrit 0.
#define SECRET_MPPT_PIN 0

// Adresse Bluetooth du MPPT. Vide : la passerelle ne se connecte a aucun MPPT, mais envoie
// a Home Assistant le nom et l'adresse des appareils Victron qu'elle entend.
#define SECRET_MPPT_ADDRESS ""

// Smart BatteryProtect Victron : son propre code PIN Bluetooth, ecrit comme celui du MPPT
// (SANS zero au debut : 012345 s'ecrit 12345, et 000000 s'ecrit 0).
#define SECRET_PROTECT_PIN 0

// Adresse Bluetooth du BatteryProtect. Vide : aucune connexion, mais le nom et l'adresse des
// appareils Victron entendus sont envoyes a Home Assistant.
// Le 12 V de la passerelle doit etre pris AVANT le BatteryProtect (cote batteries) : sur sa
// sortie, une coupure eteindrait la passerelle et plus rien ne pourrait la rallumer a distance.
#define SECRET_PROTECT_ADDRESS ""

// Batteries : { adresse Bluetooth en MAJUSCULES, type d'adresse, identifiant }.
// L'identifiant est l'"id" de la batterie dans l'option "batteries" de l'add-on.
// Une ligne par batterie, 4 au plus. Chaque ligne sauf la derniere finit par ", \" sans
// rien apres le "\", et sans commentaire dans la liste.
#define SECRET_BATTERIES \
  { "AA:BB:CC:DD:EE:01", BLE_ADDR_PUBLIC, "AA:BB:CC:DD:EE:FF" }, \
  { "AA:BB:CC:DD:EE:02", BLE_ADDR_PUBLIC, "11:22:33:44:55:66" }
