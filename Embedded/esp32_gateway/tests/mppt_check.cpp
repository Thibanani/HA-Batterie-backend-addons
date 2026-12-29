// Test sur PC du protocole (sans carte) :
//   g++ -std=c++11 -Wall -Wextra -o /tmp/mppt_check tests/mppt_check.cpp && /tmp/mppt_check
#undef NDEBUG
#include <assert.h>
#include <math.h>
#include <stdio.h>
#include "../src/victron_protocol.h"

static bool eq(const uint8_t* a, size_t n, const uint8_t* b, size_t m) { return n == m && !memcmp(a, b, n); }

int main() {
  uint8_t b[32];
  // Trames de reference publiees par Prinsessen/victron-ble-openhab (registre 0xEDF1).
  const uint8_t set[] = { 6, 0, 0x82, 0x19, 0xED, 0xF1, 0x41, 2 }, get[] = { 5, 0, 0x81, 0x19, 0xED, 0xF1 };
  const uint16_t preset = 0xEDF1;
  assert(eq(b, vicSetU8(b, 0, preset, 2), set, sizeof(set)));
  assert(eq(b, vicGet(b, 0, &preset, 1), get, sizeof(get)));
  const uint8_t echo[] = { 8, 0, 0x19, 0xED, 0xF1, 0x41, 2 };
  VicReader r = { echo, sizeof(echo), 0 };
  VicMessage m;
  assert(vicNext(r, m) && m.reg == 0xEDF1 && m.len == 1 && m.data[0] == 2 && !vicNext(r, m));
  const uint8_t ack[] = { 7, 3, 6, 2 };
  r = { ack, sizeof(ack), 0 };
  assert(vicNext(r, m) && m.op == 7 && m.instance == 3 && m.reg == 6 && m.code == 2);

  // Paquet construit pour le test : reponse puis toutes les mesures.
  const uint8_t all[] = { 7, 3, 5, 0,
    8, 3, 0x19, 0xED, 0xBB, 0x42, 0xD0, 0x07,               // 20,00 V
    8, 3, 0x19, 0xED, 0xBC, 0x44, 0x10, 0x27, 0, 0,         // 100,00 W
    8, 3, 0x19, 0xED, 0xD5, 0x42, 0x3C, 0x05,               // 13,40 V
    8, 3, 0x19, 0xED, 0xD7, 0x42, 0x49, 0x00,               // 7,3 A
    8, 3, 0x19, 0x02, 0x01, 0x41, 3,  8, 3, 0x19, 0x02, 0x00, 0x41, 4 };
  MpptReading v;
  r = { all, sizeof(all), 0 };
  while (vicNext(r, m)) vicApply(m, v);
  assert(r.pos == r.len && v.complete() && v.isOff() && v.state == 3);
  assert(fabsf(v.panelA() - 5.0f) < 1e-4f && fabsf(v.battV - 13.4f) < 1e-4f && fabsf(v.battA - 7.3f) < 1e-4f);

  // Paquet coupe n'importe ou : jamais de lecture hors limites ni de fausse valeur.
  for (size_t n = 0; n < sizeof(all); n++) {
    uint8_t* cut = new uint8_t[n ? n : 1];
    memcpy(cut, all, n);
    MpptReading p;
    r = { cut, n, 0 };
    while (vicNext(r, m)) vicApply(m, p);
    assert(!p.complete());
    delete[] cut;
  }
  // Le mode seul (cas d'un BatteryProtect lu a la place du MPPT) n'autorise pas d'ecriture.
  assert(v.isCharger());
  const uint8_t other[] = { 8, 0, 0x19, 0x02, 0x00, 0x41, 3, 8, 0, 0x19, 0x02, 0x01, 0x41, 0 };
  MpptReading o;
  r = { other, sizeof(other), 0 };
  while (vicNext(r, m)) vicApply(m, o);
  assert(o.answered() && !o.isCharger());
  // "Non disponible" et mauvaise taille ignores.
  const uint8_t na[] = { 8, 3, 0x19, 0xED, 0xBB, 0x42, 0xFF, 0xFF, 8, 3, 0x19, 0xED, 0xD5, 0x41, 1 };
  MpptReading q;
  r = { na, sizeof(na), 0 };
  while (vicNext(r, m)) vicApply(m, q);
  assert(r.pos == r.len && !q.hasPanelV && !q.hasBattV);
  puts("OK");
}
