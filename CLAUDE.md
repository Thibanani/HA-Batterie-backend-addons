# CLAUDE.md

Surveillance de batteries LiFePO4 de bateau : passerelle ESP32 (BLE → HTTPS) + add-on
Home Assistant (HTTP → SQLite → MQTT Discovery). **Lire `ARCHITECTURE.md`** (schémas, flux,
réglages liés entre passerelle et add-on) et **`CONTEXT.md`** (état réel du code, historique des
branches, problèmes connus). Toute évolution d'architecture met à jour `ARCHITECTURE.md`.

L'utilisateur échange en français ; code, commentaires et messages de commit en français.
Un commit par fonctionnalité. **Branche de travail : `main`** (lue par Home Assistant) ; ne plus
partir de `claude/analyze-existing-code-489616` ni de `Reprise_par_Claude`.

## Équipe d'agents

Définitions dans `.claude/agents/`. Un sous-agent ne peut pas en lancer d'autres :
l'orchestration reste dans la session principale.

- **Session principale** (chef de projet + architecte) : précise le besoin avec l'utilisateur,
  met à jour le contrat entre les parties (`ARCHITECTURE.md`, réglages liés §7), découpe,
  délègue, intègre, tient `CONTEXT.md` / `CLAUDE.md` à jour et commite. Un bug ou une petite
  modification limités à une partie peuvent être faits directement, sans déléguer.
- **`passerelle-esp32`** : tout `Embedded/` (passerelle, `bms_protocol.h`, simulateur, mock).
- **`addon-ha`** : tout `Battery Backend/` (code, tests, `config.yaml`, `CHANGELOG.md`).
- **`verificateur`** : lecture seule ; tests, builds, cohérence des interfaces, règles,
  conformité au besoin ; verdict `OK` / `OK avec réserves` / `À CORRIGER`.

Déroulé d'une fonctionnalité :
1. Besoin et critères d'acceptation validés avec l'utilisateur.
2. Contrat mis à jour si une interface change (champs du rapport, commandes, MQTT, réglages liés).
3. Délégation à `passerelle-esp32` et/ou `addon-ha` (en parallèle si les deux sont touchés),
   avec le besoin et le contrat dans la consigne.
4. `verificateur` sur l'ensemble ; un verdict `À CORRIGER` renvoie la tâche à l'agent cité.
5. Intégration, documentation, un commit par fonctionnalité ; tableau de suivi mis à jour à
   chaque délégation et à chaque retour.

Aucun agent ne valide le matériel réel (carte, batterie, LTE-M) : ces essais restent à l'utilisateur.

## Commandes

### Backend (`Battery Backend/`)
Tests (aucun broker MQTT nécessaire, `paho-mqtt==1.6.1` installé) :
```bash
python -m unittest discover -s "Battery Backend/tests" -v
```
Lancement local (PowerShell) — l'add-on démarre même sans broker MQTT :
```powershell
$env:API_KEY="une-cle-de-test-tres-longue"; $env:MQTT_HOST="localhost"; $env:DB_PATH="./dev_batteries.db"
python "Battery Backend\main.py"
```
```bash
curl -X POST http://localhost:8000/report -H "Content-Type: application/json" -H "X-API-Key: une-cle-de-test-tres-longue" -d '{"battery_mac":"AA:BB:CC:DD:EE:FF","voltage_v":13.25,"current_a":-2.4,"soc_pct":75,"soh_pct":98,"discharge_off":false}'
```
Toute modification livrée de l'add-on doit incrémenter `version` dans `Battery Backend/config.yaml`
(sinon Home Assistant ne propose pas la mise à jour) et compléter `Battery Backend/CHANGELOG.md`.

