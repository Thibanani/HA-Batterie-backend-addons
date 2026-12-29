# Architecture — Gestion des batteries du bateau

Vue d'ensemble technique du système : composants, flux de données, cycle de la passerelle,
sécurité, énergie et réglages qui doivent rester cohérents entre eux.
L'état d'avancement, l'historique et les problèmes connus sont dans [CONTEXT.md](CONTEXT.md) ;
les conventions de développement dans [CLAUDE.md](CLAUDE.md).

---

## 1. Vue d'ensemble

Surveiller et piloter les batteries LiFePO4 (PowerQueen / LiTime, BMS Bluetooth) d'un bateau
depuis Home Assistant, sans WiFi à bord : la passerelle se réveille, lit les batteries en
Bluetooth, remonte les mesures par le réseau cellulaire LTE-M, puis se rendort.

```mermaid
flowchart LR
    subgraph Bateau
        B1[Batterie 1<br/>BMS BLE]
        B2[Batterie 2<br/>BMS BLE]
        GW["Passerelle ESP32-S3<br/>LILYGO T-SIM7080G-S3<br/>(deep sleep entre les cycles)"]
        B1 <-- "BLE GATT FFE0" --> GW
        B2 <-- "BLE GATT FFE0" --> GW
    end

    GW -- "LTE-M (SIM7080G)<br/>SIM Things Mobile, APN TM<br/>Orange France, bande 20" --> NET((Internet))
    NET -- "HTTPS POST /report<br/>X-API-Key" --> CF[Cloudflare<br/>batteries.thibaultbansha.ovh]

    subgraph HA["Home Assistant OS"]
        ADD["Add-on Battery Backend<br/>Python, port 8000<br/>SQLite /data/batteries.db"]
        MQ[(Broker MQTT<br/>Mosquitto)]
        CORE[Home Assistant<br/>capteurs + interrupteur décharge]
        ADD <-- "MQTT Discovery<br/>états / commandes" --> MQ
        MQ <--> CORE
    end

    CF --> ADD
```

| Composant | Rôle | Code |
|---|---|---|
| BMS de la batterie | Fournit l'état (tension, courant, SOC, SOH, décharge) et accepte les commandes de coupure / rétablissement de la décharge | protocole dans `Embedded/bms_protocol.h` |
| Passerelle ESP32 | Lit les BMS en BLE, envoie les rapports en HTTPS, applique les commandes reçues | `Embedded/esp32_gateway/` (PlatformIO) |
| Cloudflare | Proxy HTTPS public devant l'add-on (certificat Google Trust Services ou Let's Encrypt) | — |
| Add-on Battery Backend | Valide et stocke les rapports, publie les entités dans HA, garde les commandes en attente | `Battery Backend/` |
| Home Assistant | Affichage, historique, automatisations, interrupteur « décharge » | — |
| Simulateur (banc) | Second ESP32 qui imite un BMS en BLE | `Embedded/esp32_battery_simulator/` |

---

## 2. Modèle de communication

**Pas de connexion entrante vers le bateau.** C'est toujours la passerelle qui appelle le serveur.
Une commande saisie dans Home Assistant est mise en attente par l'add-on et livrée dans la
**réponse** au prochain rapport (modèle « pull »).

```mermaid
sequenceDiagram
    autonumber
    actor U as Utilisateur
    participant HA as Home Assistant
    participant MQ as Broker MQTT
    participant AD as Add-on
    participant GW as Passerelle
    participant BMS as BMS

    U->>HA: bascule « décharge » sur OFF
    HA->>MQ: homeassistant/switch/NOM_discharge/set = OFF
    MQ->>AD: message (valeurs exactes ON / OFF seulement)
    AD->>AD: pending_commands[id] = discharge_off
    Note over GW: au prochain réveil (jusqu'à 1 h si les valeurs sont stables)
    GW->>BMS: lecture du statut (BLE)
    GW->>AD: POST /report {mesures}
    AD-->>GW: 200 {"commands": ["discharge_off"]}
    AD->>MQ: états capteurs + interrupteur
    GW->>BMS: commande 0x0D (coupure décharge) puis relecture
    GW->>AD: POST /report (confirmation, même connexion TLS)
    AD->>MQ: interrupteur = OFF (état réel)
    MQ->>HA: mise à jour
```

