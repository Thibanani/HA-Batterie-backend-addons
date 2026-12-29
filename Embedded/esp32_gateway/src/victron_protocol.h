/*
 * Protocole Bluetooth (GATT) des appareils Victron : MPPT SmartSolar et Smart BatteryProtect.
 *
 * NON OFFICIEL : obtenu par retro-ingenierie, decrit dans les README de
 *   https://github.com/disruptivepatternmaterial/victron-ble-gatt
 *   https://github.com/Prinsessen/victron-ble-openhab
 * Les numeros et unites des registres viennent, eux, de la documentation Victron
 * (BlueSolar-HEX-protocol.pdf).
 *
 * Messages : suite de valeurs CBOR "operation, parametres...", plusieurs par paquet.
 * Aucune dependance a Arduino : ce fichier se teste sur PC (tests/mppt_check.cpp,
 * tests/protect_check.cpp).
 */
#pragma once
#include <stddef.h>
#include <stdint.h>
#include <string.h>

// ---------------- GATT ----------------
#define VIC_SERVICE_UUID "306b0001-b081-4037-83dc-e59fcc3cdfd0"
#define VIC_CTRL_UUID    "306b0002-b081-4037-83dc-e59fcc3cdfd0"   // ouverture, controle de flux
#define VIC_LAST_UUID    "306b0003-b081-4037-83dc-e59fcc3cdfd0"   // dernier (ou seul) morceau d'un paquet
#define VIC_MORE_UUID    "306b0004-b081-4037-83dc-e59fcc3cdfd0"   // morceaux precedents

static const uint8_t VIC_INIT_1[] = { 0xFA, 0x80, 0xFF };
static const uint8_t VIC_INIT_2[] = { 0xF9, 0x80 };   // autorise l'appareil a envoyer 128 paquets

// ---------------- Operations ----------------
static const uint8_t VIC_OP_DEVICES   = 1;   // demande la liste des instances
static const uint8_t VIC_OP_DEV_LIST  = 2;   // reponse : tableau, ignore
static const uint8_t VIC_OP_SUBSCRIBE = 3;
static const uint8_t VIC_OP_GET       = 5;
static const uint8_t VIC_OP_SET       = 6;
static const uint8_t VIC_OP_RESPONSE  = 7;
static const uint8_t VIC_OP_VALUE     = 8;
static const uint8_t VIC_OP_ERROR     = 9;

// ---------------- Registres du MPPT ----------------
static const uint16_t VREG_DEVICE_MODE     = 0x0200;   // u8  : 1 = marche, 4 (ou 0) = arret
static const uint16_t VREG_DEVICE_STATE    = 0x0201;   // u8  : phase de charge
static const uint16_t VREG_PANEL_VOLTAGE   = 0xEDBB;   // u16 : 0,01 V
static const uint16_t VREG_PANEL_POWER     = 0xEDBC;   // u32 : 0,01 W
static const uint16_t VREG_BATTERY_VOLTAGE = 0xEDD5;   // u16 : 0,01 V
static const uint16_t VREG_BATTERY_CURRENT = 0xEDD7;   // u16 : 0,1 A
// 0xEDBD (courant panneau) n'existe pas sur les modeles 10 / 15 / 20 A : il est calcule.

static const uint8_t VIC_MODE_ON  = 1;
static const uint8_t VIC_MODE_OFF = 4;

// ---------------- Registres du Smart BatteryProtect ----------------
static const uint16_t VREG_PROTECT_PRODUCT    = 0x0100;   // 4 octets : 0, produit (petit-boutiste), indicateurs
static const uint16_t VREG_PROTECT_MODE       = 0x0200;   // u8  : mode demande, 3 = marche, 4 = arret
static const uint16_t VREG_PROTECT_OUTPUT     = 0xEDA8;   // u8  : sortie reelle, 0 = coupee
static const uint16_t VREG_PROTECT_INPUT_V    = 0xED8D;   // s16 : 0,01 V
static const uint16_t VREG_PROTECT_OUTPUT_V   = 0xEDA9;   // u16 : 0,01 V
static const uint16_t VREG_PROTECT_OFF_REASON = 0x0207;   // u32 : cause d'arret, un bit par cause

static const uint8_t  PROTECT_MODE_ON  = 3;   // et non 1 comme sur le MPPT
static const uint8_t  PROTECT_MODE_OFF = 4;
static const uint16_t PROTECT_PRODUCT_12_24V_100A = 0xA3B1;
static const uint16_t PROTECT_PRODUCT_48V_100A    = 0xA3B3;

// ---------------- Construction des requetes ----------------
inline size_t vicSubscribe(uint8_t* out, uint8_t instance) {
  out[0] = VIC_OP_SUBSCRIBE; out[1] = instance;
  return 2;
}