### Passerelle — PlatformIO (`Embedded/esp32_gateway/`)
PlatformIO CLI : `~/.platformio/penv/Scripts/pio.exe` (pas dans le PATH).
Chaque carte existe en deux modes : **debug** (traces série actives) et **release**
(aucune trace, pour l'installation sur le bateau). Environnements : `lilygo-debug` (défaut),
`lilygo-release`, `esp32dev-debug`, `esp32dev-release`.
```bash
cd Embedded/esp32_gateway
pio run                                  # env par défaut : lilygo-debug
pio run -e lilygo-release                # firmware sans traces série
pio run -e lilygo-debug -t upload && pio device monitor
```
Secrets : copier `include/secrets.example.h` en `include/secrets.h` (ignoré par git) et le remplir
(clé API, batteries, MPPT, BatteryProtect, code PIN de la SIM s'il est actif, WiFi du banc). Sans ce fichier, la compilation
utilise les valeurs factices et l'affiche en avertissement.
Mise au point du modem : décommenter `-DGSM_DUMP_AT_COMMANDS` dans `platformio.ini` (build debug)
pour voir tout le dialogue AT.

⚠️ **Limite Windows 260 caractères** : depuis un worktree (`.claude/worktrees/...`) les chemins
de `.pio/libdeps/.../NimBLE-Arduino/...` sont trop longs et la compilation échoue avec des
« No such file or directory » sur des includes internes. Compiler avec un dossier de travail court :
`PLATFORMIO_WORKSPACE_DIR="C:/pio_gw" pio run`.

Mise à jour à distance (`ARCHITECTURE.md` §8) : incrémenter `FIRMWARE_VERSION` (`src/version.h`) à
chaque firmware livré, compiler `lilygo-release`, puis signer le paquet (`pip install cryptography`) :
```bash
python tools/paquet_ota.py cle        # une seule fois : clé privée + ligne à mettre dans secrets.h
python tools/paquet_ota.py signer .pio/build/lilygo-release/firmware.bin
python3 tests/test_ota_package.py -v  # tests sur PC (Linux : g++, libmbedtls-dev, cryptography)
```

Tests sur PC du décodage Victron : commande en tête de `tests/mppt_check.cpp` et de
`tests/protect_check.cpp`.

### Simulateur et mock
Encore des sketches Arduino IDE (`.ino`) ; ils incluent `"../bms_protocol.h"`.

## Règles

### C++ / ESP32
- **Traces série : jamais `Serial.*` directement** dans la passerelle, mais les macros `DEBUG_PRINT`,
  `DEBUG_PRINTLN`, `DEBUG_PRINTF`, `DEBUG_FLUSH`, `DEBUG_BEGIN` de `src/debug.h`. Elles sont actives
  seulement avec `-DDEBUG_ENABLE` (envs `*-debug`) ; en release, leurs arguments ne sont pas évalués.
  Le code qui ne sert qu'au debug (ex. `dumpHex`) se met entre `#ifdef DEBUG_ENABLE`.
- Chaînes de trace en ASCII sans accents (moniteur série).
- Éviter l'allocation dynamique dans les chemins chauds ; buffers fixes, `StaticJsonDocument<256>`
  (384 pour la réponse du serveur, qui peut annoncer une mise à jour).
- **NimBLE-Arduino 2.x** obligatoire (API différente de 1.4 : `subscribe()`, callbacks avec `NimBLEConnInfo&`…).
- **ArduinoJson 6.x** (le code utilise `StaticJsonDocument`, déprécié en v7).
- `Embedded/bms_protocol.h` est partagé : la passerelle le trouve via `-I ..` (platformio.ini),
  le simulateur via `#include "../bms_protocol.h"`. Toute modification doit rester compatible avec les deux.
- `reportId` côté passerelle = `id` d'une entrée de l'option `batteries` de l'add-on.
- Énergie : ne jamais allumer le réseau sans donnée à envoyer ; tout délai réseau doit être borné
  (`config.h`) ; tout ce qui doit être éteint avant la veille passe par `networkStop()`.
- HTTPS : ne pas revenir à `setInsecure()`. Si le serveur change d'autorité de certification,
  ajouter sa racine dans `src/root_ca.h` (vérifier avec `openssl s_client -showcerts`).
- Les bornes de validation (tension, courant, SOC/SOH) sont les mêmes dans `config.h` et dans
  `LIMITS` de `main.py` : les modifier ensemble.
- Data LTE-M facturée : ne rien envoyer qui n'apporte rien. L'écart maximal entre deux
  rapports, max(`REPORT_HEARTBEAT_S`, `CYCLE_INTERVAL_MS`) (config.h, 1 h actuellement), doit
  rester **bien inférieur** à l'option `sensor_expire_after` de l'add-on (10800 s par défaut) et
  égal à `GATEWAY_MAX_REPORT_GAP_S` de `main.py` : les modifier ensemble.
- Liaison : `network.h` est l'interface ; `network_gsm.cpp` (LTE-M, envs lilygo-*) ou
  `network_wifi.cpp` (banc, envs esp32dev-*), un seul compilé (`-DNETWORK_GSM` / `-DNETWORK_WIFI`).
  Le HTTPS est commun (`report.cpp`) : le TLS reste fait par l'ESP32 (SSLClient + `root_ca.h`),
  jamais par le modem.
- Mise à jour à distance : jamais de deep sleep tant qu'une version est à l'essai (le bootloader ne
  reviendrait pas en arrière) ; validation seulement après un rapport accepté ; ne pas changer le
  sens des clés NVS `ota`. Le paquet `.ota` contient la clé API : ne jamais le versionner.
- LTE-M : chaque `write()` coûte un échange AT et des octets facturés → regrouper les écritures
  (`BufferedClient`). Ne pas utiliser `gprsConnect()` de TinyGSM pour le SIM7080 (voir
  `network_gsm.cpp`). Toute attente modem est bornée (`config.h`) et couverte par le watchdog.
- Matériel : LILYGO T-SIM7080G-S3 — UART modem RX=GPIO4 / TX=GPIO5 (vu de l'ESP32),
  PWRKEY=GPIO41 (HIGH = appui), DTR=GPIO42 ; PMU AXP2101 en I2C **SDA=15 / SCL=7** :
  DC3 3,0 V = alimentation du modem, BLDO1 3,3 V = convertisseur de niveaux ESP32 ↔ modem
  (source : exemples officiels LilyGO, `utilities.h`).

### Python (backend)
- Bibliothèque standard + `paho-mqtt==1.6.1` uniquement (image Alpine ARM, rien à compiler).
- API paho **v1** (`mqtt.Client()` sans `CallbackAPIVersion`). Tout callback MQTT porte
  `@mqtt_callback` (une exception non rattrapée arrête la boucle réseau de paho 1.6).
- Toute donnée reçue (HTTP, MQTT, options) est validée avant usage ; un nom de batterie
  finit dans des sujets MQTT, d'où `SLUG_RE`.
- Journaliser avec `log()` (échappe les caractères de contrôle), jamais `print()` direct.
- Requêtes SQL paramétrées ; tout accès SQLite via `with db() as conn:` (verrou `db_lock`).
- `ThreadingHTTPServer` : protéger toute structure partagée modifiée à l'exécution.
- Chaque fonctionnalité arrive avec ses tests dans `tests/test_backend.py`.

### Secrets
Ne jamais versionner de vrais secrets (mot de passe WiFi, clé API réelle) : valeurs factices
`TON_WIFI`, `TON_MOT_DE_PASSE`, `TON_API_KEY`, `change-moi-en-vrai-secret`.