### API HTTP de l'add-on

| Méthode | Chemin | Authentification | Rôle |
|---|---|---|---|
| `POST` | `/report` | en-tête `X-API-Key` | Rapport d'une batterie ; réponse `{"commands": [...]}` |
| `POST` | `/mppt` | en-tête `X-API-Key` | Rapport du MPPT Victron ; réponse `{"commands": [...]}` (§9) |
| `POST` | `/protect` | en-tête `X-API-Key` | Rapport du Smart BatteryProtect ; réponse `{"commands": [...]}` (§10) |
| `GET` | `/status` | en-tête `X-API-Key` | Dernier état connu de chaque batterie |
| `GET` | `/firmware` | en-tête `X-API-Key` | Bloc du paquet de mise à jour demandé (§8) |
| `GET` | `/health` | aucune | Vivacité (watchdog du Supervisor) |

Corps d'un rapport :

```json
{"battery_mac": "AA:BB:CC:DD:EE:FF", "voltage_v": 13.24, "current_a": -2.51,
 "soc_pct": 72, "soh_pct": 98, "discharge_off": false}
```

`battery_mac` est l'identifiant de la batterie (`reportId` côté passerelle, `id` dans l'option
`batteries` de l'add-on), pas forcément une vraie adresse MAC.

### Sujets MQTT (par batterie `<nom>`)

| Sujet | Contenu |
|---|---|
| `homeassistant/sensor/<nom>_{voltage,current,soc,soh}/config` | Découverte des 4 capteurs (retenu) |
| `homeassistant/sensor/<nom>/state` | JSON des mesures |
| `homeassistant/switch/<nom>_discharge/{config,state,set}` | Interrupteur « décharge » (`ON` = décharge active) |
| `battery_backend/status` | `online` / `offline` (LWT) : disponibilité de toutes les entités |

---

## 3. Passerelle ESP32

### 3.1 Modules

```mermaid
flowchart TB
    MAIN["main.cpp<br/>cycle, décision d'envoi,<br/>watchdog, deep sleep"]
    BLE["ble_battery.cpp<br/>connexion BLE, requête de statut,<br/>validation de trame, commandes"]
    REP["report.cpp<br/>JSON, HTTPS, commande reçue"]
    BUF["buffered_client.h<br/>requête en un seul envoi"]
    VIC["mppt.cpp, battery_protect.cpp<br/>appareils Victron (§9, §10)"]
    VBLE["victron_ble.cpp + victron_protocol.h<br/>session Bluetooth Victron"]
    NETH["network.h<br/>interface de liaison"]
    GSM["network_gsm.cpp<br/>PMU AXP2101 + SIM7080G (TinyGSM)<br/>envs lilygo-*"]
    WIFI["network_wifi.cpp<br/>WiFi du banc<br/>envs esp32dev-*"]
    CFG["config.h / config.cpp<br/>réglages, serveur, APN"]
    SEC["include/secrets.h<br/>clé API, PIN SIM, WiFi,<br/>batteries, MPPT,<br/>BatteryProtect (hors git)"]
    CA["root_ca.h<br/>racines TLS"]
    PROTO["../bms_protocol.h<br/>protocole BMS (partagé avec le simulateur)"]
    DBG["debug.h<br/>traces série (debug seulement)"]

    MAIN --> BLE
    MAIN --> REP
    MAIN --> VIC
    VIC --> VBLE
    OTA["ota.cpp + ota_package.cpp<br/>mise à jour à distance (§8),<br/>essai, retour arrière"]
    MAIN --> NETH
    MAIN --> OTA
    OTA --> REP
    REP --> BUF
    REP --> NETH
    NETH -.-> GSM
    NETH -.-> WIFI
    BLE --> PROTO
    CFG --> SEC
    CFG --> CA
```

Un seul transport est compilé, choisi dans `platformio.ini` (`-DNETWORK_GSM` ou
`-DNETWORK_WIFI`). Tout ce qui est au-dessus de `network.h` est identique pour les deux : le
banc WiFi teste le même code HTTPS que le bateau.

| Environnement | Carte | Liaison | Traces série |
|---|---|---|---|
| `lilygo-debug` (défaut) | LILYGO T-SIM7080G-S3 | LTE-M | oui |
| `lilygo-release` | LILYGO T-SIM7080G-S3 | LTE-M | non |
| `esp32dev-debug` | ESP32 classique (banc) | WiFi | oui |
| `esp32dev-release` | ESP32 classique (banc) | WiFi | non |