// Au plus 23 registres (taille du tableau CBOR sur un octet) ; out : 3 + 3 * count octets.
inline size_t vicGet(uint8_t* out, uint8_t instance, const uint16_t* regs, uint8_t count) {
  size_t n = 0;
  out[n++] = VIC_OP_GET; out[n++] = instance; out[n++] = 0x80 | count;
  for (uint8_t i = 0; i < count; i++) {
    out[n++] = 0x19; out[n++] = regs[i] >> 8; out[n++] = regs[i] & 0xFF;
  }
  return n;
}

inline size_t vicSetU8(uint8_t* out, uint8_t instance, uint16_t reg, uint8_t value) {
  const uint8_t msg[] = { VIC_OP_SET, instance, 0x82, 0x19, (uint8_t)(reg >> 8), (uint8_t)reg, 0x41, value };
  memcpy(out, msg, sizeof(msg));
  return sizeof(msg);
}

// ---------------- Decodage ----------------
struct VicReader { const uint8_t* d; size_t len; size_t pos; };

// En-tete CBOR attendu d'un type donne (0 = entier, 2 = suite d'octets), sur 32 bits au plus.
inline bool vicHead(VicReader &r, uint8_t major, uint32_t &value) {
  if (r.pos >= r.len || (r.d[r.pos] >> 5) != major) return false;
  uint8_t info = r.d[r.pos] & 0x1F;
  if (info < 24) { value = info; r.pos++; return true; }
  if (info > 26) return false;
  size_t n = (size_t)1 << (info - 24);
  if (r.len - r.pos - 1 < n) return false;
  value = 0;
  for (size_t i = 0; i < n; i++) value = (value << 8) | r.d[r.pos + 1 + i];
  r.pos += 1 + n;
  return true;
}

// Passe une valeur CBOR complete (entier, octets, texte, tableau), 4 niveaux au plus.
inline bool vicSkip(VicReader &r, int depth = 0) {
  if (depth > 4 || r.pos >= r.len) return false;
  if (r.d[r.pos] == 0x9F) {               // tableau de longueur indefinie, termine par 0xFF
    r.pos++;
    while (r.pos < r.len && r.d[r.pos] != 0xFF) if (!vicSkip(r, depth + 1)) return false;
    if (r.pos >= r.len) return false;
    r.pos++;
    return true;
  }
  uint8_t major = r.d[r.pos] >> 5;
  uint32_t n;
  if (major > 4 || !vicHead(r, major, n)) return false;
  if (major <= 1) return true;
  if (n > r.len - r.pos) return false;
  if (major < 4) { r.pos += n; return true; }
  while (n--) if (!vicSkip(r, depth + 1)) return false;
  return true;
}

struct VicMessage {
  uint8_t        op;
  uint32_t       instance;
  uint32_t       reg;    // VALUE, ERROR : registre ; RESPONSE : operation concernee
  uint32_t       code;   // ERROR, RESPONSE : code
  const uint8_t* data;   // VALUE : octets de la valeur, petit-boutiste
  size_t         len;
};

// Message suivant du paquet ; false a la fin, ou si la suite n'est pas comprise
// (r.pos reste alors avant la fin).
inline bool vicNext(VicReader &r, VicMessage &m) {
  size_t start = r.pos;
  uint32_t op, n;
  m = VicMessage();
  if (!vicHead(r, 0, op)) return false;
  while (op == VIC_OP_DEV_LIST) {
    if (!vicSkip(r)) { r.pos = start; return false; }
    start = r.pos;
    if (!vicHead(r, 0, op)) return false;
  }
  m.op = (uint8_t)op;
  if (op == VIC_OP_VALUE) {
    if (vicHead(r, 0, m.instance) && vicHead(r, 0, m.reg) && vicHead(r, 2, n) && r.len - r.pos >= n) {
      m.data = r.d + r.pos; m.len = n; r.pos += n;
      return true;
    }
  } else if (op == VIC_OP_ERROR || op == VIC_OP_RESPONSE) {
    if (vicHead(r, 0, m.instance) && vicHead(r, 0, m.reg) && vicHead(r, 0, m.code)) return true;
  }
  r.pos = start;
  return false;
}

// Valeur entiere petit-boutiste de la taille attendue ; tout a 1 = "non disponible".
inline bool vicUint(const VicMessage &m, size_t size, uint32_t &v) {
  if (m.op != VIC_OP_VALUE || m.len != size || size > 4) return false;
  v = 0;
  for (size_t i = 0; i < size; i++) v |= (uint32_t)m.data[i] << (8 * i);
  return v != (size == 4 ? 0xFFFFFFFFu : (1u << (8 * size)) - 1);
}

