/*
 * Mise a jour a distance du firmware (ARCHITECTURE.md, paragraphe 8).
 *
 * Trois phases, dont l'etat survit aux veilles et aux redemarrages (NVS) :
 *   telechargement  par blocs, repris au cycle suivant si la liaison coupe
 *   essai           nouvelle version demarree mais pas validee : JAMAIS de deep sleep, car
 *                   le bootloader n'y verifie pas l'etat de l'image (pas de retour arriere)
 *   probation       version validee, encore remplacable par l'ancienne si elle devient muette
 */
#pragma once
#include "report.h"

// A appeler en tout debut de setup() : reconnait un essai ou un retour arriere, compte le
// reveil pendant la probation. Peut redemarrer la carte sur l'ancienne version.
void otaBegin();

// Version a l'essai : ne pas mettre la carte en deep sleep.
bool otaOnTrial();

// true si un rapport doit partir a ce cycle meme si les valeurs sont stables.
bool otaReportDue();

// Derniere erreur a joindre au rapport ("" si aucune).
const char* otaPendingError();

// A appeler apres un rapport accepte qui portait cet echange.
void otaReportAccepted(const FirmwareExchange& firmware);

// Telecharge et installe la version demandee par le serveur. Redemarre la carte si le paquet
// est complet et valide, sinon rend la main (erreur a rapporter, ou reprise au prochain cycle).
void otaUpdate(const FirmwareExchange& firmware);

// A appeler en fin de cycle, reseau coupe. Renvoie true s'il faut refaire un cycle sans
// deep sleep (essai en cours) ; peut redemarrer la carte sur l'ancienne version.
bool otaEndOfCycle(bool reportAccepted);