### 3.2 Cycle de réveil

```mermaid
flowchart TD
    W([Réveil : deep sleep terminé]) --> R{Redémarrage anormal ?<br/>watchdog, panic, brownout}
    R -- oui --> OFF1[networkStop : modem éteint] --> S
    R -- non --> L[Lecture BLE de chaque batterie]
    L --> V{Au moins une<br/>lecture valide ?}
    V -- non --> S
    V -- oui --> C{Valeur changée<br/>ou rapport de vie dû ?}
    C -- non --> S
    C -- oui --> N[networkConnect<br/>modem + inscription + données]
    N -- échec --> S
    N -- ok --> P[POST /report de chaque batterie<br/>une seule connexion TLS]
    P --> K{Commande reçue ?}
    K -- oui --> A[Commande BLE + relecture] --> P
    K -- non --> VI[MPPT puis BatteryProtect :<br/>lecture, rapport, commande] --> M{Mise à jour<br/>demandée ?}
    M -- non --> S
    M -- oui --> T[Téléchargement §8] -- incomplet --> S
    T -- complet --> X([Redémarrage :<br/>nouvelle version à l'essai])
    S[networkStop : extinction du modem<br/>coupure DC3 / BLDO1] --> Z([Deep sleep 15 min])
```

- Jusqu'à `MAX_ROUNDS = 3` tours « rapport → commande → confirmation » par cycle.
- La durée d'un cycle est bornée par un watchdog (`MAX_CYCLE_DURATION_S` : 420 s en LTE-M,
  180 s en WiFi ; pendant un téléchargement, réarmé à chaque 4 Ko écrits, dans la limite de
  `OTA_MAX_DURATION_S` = 900 s). Après un redémarrage anormal, le cycle est sauté pour éviter une boucle de
  redémarrages qui viderait la batterie.
- Nouvelle version à l'essai (§8.5) : jusqu'à 3 cycles sans deep sleep avant validation ou retour
  arrière.
- Dernières valeurs envoyées et compteur de cycles en mémoire RTC (conservée en deep sleep).

### 3.3 Lecture BLE

1. Connexion à l'adresse BLE (2 essais), découverte du service `FFE0`, abonnement aux
   notifications `FFE1`, pause de 200 ms.
2. Écriture de la requête de statut sur `FFE2` : `00 00 04 01 13 55 AA 17`.
3. Réassemblage des notifications (tampon 256 octets), trame complète après 150 ms de silence
   et au moins 104 octets ; nouvel essai de la requête si rien n'arrive en 4 s.
4. Validation : marqueur `0x65`, checksum (somme des octets), bornes physiques
   (≤ 70 V, |courant| ≤ 1000 A, SOC / SOH ≤ 100).

Offsets de la trame (little-endian) : tension mV @12, cellules @16, courant mA @48, état @68
(bit `0x80` = décharge coupée), SOC @90, SOH @92. **Pas encore validés sur la vraie batterie.**

### 3.4 Liaison LTE-M (`network_gsm.cpp`)

```mermaid
sequenceDiagram
    participant E as ESP32
    participant P as PMU AXP2101
    participant M as SIM7080G
    participant R as Réseau Orange (LTE-M)

    E->>P: DC3 = 3,0 V (modem), BLDO1 = 3,3 V (niveaux)
    E->>M: test AT ; sinon impulsion PWRKEY (GPIO 41)
    E->>M: AT+CPIN? (PIN optionnel, jamais retenté après refus)
    E->>M: CFUN=0, CNMP=38 (LTE), CMNB=1 (LTE-M), CGDCONT/CNCFG APN "TM", CFUN=1
    M->>R: inscription (itinérance acceptée, ≤ 90 s)
    E->>M: AT+CNACT=0,1 (liaison de données, ≤ 30 s)
    Note over E,M: TCP via AT+CAOPEN / CASEND / CARECV<br/>TLS fait par l'ESP32 au-dessus
    E->>M: AT+CPOWD=1 (extinction propre)
    E->>P: coupure DC3 et BLDO1
```

