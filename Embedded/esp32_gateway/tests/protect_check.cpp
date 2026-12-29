// Test sur PC du protocole du Smart BatteryProtect (sans carte) :
//   g++ -std=c++11 -Wall -Wextra -o /tmp/protect_check tests/protect_check.cpp && /tmp/protect_check
#undef NDEBUG
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include "../src/victron_protocol.h"

static ProtectReading decode(const uint8_t* d, size_t len, bool whole = true) {
  ProtectReading p;
  VicReader r = { d, len, 0 };
  VicMessage m;
  while (vicNext(r, m)) vicApply(m, p);
  assert(!whole || r.pos == r.len);
  return p;
}
static bool near(float a, float b) { return fabsf(a - b) < 1e-4f; }

int main() {
  uint8_t b[32];
  const uint8_t setOff[] = { 0x06, 0x00, 0x82, 0x19, 0x02, 0x00, 0x41, 0x04 };
  assert(vicSetU8(b, 0, VREG_PROTECT_MODE, PROTECT_MODE_OFF) == sizeof(setOff) && !memcmp(b, setOff, sizeof(setOff)));
  assert(vicSetU8(b, 0, VREG_PROTECT_MODE, PROTECT_MODE_ON) == sizeof(setOff) && b[7] == 3);

  // Paquet construit pour le test : reponse puis tous les registres.
  const uint8_t all[] = { 7, 0, 5, 0,
    8, 0, 0x19, 0x01, 0x00, 0x44, 0, 0xB1, 0xA3, 0xFF,      // produit 0xA3B1
    8, 0, 0x19, 0x02, 0x00, 0x41, 3,                        // marche demandee
    8, 0, 0x19, 0xED, 0xA8, 0x41, 1,                        // sortie alimentee
    8, 0, 0x19, 0xED, 0x8D, 0x42, 0x3C, 0x05,               // 13,40 V
    8, 0, 0x19, 0xED, 0xA9, 0x42, 0x3A, 0x05,               // 13,38 V
    8, 0, 0x19, 0x02, 0x07, 0x44, 0x81, 0, 0, 0 };          // cause d'arret 0x81
  ProtectReading v = decode(all, sizeof(all));
  assert(v.complete() && v.valid() && v.product == PROTECT_PRODUCT_12_24V_100A && v.switchOn && v.outputOn);
  assert(near(v.inputV, 13.40f) && near(v.outputV, 13.38f) && v.offReason == 0x81);

  // Paquet coupe n'importe ou : jamais de lecture hors limites, et valide seulement une fois
  // produit, mode et sortie recus en entier (4 + 10 + 7 + 7 octets).
  for (size_t n = 0; n < sizeof(all); n++) {
    uint8_t* cut = new uint8_t[n ? n : 1];
    memcpy(cut, all, n);
    ProtectReading p = decode(cut, n, false);
    assert(!p.complete() && !p.wrongModel() && p.valid() == (n >= 28) && p.answered() == p.valid());
    delete[] cut;
  }

  // Registres facultatifs "non disponible" ou refuses : lecture valide mais incomplete.
  const uint8_t na[] = {
    8, 0, 0x19, 0x01, 0x00, 0x44, 0, 0xB3, 0xA3, 0,
    8, 0, 0x19, 0x02, 0x00, 0x41, 4,  8, 0, 0x19, 0xED, 0xA8, 0x41, 0,
    8, 0, 0x19, 0xED, 0x8D, 0x42, 0xFF, 0x7F,  8, 0, 0x19, 0xED, 0xA9, 0x42, 0xFF, 0xFF,
    8, 0, 0x19, 0x02, 0x07, 0x44, 0xFF, 0xFF, 0xFF, 0xFF,  9, 0, 0x19, 0x02, 0x07, 1 };
  ProtectReading q = decode(na, sizeof(na));
  assert(q.valid() && !q.complete() && !q.switchOn && !q.outputOn && q.product == PROTECT_PRODUCT_48V_100A);
  assert(!q.hasInputV && !q.hasOutputV && !q.hasOffReason);

  // Tension d'entree signee : 0xFFFF vaut -0,01 V et non "non disponible".
  const uint8_t neg[] = { 8, 0, 0x19, 0xED, 0x8D, 0x42, 0xFF, 0xFF };
  ProtectReading g = decode(neg, sizeof(neg));
  assert(g.hasInputV && near(g.inputV, -0.01f));
  const uint8_t neg2[] = { 8, 0, 0x19, 0xED, 0x8D, 0x42, 0x38, 0xFF };
  assert(near(decode(neg2, sizeof(neg2)).inputV, -2.0f));

  // Autre produit : plus rien a attendre, mais jamais valide, meme avec toutes les mesures.
  uint8_t other[sizeof(all)];
  memcpy(other, all, sizeof(all));
  other[11] = 0xB2;
  ProtectReading w = decode(other, sizeof(other));
  assert(w.wrongModel() && w.answered() && w.complete() && !w.valid());
  // Premier octet non nul ou mauvaise taille : produit inconnu, donc pas de reponse exploitable.
  memcpy(other, all, sizeof(all));
  other[10] = 1;
  w = decode(other, sizeof(other));
  assert(!w.hasProduct && !w.answered());

  // Seuls 3 et 4 sont des modes connus (1 = marche du MPPT) ; une valeur inconnue annule la precedente.
  for (int mode = 0; mode < 256; mode++) {
    memcpy(other, all, sizeof(all));
    other[20] = (uint8_t)mode;
    w = decode(other, sizeof(other));
    assert(w.hasMode == (mode == 3 || mode == 4) && w.answered() == w.hasMode && w.switchOn == (mode == 3));
  }
  const uint8_t twice[] = { 8, 0, 0x19, 0x02, 0x00, 0x41, 3, 8, 0, 0x19, 0x02, 0x00, 0x41, 1 };
  assert(!decode(twice, sizeof(twice)).hasMode);
  // Liste des instances (tableau de longueur connue ou indefinie) avant une valeur : passee.
  const uint8_t lists[][13] = {
    { 2, 0x9F, 0, 1, 3, 1, 0xFF, 8, 0, 0x19, 0xED, 0xA8, 0x40 }, { 2, 0x84, 0, 1, 3, 1, 8, 0, 0x19, 0xED, 0xA8, 0x41, 1 } };
  for (int i = 0; i < 2; i++) {
    VicReader lr = { lists[i], sizeof(lists[i]), 0 };
    VicMessage lm;
    assert(vicNext(lr, lm) && lm.op == VIC_OP_VALUE && lm.reg == 0xEDA8 && !vicNext(lr, lm));
  }
  for (size_t n = 0; n < 7; n++) {   // liste coupee : rien, sans lecture hors limites
    uint8_t* cut = new uint8_t[n ? n : 1];
    memcpy(cut, lists[0], n);
    VicReader lr = { cut, n, 0 };
    VicMessage lm;
    assert(!vicNext(lr, lm));
    delete[] cut;
  }
  puts("OK");
}