struct MpptReading {
  bool  hasMode, hasState, hasPanelV, hasPanelW, hasBattV, hasBattA;
  uint8_t mode, state;
  float panelV, panelW, battV, battA;
  MpptReading() { memset(this, 0, sizeof(*this)); }
  bool complete() const { return hasMode && hasState && hasPanelV && hasPanelW && hasBattV && hasBattA; }
  bool isOff() const { return mode == 0 || mode == VIC_MODE_OFF; }
  // Le mode suffit ; les autres mesures peuvent manquer.
  bool answered() const { return hasMode; }
  // Au moins une mesure propre a un chargeur : le registre du mode seul existe aussi sur le
  // BatteryProtect, ou ecrire couperait l'alimentation du bord.
  bool isCharger() const { return hasPanelV || hasPanelW || hasBattV || hasBattA; }
  // Sous 1 V (nuit), la division n'a pas de sens.
  float panelA() const { return panelV >= 1.0f ? panelW / panelV : 0.0f; }
};

inline void vicApply(const VicMessage &m, MpptReading &r) {
  uint32_t v;
  switch (m.reg) {
    case VREG_DEVICE_MODE:     if (vicUint(m, 1, v)) { r.mode = v;            r.hasMode = true; }   break;
    case VREG_DEVICE_STATE:    if (vicUint(m, 1, v)) { r.state = v;           r.hasState = true; }  break;
    case VREG_PANEL_VOLTAGE:   if (vicUint(m, 2, v)) { r.panelV = v * 0.01f;  r.hasPanelV = true; } break;
    case VREG_PANEL_POWER:     if (vicUint(m, 4, v)) { r.panelW = v * 0.01f;  r.hasPanelW = true; } break;
    case VREG_BATTERY_VOLTAGE: if (vicUint(m, 2, v)) { r.battV = v * 0.01f;   r.hasBattV = true; }  break;
    case VREG_BATTERY_CURRENT: if (vicUint(m, 2, v)) { r.battA = v * 0.1f;    r.hasBattA = true; }  break;
    default: break;
  }
}

inline const char* vicStateName(uint8_t s) {
  switch (s) {
    case 0:   return "pas de charge";
    case 2:   return "defaut";
    case 3:   return "Bulk";
    case 4:   return "Absorption";
    case 5:   return "Float";
    case 7:   return "egalisation manuelle";
    case 245: return "demarrage";
    case 247: return "egalisation automatique";
    case 252: return "commande externe";
    default:  return "inconnu";
  }
}

struct ProtectReading {
  bool     hasProduct, hasMode, hasOutput, hasInputV, hasOutputV, hasOffReason;
  uint16_t product;
  bool     switchOn;     // mode demande
  bool     outputOn;     // sortie reelle : une protection peut la couper malgre switchOn
  float    inputV, outputV;
  uint32_t offReason;
  ProtectReading() { memset(this, 0, sizeof(*this)); }
  bool wrongModel() const {
    return hasProduct && product != PROTECT_PRODUCT_12_24V_100A && product != PROTECT_PRODUCT_48V_100A;
  }
  // Lecture exploitable ; tensions et cause d'arret peuvent manquer.
  bool valid() const { return hasProduct && !wrongModel() && hasMode && hasOutput; }
  // Mauvais modele : inutile d'attendre la suite.
  bool answered() const { return wrongModel() || valid(); }
  bool complete() const { return wrongModel() || (valid() && hasInputV && hasOutputV && hasOffReason); }
};

inline void vicApply(const VicMessage &m, ProtectReading &r) {
  uint32_t v;
  switch (m.reg) {
    case VREG_PROTECT_PRODUCT:
      r.hasProduct = m.op == VIC_OP_VALUE && m.len == 4 && m.data[0] == 0;
      if (r.hasProduct) r.product = (uint16_t)(m.data[1] | m.data[2] << 8);
      break;
    case VREG_PROTECT_MODE:   // autre valeur : mode inconnu, donc jamais d'ecriture
      r.hasMode = vicUint(m, 1, v) && (v == PROTECT_MODE_ON || v == PROTECT_MODE_OFF);
      if (r.hasMode) r.switchOn = v == PROTECT_MODE_ON;
      break;
    case VREG_PROTECT_OUTPUT:   // toute valeur non nulle, 0xFF compris : alimentee
      r.hasOutput = m.op == VIC_OP_VALUE && m.len == 1;
      if (r.hasOutput) r.outputOn = m.data[0] != 0;
      break;
    case VREG_PROTECT_INPUT_V:   // signe : "non disponible" vaut 0x7FFF, et 0xFFFF vaut -0,01 V
      if (m.op == VIC_OP_VALUE && m.len == 2) {
        int16_t raw = (int16_t)(uint16_t)(m.data[0] | m.data[1] << 8);
        if (raw != 0x7FFF) { r.inputV = raw * 0.01f; r.hasInputV = true; }
      }
      break;
    case VREG_PROTECT_OUTPUT_V:   if (vicUint(m, 2, v)) { r.outputV = v * 0.01f; r.hasOutputV = true; } break;
    case VREG_PROTECT_OFF_REASON: if (vicUint(m, 4, v)) { r.offReason = v; r.hasOffReason = true; }     break;
    default: break;
  }
}