Broches LILYGO T-SIM7080G-S3 (exemples officiels LilyGO) : UART modem RX = GPIO 4,
TX = GPIO 5 ; PWRKEY = GPIO 41 ; DTR = GPIO 42 ; PMU en I2C SDA = 15 / SCL = 7.

### 3.5 Pile HTTPS (`report.cpp`)

```mermaid
flowchart LR
    HC["ArduinoHttpClient<br/>HTTP/1.1, keep-alive"] --> BC["BufferedClient (512 o)<br/>requête en un seul envoi"]
    BC --> TLS["SSLClient (mbedtls)<br/>racines root_ca.h<br/>SNI + nom d'hôte vérifiés"]
    TLS --> TCP["networkTcpClient()<br/>TinyGsmClient ou WiFiClient"]
```

- Le TLS est fait par l'ESP32, jamais par le modem : même vérification qu'en WiFi, aucun
  certificat à charger dans le modem.
- Racines acceptées : GTS Root R1 / R4 et ISRG Root X1 / X2 (Cloudflare alterne entre Google
  Trust Services et Let's Encrypt).
- SSLClient sans délai de lecture (`setHandshakeTimeout` seulement) : sinon il attend des
  enregistrements TLS entiers que le client TinyGSM n'annonce jamais.
- Une connexion par cycle, réutilisée par tous les rapports du cycle ; un nouvel essai si le
  serveur l'a fermée.

---

## 4. Add-on Battery Backend

```mermaid
flowchart TB
    subgraph main.py
        HTTP["BackendHTTPServer<br/>16 connexions max, timeout 15 s"]
        AUTH["api_key_valid<br/>temps constant"]
        VAL["parse_report<br/>types + bornes"]
        DB[("SQLite<br/>battery_state<br/>pending_commands")]
        MQTT["client paho-mqtt 1.6<br/>reconnexion auto, LWT"]
        OPT["load_batteries<br/>/data/options.json"]
    end
    HTTP --> AUTH --> VAL --> DB
    VAL --> MQTT
    MQTT -- "set ON/OFF" --> DB
    OPT --> HTTP
    OPT --> MQTT
```

| Élément | Détail |
|---|---|
| Options | `api_key` (masquée), `sensor_expire_after` (10800 s), `batteries` (liste `id` / `name`) |
| Validation | tension 0-70 V, courant ±1000 A, SOC / SOH entiers 0-100, `discharge_off` booléen, corps ≤ 4 Ko |
| Base | `battery_state` (dernier état), `pending_commands` (une commande en attente par batterie), `gateway_state` (version, demande et résultat de mise à jour), `settings` (réglages de la page) |
| Paquets `.ota` | dossier de l'add-on (`OTA_DIR`, `/config`), parcouru toutes les 60 s ; le paquet retenu est gardé en mémoire |
| Entités HA | 4 capteurs avec `state_class`, `expire_after`, `availability_topic` ; 1 interrupteur |
| Robustesse | démarre sans broker, reconnexion MQTT, arrêt propre sur SIGTERM, watchdog sur `/health` |
| Tests | `Battery Backend/tests/test_backend.py` (sans broker) |

---

## 5. Sécurité

| Menace | Protection |
|---|---|
| Interception / falsification du trafic | HTTPS vérifié par l'ESP32 (chaîne + nom d'hôte), Cloudflare devant l'add-on |
| Rapport ou commande forgés | Clé API (`X-API-Key`) comparée en temps constant, exigée sur `/report` et `/status` |
| Données invalides ou malveillantes | Validation stricte côté add-on ; trames BLE filtrées côté passerelle |
| Injection dans les sujets MQTT | Noms de batteries limités à `[a-z0-9_]` ; identifiants à `[A-Za-z0-9:_-]` |
| Valeur MQTT inattendue | Seuls `ON` / `OFF` déclenchent une commande |
| Faux firmware | Paquet signé (ECDSA P-256) vérifié par la passerelle avant téléchargement ; `/firmware` exige la clé API |
| Saturation du serveur | Corps ≤ 4 Ko, 16 connexions max, timeout de 15 s, logs échappés |
| Fuite de secrets | `include/secrets.h` hors git ; `api_key` masquée dans l'interface de l'add-on |
| Blocage de la SIM | Code PIN jamais retenté après un refus |
| Limites connues | BLE du BMS sans appairage ; pas de limitation des essais de clé par IP (IP de Cloudflare) |

