/*
 * Session Bluetooth (GATT) avec un appareil Victron, commune au MPPT (mppt.cpp) et au
 * BatteryProtect (battery_protect.cpp) : recherche par adresse, appairage par code PIN,
 * ouverture, envoi, reception, fermeture. Protocole non officiel, voir victron_protocol.h.
 *
 * Une seule session a la fois, toujours refermee par victronClose().
 */
#pragma once
#include "victron_protocol.h"

// Ce qui distingue un appareil d'un autre.
struct VictronDevice {
  const char*     name;            // pour les traces
  const char*     address;         // "" = pas encore connue : aucune connexion
  uint32_t        pin;
  const uint8_t*  instances;       // essayees dans l'ordre jusqu'a une reponse
  uint8_t         instanceCount;
  const uint16_t* regs;            // registres d'une lecture complete
  uint8_t         regCount;        // VICTRON_MAX_REGS au plus
  bool*           pinRejected;     // en memoire RTC, propre a l'appareil
  // Ouverture stricte (BatteryProtect), dans l'ordre du projet victron-lorable-remote :
  // caracteristique de controle lue AVANT les abonnements, attente du premier credit d'envoi,
  // credits de reception rendus, un registre par demande. Le MPPT, valide sur le vrai
  // materiel sans cela, garde son ouverture.
  bool            strict;
};
static const uint8_t VICTRON_MAX_REGS = 23;   // limite de vicGet()

// Commande renvoyee par le serveur : arret ou marche de l'appareil.
enum class VictronCmd : uint8_t { None, Off, On };

// Partie commune des resultats.
struct VictronResult {
  // "" si la lecture a reussi ; sinon un code connu de l'add-on (MPPT_ERRORS de main.py) :
  // not_configured, not_found, connect, pin, pairing, service, no_answer, unchanged, model.
  const char* error;
  char        seen[128];           // appareils Victron entendus, si l'adresse n'a pas ete trouvee
  // En cas d'echec : etapes et debut des paquets recus, "<etape><dixiemes de s>:<hexa>", pour
  // comprendre a distance. Etapes : S appairage reussi, I controle lu, N abonnements faits,
  // C paquet de controle, D donnees, E code d'erreur NimBLE. Jamais le code PIN.
  char        detail[200];
  VictronResult() : error("") { seen[0] = detail[0] = '\0'; }
};

// Destination des valeurs recues.
struct VictronSink {
  virtual void clear() = 0;
  virtual void apply(const VicMessage &m) = 0;
  virtual bool complete() const = 0;     // plus rien a attendre
  virtual bool answered() const = 0;     // l'essentiel est recu
};

template <class Reading>
struct ReadingSink : VictronSink {
  Reading &r;
  explicit ReadingSink(Reading &reading) : r(reading) {}
  void clear() override { r = Reading(); }
  void apply(const VicMessage &m) override { vicApply(m, r); }
  bool complete() const override { return r.complete(); }
  bool answered() const override { return r.answered(); }
};

// Ouvre la session et fait une premiere lecture. Renvoie "" si l'appareil a repondu, sinon le
// code d'erreur. Appeler victronClose() dans tous les cas.
const char* victronOpen(const VictronDevice &device, VictronSink &sink, VictronResult &result);
void        victronClose();
bool        victronConnected();

// Demande tous les registres de l'appareil : lecture fraiche, valeurs precedentes effacees.
bool victronReadAll(VictronSink &sink);

// Demande quelques registres et attend sink.complete(), timeoutMs au plus. false si l'envoi echoue.
bool victronRequest(const uint16_t* regs, uint8_t count, VictronSink &sink, uint32_t timeoutMs);

// Ecrit un registre puis laisse a l'appareil le temps de reagir. Seule une relecture dit si
// la commande a ete suivie : certains modeles accusent reception sans obeir.
void victronSetU8(uint16_t reg, uint8_t value);