---

## 6. Énergie et data

La passerelle est alimentée par le bord et le forfait LTE-M est facturé au Mo.

| Mesure | Effet |
|---|---|
| Deep sleep de 15 min entre les cycles | ESP32 et modem hors tension la plupart du temps |
| Modem allumé seulement s'il y a quelque chose à envoyer | Pas de radio si aucune batterie lue ou valeurs stables |
| Rapport seulement si changement (≥ 0,05 V, ≥ 1 A, ≥ 1 point de SOC, SOH, état de décharge) ou rapport de vie toutes les heures | Un seul envoi par heure quand rien ne bouge |
| Une connexion TLS par cycle, non fermée explicitement | Une négociation (~4 Ko) par cycle au lieu d'une par rapport |
| Requête HTTP en un seul envoi, valeurs à 2 décimales | Moins d'échanges AT et d'octets |
| Extinction propre du modem puis coupure de son alimentation | Pas de consommation du modem pendant la veille |
| Délais bornés + watchdog | Pas de cycle bloqué qui viderait la batterie |
| Firmware `*-release` | Aucune trace série, pas de pause au démarrage |

Ordre de grandeur, valeurs stables : un rapport par heure, environ 0,1 Mo/jour (estimation à
confirmer sur le portail Things Mobile).

---

## 7. Réglages liés entre eux

Ces valeurs sont réparties entre la passerelle et l'add-on et doivent être modifiées ensemble.

| Réglage passerelle (`config.h` / `config.cpp`) | Réglage add-on | Règle |
|---|---|---|
| identifiant de chaque entrée de `SECRET_BATTERIES` (`include/secrets.h`) | `id` de l'option `batteries` | Identiques, sinon rapport refusé (404) |
| `SECRET_API_KEY` (`include/secrets.h`) | option `api_key` | Identiques, longue et aléatoire |
| max(`REPORT_HEARTBEAT_S`, `CYCLE_INTERVAL_MS`) = 1 h | `GATEWAY_MAX_REPORT_GAP_S` (`main.py`) | Identiques |
| idem | option `sensor_expire_after` (10800 s) | Nettement supérieure, sinon capteurs « indisponible » entre deux rapports |
| `MAX_VOLTAGE_V`, `MAX_CURRENT_A`, SOC / SOH ≤ 100 | `LIMITS` (`main.py`) | Identiques |
| `SERVER_HOST`, `SERVER_PATH` | URL publique de l'add-on via Cloudflare | Cohérentes |
| `root_ca.h` | autorité du certificat Cloudflare | La racine de la chaîne présentée doit y figurer |
| `victron_ble.h`, `mppt.h` (codes d'erreur), `postMppt()` | `MPPT_ERRORS`, `parse_mppt_report` (`main.py`) | Mêmes codes et mêmes champs (§9) |
| `victron_ble.h`, `battery_protect.h` (codes d'erreur), `postProtect()` | `PROTECT_ERRORS`, `parse_protect_report` (`main.py`) | Mêmes codes et mêmes champs (§10) |
| `ota_package.h` (en-tête), `tools/paquet_ota.py` | lecture du paquet (`main.py`) | Même format (§8.1) |
| `OTA_CHUNK_SIZE` (32 Ko) | `MAX_FIRMWARE_CHUNK` (64 Ko) | Inférieur ou égal |
| `SECRET_OTA_PUBLIC_KEY` (`include/secrets.h`) | — | Clé publique de la clé privée qui signe les paquets |

---

## 8. Mise à jour à distance de la passerelle

Nouveau firmware livré par la liaison LTE-M, sans se déplacer au bateau. Toujours à l'initiative
de l'utilisateur, et toujours réversible : l'ancienne version reste dans l'autre emplacement de
la mémoire flash.

```mermaid
sequenceDiagram
    autonumber
    actor U as Utilisateur
    participant HA as Home Assistant
    participant AD as Add-on
    participant GW as Passerelle
    U->>U: compile puis signe (tools/paquet_ota.py) : passerelle-1.1.0.ota
    U->>AD: dépose le fichier sur la page de l'add-on
    AD->>HA: entité « Mise à jour » : 1.1.0 disponible
    U->>AD: Installer (page de l'add-on, ou entité de HA par MQTT)
    GW->>AD: POST /report {..., "fw": "1.0.0"}
    AD-->>GW: {"commands": [], "firmware": {"version": "1.1.0", "size": 737056}}
    Note over GW: commandes de décharge traitées d'abord
    GW->>AD: GET /firmware (en-tête de 160 octets)
    GW->>GW: signature vérifiée AVANT de télécharger le reste
    loop blocs de 32 Ko, reprise au cycle suivant si la liaison coupe
        GW->>AD: GET /firmware?version=1.1.0&offset=N&length=L
    end
    GW->>GW: SHA-256 relu depuis la flash, puis redémarrage
    alt batterie lue ET rapport accepté
        GW->>AD: POST /report {..., "fw": "1.1.0"}
        GW->>GW: version validée
    else plantage ou 3 essais sans succès
        GW->>GW: retour à l'ancienne version
        GW->>AD: POST /report {..., "fw": "1.0.0", "ota_err": "1.1.0:rollback"}
    end
    AD->>HA: version installée et résultat
```

### 8.1 Paquet `.ota`

En-tête de 160 octets, entiers petit-boutistes, suivi de l'image `firmware.bin` :

| Offset | Taille | Contenu |
|---|---|---|
| 0 | 8 | `HABGWOTA` |
| 8 | 4 | version du format (u32) = 1 |
| 12 | 4 | taille de l'image en octets (u32) |
| 16 | 32 | version `X.Y.Z` (ASCII, complétée par des octets nuls) ; X, Y, Z de 0 à 999 |
| 48 | 16 | carte `lilygo` ou `esp32dev` (ASCII, complétée par des octets nuls) |
| 64 | 32 | SHA-256 de l'image |
| 96 | 64 | signature ECDSA P-256 (r puis s, 32 octets chacun, gros-boutistes) du SHA-256 des octets 0 à 95 |

La clé privée ne quitte pas le PC de l'utilisateur ; la clé publique est compilée dans la
passerelle (`SECRET_OTA_PUBLIC_KEY`, `include/secrets.h`). Sans clé publique, la mise à jour à
distance est désactivée. L'add-on ne vérifie pas la signature (pas de cryptographie dans la
bibliothèque standard) : c'est la passerelle qui décide.

### 8.2 Échanges HTTP

- `POST /report`, champs facultatifs, envoyés dans le premier rapport accepté du cycle seulement :
  - `fw` : version en service, `X.Y.Z` ;
  - `ota_err` : `<version>:<code>`, dernier échec, répété jusqu'à ce qu'un rapport soit accepté.
    Codes : `no_key`, `header`, `signature`, `board`, `version`, `space`, `flash`, `download`,
    `hash`, `boot`, `rollback`.
  - Un champ mal formé est ignoré et journalisé, jamais refusé : un refus bloquerait les mesures
    et les commandes de décharge.
- Réponse : `"firmware": {"version", "size"}` (taille du paquet, en-tête compris) seulement si le
  rapport contient `fw`, si une installation est demandée et si `fw` est inférieure à la version
  demandée. Un `ota_err` pour la version demandée annule la demande ; `fw` égale ou supérieure la
  termine. Pendant un téléchargement, une réponse sans `firmware` vaut annulation.
- `GET /firmware?version=X.Y.Z&offset=N&length=L` (clé `X-API-Key`) : réponse 200 de `L` octets
  exactement (`Content-Length`, `application/octet-stream`, `Cache-Control: no-store, no-transform`).
  `L` de 1 à 65536 ; 400 si paramètres invalides ou hors du paquet ; 404 si cette version n'est
  pas demandée. Des paramètres plutôt que l'en-tête `Range` : comportement identique à travers
  un proxy.

### 8.3 Sujets MQTT

`homeassistant/update/gateway_firmware/{config,state,set}` : entité « Mise à jour » native de
Home Assistant (`installed_version`, `latest_version`, `in_progress`, `update_percentage`) ;
seule la valeur exacte `INSTALL`, non retenue, déclenche une installation.
`homeassistant/sensor/gateway_firmware_result/{config,state}` : dernier résultat, en clair.

### 8.4 Page de l'add-on

`page.html`, servie par l'ingress de Home Assistant (administrateurs seulement) sur le port interne
8099 : dépôt du paquet (enregistré sous `page.ota` dans `OTA_DIR`), installation, annulation,
suppression. Serveur distinct du port 8000, qui est public via Cloudflare : la page n'y existe pas.
Seul le proxy de Home Assistant (172.30.32.2) est accepté, et chaque action exige l'en-tête
`X-Requested-With: battery-backend` (requêtes forgées par un autre site). Pas de dépôt ni de
suppression pendant une installation : l'annuler d'abord.
La page règle aussi la journalisation des contrôles réussis du watchdog (désactivée par défaut).

### 8.5 Sûreté

- Jamais d'installation automatique ; la version doit être strictement supérieure à celle en
  service (un ancien paquet signé ne peut pas être rejoué).
- La mise à jour commence après les rapports et les commandes de décharge du cycle.
- Version à l'essai : jamais de deep sleep avant validation, car le bootloader ne vérifie pas
  l'état de l'image au réveil d'un deep sleep. Après 3 essais sans succès, retour arrière.
- Version validée puis muette : pendant la période probatoire (48 premiers rapports acceptés),
  12 h sans aucun rapport accepté provoquent aussi un retour à l'ancienne version, une seule fois
  (même si la cause est extérieure : réseau, serveur ou batterie injoignable).
- Si l'ancienne image est inutilisable, la nouvelle est gardée malgré un essai raté.
- Pendant une installation, l'add-on garde le paquet demandé même si une version plus haute est
  déposée ; retirer ou remplacer le paquet annule la demande.
- État de la passerelle en NVS (espace `ota`), relu par l'ancienne version après un retour
  arrière : ne pas changer le sens des clés existantes.
- Le paquet contient la clé API : ne jamais le versionner ni le publier.

---

## 9. MPPT Victron SmartSolar

Mesures et arrêt du chargeur en Bluetooth, sans câble. **Lecture validée sur le vrai MPPT le 29/12/2026 ;
arrêt et remise en marche du chargeur pas encore essayés.**

- Protocole GATT de VictronConnect, **non officiel** (rétro-ingénierie, sources dans
  `victron_protocol.h`), avec appairage par code PIN (`SECRET_MPPT_PIN`). L'annonce « Instant
  Readout » ne suffit pas : lecture seule, et sans tension des panneaux.
- `SECRET_MPPT_ADDRESS` (`include/secrets.h`) vide ou introuvable : aucune connexion, mais le nom et
  l'adresse des appareils Victron entendus remontent dans Home Assistant. Jamais de choix
  automatique : au port, ce pourrait être le MPPT d'un voisin.
- Le MPPT est lu seulement quand un rapport de batterie vient d'être accepté ; il ne déclenche jamais d'envoi et
  son échec ne bloque ni les batteries ni la mise à jour. Un code PIN refusé n'est pas retenté
  avant un redémarrage complet.
- `POST /mppt` après les batteries : `{"charger_off": false, "state": 3, "panel_v": 20.00,
  "panel_w": 100.00, "battery_v": 13.40, "battery_a": 7.30}` (mesure absente : `null`), ou
  `{"error": "not_found", "seen": "..."}`, ou les deux après une commande sans effet.
  Réponse : `charger_off` / `charger_on`, livrée après une lecture réussie, appliquée puis relue
  dans le même cycle. L'add-on la répète jusqu'à relire l'état voulu (ou `unchanged`).
- Courant des panneaux calculé par l'add-on (puissance / tension) : les modèles 10 à 20 A ne le
  donnent pas.
- Entités (`homeassistant/{sensor,switch}/victron_mppt*`), créées au premier rapport du MPPT :
  6 mesures, « Liaison » (diagnostic), interrupteur « Chargeur ».
- Aucune écriture si l'appareil ne donne aucune mesure de chargeur (erreur `model`) : avec des
  adresses inversées, elle couperait la sortie du BatteryProtect.
- L'arrêt reste mémorisé dans le MPPT. Pas d'échange avec le serveur tant qu'une version est à
  l'essai (§8.5). Si la passerelle tombe en panne chargeur arrêté, seul VictronConnect, à bord,
  peut le relancer.

---

## 10. Smart BatteryProtect Victron

État et commande de la sortie en Bluetooth (modèle du bord : 100 A). **Sur le vrai appareil : connexion et
PIN acceptés, lecture pas encore réussie (29/12/2026).** Le 12 V de la passerelle est pris AVANT le BatteryProtect : couper la
sortie ne la coupe pas. Ne jamais la déplacer sur la sortie, plus rien ne pourrait la rallumer à distance.

- Même protocole non officiel, même appairage et mêmes règles que le MPPT (§9) : pas de choix
  automatique de l'appareil, lecture seulement après un rapport de batterie accepté, rien pendant
  l'essai d'une nouvelle version, code PIN refusé jamais retenté avant un redémarrage complet.
  `SECRET_PROTECT_ADDRESS` et `SECRET_PROTECT_PIN` dans `include/secrets.h`.
- Instance 0 (3 pour le MPPT). Registres :

| Registre | Type | Contenu |
|---|---|---|
| `0x0100` | 4 octets | octets 1 et 2 : produit, petit-boutiste. Acceptés : `0xA3B1` (12/24 V 100 A), `0xA3B3` (48 V 100 A) ; sinon erreur `model` et aucune écriture |
| `0x0200` | u8 | mode demandé : **3 = marche**, 4 = arrêt (la valeur 1 du MPPT n'est jamais écrite) |
| `0xEDA8` | u8 | sortie réelle : 0 = coupée, autre = alimentée |
| `0xED8D` | s16, 0,01 V | tension d'entrée (facultatif, à valider) |
| `0xEDA9` | u16, 0,01 V | tension de sortie (facultatif, à valider) |
| `0x0207` | u32, bits | cause d'arrêt (facultatif, à valider) |

- Ouverture propre à cet appareil, dans l'ordre du projet victron-lorable-remote : caractéristique
  de contrôle lue avant les abonnements, un registre par demande. Avec l'ouverture du MPPT, la
  1.2.0 restait sans réponse sur le vrai appareil (29/12/2026).
- Champ facultatif `detail` des rapports d'échec (`/mppt` et `/protect`, 199 caractères au plus) :
  étapes et début des paquets reçus (`victron_ble.h`), écrits dans le journal de l'add-on seulement.
- `POST /protect`, après le MPPT : `{"switch_on": true, "output_on": true, "input_v": 13.40,
  "output_v": 13.38, "off_reason": 0}` (facultatif absent : `null`), ou `{"error": "not_found",
  "seen": "..."}`, ou les deux après une commande sans effet. `switch_on` = mode demandé,
  `output_on` = sortie réelle ; les deux sont toujours présents ensemble.
  Codes : les mêmes que le MPPT.
- Réponse : `output_off` / `output_on`. La commande est terminée quand `switch_on` relu correspond
  (ou `unchanged`). Une protection ou l'interrupteur filaire Remote peut garder la sortie coupée
  malgré `switch_on` : ce n'est pas une erreur, `output_on` le montre. Après une remise en
  marche, la passerelle relit la sortie jusqu'à 35 s (délai de reconnexion du mode Li-ion : 30 s).
- Entités (`homeassistant/{sensor,binary_sensor,switch}/victron_protect*`), créées au premier rapport :
  interrupteur « Sortie », « Sortie alimentée », tensions d'entrée et de sortie, « Cause d'arrêt »,
  « Liaison ». Seules les valeurs exactes `ON` / `OFF`, non retenues, déclenchent une commande.
- Jamais de coupure automatique : seulement à la demande de l'utilisateur. Une commande attend le
  prochain rapport (jusqu'à 1 h). Seuils et mode de protection ne sont jamais modifiés.

---

## 11. Arborescence

```
HA-Batterie-backend-addons/
├── ARCHITECTURE.md            # ce document
├── CONTEXT.md                 # état, historique, problèmes connus, feuille de route
├── CLAUDE.md                  # conventions et commandes
├── repository.yaml            # dépôt d'add-ons Home Assistant
├── Battery Backend/           # add-on (config.yaml, Dockerfile, run.sh, main.py, tests/, CHANGELOG.md)
└── Embedded/
    ├── bms_protocol.h         # protocole BMS partagé
    ├── esp32_gateway/         # passerelle PlatformIO (platformio.ini, include/, src/, tools/ : signature, tests/)
    ├── esp32_battery_simulator/   # faux BMS BLE (Arduino IDE)
    └── test_http_report_mock/     # test HTTP en WiFi (Arduino IDE)
```
