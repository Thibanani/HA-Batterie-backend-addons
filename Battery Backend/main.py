"""
Backend de l'add-on "Battery Backend" : recoit les rapports de l'ESP32
(POST /report), les publie en MQTT (format "MQTT Discovery" de Home
Assistant, donc les entites apparaissent automatiquement, sans YAML a
ecrire), et renvoie la commande en attente (coupure / retablissement
de la decharge) a appliquer au prochain reveil de l'ESP32.

Recoit de meme les mesures du MPPT Victron (POST /mppt) et renvoie l'arret ou la remise
en marche du chargeur ; de meme pour la sortie du Smart BatteryProtect (POST /protect).

Sert aussi a la passerelle son nouveau firmware (GET /firmware) : l'utilisateur
depose un paquet .ota et lance l'installation depuis la page de l'add-on dans
Home Assistant (page.html, port PAGE_PORT, jamais expose ; ARCHITECTURE.md, section 8).

Ecrit uniquement avec la bibliotheque standard (http.server, sqlite3,
json, secrets) + paho-mqtt, pour rester leger et eviter toute dependance a
compiler sur l'image Alpine/ARM de l'add-on.

Variables d'environnement (injectees par run.sh via bashio) :
  API_KEY, SENSOR_EXPIRE_AFTER, MQTT_HOST, MQTT_PORT, MQTT_USERNAME,
  MQTT_PASSWORD, DB_PATH
PAGE_PEER : seule adresse autorisee sur la page (le proxy de Home Assistant).
OTA_DIR (dossier des paquets .ota) vaut /config par defaut : le dossier de
l'add-on, monte par Home Assistant (config.yaml, map: addon_config).
La liste des batteries est lue dans les options de l'add-on (OPTIONS_PATH,
/data/options.json par defaut).
"""

import hashlib
import json
import os
import re
import secrets
import signal
import sqlite3
import struct
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import NamedTuple
from urllib.parse import parse_qsl

import paho.mqtt.client as mqtt


def _int_env(name: str, default: int) -> int:
    """Entier lu dans l'environnement ; valeur absente ou invalide ("null"...) -> defaut."""
    try:
        return int(os.environ.get(name, ""))
    except ValueError:
        return default


API_KEY = os.environ.get("API_KEY", "change-moi")
MQTT_HOST = os.environ.get("MQTT_HOST") or "localhost"
MQTT_PORT = _int_env("MQTT_PORT", 1883)
MQTT_USERNAME = os.environ.get("MQTT_USERNAME") or None
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD") or None
DB_PATH = os.environ.get("DB_PATH", "/data/batteries.db")
DISCOVERY_PREFIX = "homeassistant"
SUPERVISOR_IP = "172.30.32.2"   # adresse fixe : watchdog et page de l'add-on (ingress)


# Sans rapport pendant ce delai (s), les capteurs passent "indisponible" dans HA
# (passerelle muette). 0 = jamais. La passerelle envoie au moins un rapport par
# heure (REPORT_HEARTBEAT_S) : 3 h par defaut tolerent deux rapports manques.
SENSOR_EXPIRE_AFTER = max(0, _int_env("SENSOR_EXPIRE_AFTER", 10800))
GATEWAY_MAX_REPORT_GAP_S = 3600   # ecart maximal entre deux rapports de la passerelle
# Etat de l'add-on : "offline" est publie par le broker (LWT) si l'add-on disparait.
AVAILABILITY_TOPIC = "battery_backend/status"

# Cles livrees en exemple (add-on, sketches) : a ne jamais garder en service.
DEFAULT_API_KEYS = {"change-moi", "change-moi-en-vrai-secret", "TON_API_KEY"}
MIN_API_KEY_LENGTH = 16

MAX_BODY_SIZE = 4096  # octets ; un rapport de l'ESP32 en fait ~150
HTTP_PORT = 8000
SOCKET_TIMEOUT_S = 15      # coupe les clients trop lents (attaque "slowloris")
MAX_CONNECTIONS = 16       # connexions traitees en parallele, au-dela : refusees
BATTERY_ID_RE = re.compile(r"[A-Za-z0-9:_-]{1,64}")

# Bornes physiques acceptees (batteries LiFePO4 de 12 a 48 V).
LIMITS = {
    "voltage_v": (0.0, 70.0),
    "current_a": (-1000.0, 1000.0),
    "soc_pct": (0, 100),
    "soh_pct": (0, 100),
    # MPPT (modele 100/20, avec de la marge)
    "panel_v": (0.0, 150.0),
    "panel_w": (0.0, 5000.0),
    "battery_v": (0.0, 70.0),
    "battery_a": (0.0, 100.0),
    "state": (0, 255),
    # Smart BatteryProtect
    "input_v": (0.0, 70.0),
    "output_v": (0.0, 70.0),
    "off_reason": (0, 0xFFFFFFFF),
}

db_lock = threading.Lock()

# Caracteres de controle echappes dans les logs (anti injection de fausses lignes).
_LOG_ESCAPES = {c: f"\\x{c:02x}" for c in [*range(32), 127]}


def log(message: str):
    # Heure locale de Home Assistant : le Supervisor transmet son fuseau dans TZ.
    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{timestamp}] {message.translate(_LOG_ESCAPES)}", flush=True)


# ---------------- Batteries (option "batteries" de l'add-on) ----------------
OPTIONS_PATH = os.environ.get("OPTIONS_PATH", "/data/options.json")
# Le nom sert dans les sujets MQTT et les unique_id HA : pas de "/", "#", "+"...
SLUG_RE = re.compile(r"[a-z0-9_]{1,40}")
DEFAULT_BATTERIES = {
    "AA:BB:CC:DD:EE:FF": "battery_1",
    "11:22:33:44:55:66": "battery_2",
}


def load_batteries(path: str = OPTIONS_PATH) -> dict:
    """Lit {identifiant: nom} dans les options de l'add-on ; entrees invalides ignorees."""
    try:
        with open(path, encoding="utf-8") as f:
            options = json.load(f)
        entries = options["batteries"]
    except FileNotFoundError:
        log(f"{path} introuvable : batteries par defaut")
        return dict(DEFAULT_BATTERIES)
    except (OSError, ValueError, KeyError, TypeError):
        log(f"Option 'batteries' absente ou illisible dans {path} : batteries par defaut")
        return dict(DEFAULT_BATTERIES)

    batteries = {}
    for entry in entries if isinstance(entries, list) else []:
        battery_id = entry.get("id") if isinstance(entry, dict) else None
        slug = entry.get("name") if isinstance(entry, dict) else None
        if not (isinstance(battery_id, str) and BATTERY_ID_RE.fullmatch(battery_id)
                and isinstance(slug, str) and SLUG_RE.fullmatch(slug)):
            log(f"Batterie ignoree (id ou name invalide) : {str(entry)[:120]}")
            continue
        if battery_id in batteries or slug in batteries.values():
            log(f"Batterie ignoree (doublon) : {battery_id} / {slug}")
            continue
        batteries[battery_id] = slug
    if not batteries:
        log("ATTENTION : aucune batterie valide configuree, tous les rapports seront refuses")
    return batteries


BATTERIES = load_batteries()


@contextmanager
def db():
    with db_lock:
        conn = sqlite3.connect(DB_PATH)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def init_db():
    with db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS battery_state (
                mac TEXT PRIMARY KEY, voltage REAL, current REAL,
                soc INTEGER, soh INTEGER, discharge_off INTEGER,
                updated_at TEXT
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS pending_commands (
                mac TEXT PRIMARY KEY, action TEXT
            )"""
        )
        # Mise a jour de la passerelle : fw_version, requested_version,
        # last_result, last_result_at.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS gateway_state (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )"""
        )
        # Reglages modifies depuis la page de l'add-on : log_watchdog.
        conn.execute(
            """CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            )"""
        )
    load_log_watchdog()


# Journaliser aussi les controles reussis du watchdog. Garde en memoire : lu a chaque requete.
log_watchdog = False


def load_log_watchdog():
    global log_watchdog
    with db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'log_watchdog'").fetchone()
    log_watchdog = row is not None and row[0] == "1"


def set_log_watchdog(enabled: bool):
    global log_watchdog
    with db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('log_watchdog', ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if enabled else "0",))
        log_watchdog = enabled
    log(f"Journal des controles du watchdog {'active' if enabled else 'desactive'} depuis la page")


# ---------------- MQTT (paho-mqtt 1.6.x, API "v1") ----------------
mqtt_client = mqtt.Client()


def publish_discovery(client, slug: str):
    device = {
        "identifiers": [slug],
        "name": slug.replace("_", " ").title(),
        "manufacturer": "PowerQueen",
        "model": "LiFePO4 (BMS Bluetooth)",
    }

    # cle -> (unite, device_class, precision affichee, icone)
    sensors = {
        "voltage": ("V", "voltage", 2, None),
        "current": ("A", "current", 2, None),
        "soc": ("%", "battery", 0, None),
        "soh": ("%", None, 0, "mdi:battery-heart-variant"),
    }
    for key, (unit, device_class, precision, icon) in sensors.items():
        payload = {
            "name": f"{slug} {key}",
            "unique_id": f"{slug}_{key}",
            "state_topic": f"{DISCOVERY_PREFIX}/sensor/{slug}/state",
            "unit_of_measurement": unit,
            "value_template": f"{{{{ value_json.{key} }}}}",
            "state_class": "measurement",  # historique long terme (statistiques HA)
            "suggested_display_precision": precision,
            "availability_topic": AVAILABILITY_TOPIC,
            "device": device,
        }
        if device_class:
            payload["device_class"] = device_class
        if icon:
            payload["icon"] = icon
        if SENSOR_EXPIRE_AFTER:
            payload["expire_after"] = SENSOR_EXPIRE_AFTER
        client.publish(
            f"{DISCOVERY_PREFIX}/sensor/{slug}_{key}/config",
            json.dumps(payload), retain=True,
        )

    switch_payload = {
        "name": f"{slug} decharge",
        "unique_id": f"{slug}_discharge",
        "state_topic": f"{DISCOVERY_PREFIX}/switch/{slug}_discharge/state",
        "command_topic": command_topic(slug),
        "payload_on": "ON",
        "payload_off": "OFF",
        "icon": "mdi:battery-arrow-down",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device,
    }
    client.publish(
        f"{DISCOVERY_PREFIX}/switch/{slug}_discharge/config",
        json.dumps(switch_payload), retain=True,
    )


def command_topic(slug: str) -> str:
    return f"{DISCOVERY_PREFIX}/switch/{slug}_discharge/set"


# Seules ces deux valeurs sont acceptees : une valeur inattendue ne doit jamais
# retablir (ou couper) la decharge par erreur.
SWITCH_ACTIONS = {"OFF": "discharge_off", "ON": "discharge_on"}


def mqtt_callback(func):
    """Une exception dans un callback paho 1.6 arrete la boucle reseau : on la contient."""

    def wrapper(*args, **kwargs):
        try:
            func(*args, **kwargs)
        except Exception:
            log(f"Erreur dans le callback MQTT {func.__name__} :")
            traceback.print_exc()

    wrapper.__name__ = func.__name__
    return wrapper


# ---------------- MPPT Victron (ARCHITECTURE.md, section 9) ----------------
MPPT_SENSOR_TOPIC = f"{DISCOVERY_PREFIX}/sensor/victron_mppt"
MPPT_SWITCH_TOPIC = f"{DISCOVERY_PREFIX}/switch/victron_mppt_charger"
MPPT_PENDING_KEY = "#mppt"   # "#" est interdit dans un identifiant de batterie
MPPT_ACTIONS = {"OFF": "charger_off", "ON": "charger_on"}
MPPT_STATES = {
    0: "Pas de charge", 2: "Défaut", 3: "Bulk", 4: "Absorption", 5: "Float",
    7: "Égalisation manuelle", 245: "Démarrage", 247: "Égalisation automatique",
    252: "Commande externe",
}
# Codes envoyes par la passerelle (mppt.h) -> texte affiche dans Home Assistant.
MPPT_ERRORS = {
    "not_configured": "Adresse du MPPT à renseigner dans la passerelle",
    "not_found": "MPPT introuvable en Bluetooth",
    "connect": "Connexion impossible (VictronConnect ouvert ?)",
    "pin": "Code PIN refusé, plus d'essai avant un redémarrage",
    "pairing": "Appairage impossible",
    "service": "Service Bluetooth Victron introuvable",
    "no_answer": "Le MPPT ne répond pas aux demandes",
    "unchanged": "Commande sans effet sur le MPPT",
    "model": "L'appareil à cette adresse n'est pas un MPPT",
}


def publish_mppt_discovery(client):
    common = {
        "availability_topic": AVAILABILITY_TOPIC,
        "device": {
            "identifiers": ["victron_mppt"],
            "name": "MPPT Victron",
            "manufacturer": "Victron Energy",
            "model": "SmartSolar MPPT",
        },
    }
    # cle -> (nom, unite, device_class)
    sensors = {
        "panel_v": ("Tension solaire", "V", "voltage"),
        "panel_a": ("Courant solaire", "A", "current"),
        "panel_w": ("Puissance solaire", "W", "power"),
        "battery_v": ("Tension batterie", "V", "voltage"),
        "battery_a": ("Courant batterie", "A", "current"),
        "state": ("Phase de charge", None, None),
    }
    for key, (name, unit, device_class) in sensors.items():
        payload = {
            "name": name,
            "unique_id": f"victron_mppt_{key}",
            "state_topic": f"{MPPT_SENSOR_TOPIC}/state",
            "value_template": f"{{{{ value_json.{key} }}}}",
            **common,
        }
        if unit:
            payload.update(unit_of_measurement=unit, device_class=device_class,
                           state_class="measurement", suggested_display_precision=2)
        else:
            payload["icon"] = "mdi:solar-power"
        if SENSOR_EXPIRE_AFTER:
            payload["expire_after"] = SENSOR_EXPIRE_AFTER
        client.publish(f"{MPPT_SENSOR_TOPIC}_{key}/config", json.dumps(payload), retain=True)
    publish_victron_controls(client, MPPT_SENSOR_TOPIC, MPPT_SWITCH_TOPIC,
                             "Chargeur", "mdi:solar-power-variant", common)


def publish_victron_controls(client, sensor_topic, switch_topic, switch_name, switch_icon, common):
    """Entite "Liaison" et interrupteur d'un appareil Victron, et abonnement aux commandes."""
    client.publish(f"{sensor_topic}_link/config", json.dumps({
        "name": "Liaison",
        "unique_id": f"{sensor_topic.rpartition('/')[2]}_link",
        "state_topic": f"{sensor_topic}_link/state",
        "icon": "mdi:bluetooth",
        "entity_category": "diagnostic",
        **common,
    }), retain=True)
    client.publish(f"{switch_topic}/config", json.dumps({
        "name": switch_name,
        "unique_id": switch_topic.rpartition("/")[2],
        "state_topic": f"{switch_topic}/state",
        "command_topic": f"{switch_topic}/set",
        "payload_on": "ON",
        "payload_off": "OFF",
        "icon": switch_icon,
        **common,
    }), retain=True)
    client.subscribe(f"{switch_topic}/set", qos=1)


def queue_command(key: str, action: str):
    with db() as conn:
        conn.execute(
            "INSERT INTO pending_commands (mac, action) VALUES (?, ?) "
            "ON CONFLICT(mac) DO UPDATE SET action=excluded.action",
            (key, action),
        )
    log(f"Commande en attente pour {key} : {action}")


def publish_victron_link(device: str, sensor_topic: str, errors: dict, report: dict):
    """Publie l'etat de la liaison Bluetooth avec un appareil Victron."""
    link = "OK"
    if report["error"]:
        link = errors.get(report["error"], f"Échec ({report['error']})")
        if report["seen"]:
            link += f". Victron à portée : {report['seen']}"
        log(f"{device} : {link}" + (f" [{report['detail']}]" if report["detail"] else ""))
    mqtt_client.publish(f"{sensor_topic}_link/state", link[:250], retain=True)


def next_victron_command(key: str, current: str, error):
    """Commande a livrer apres une lecture reussie, ou None. "current" : action deja en effet."""
    # La commande n'est oubliee qu'une fois l'etat voulu relu, ou si l'appareil n'obeit pas :
    # une connexion Bluetooth ratee apres sa livraison ne doit pas la perdre.
    with db() as conn:
        row = conn.execute("SELECT action FROM pending_commands WHERE mac = ?", (key,)).fetchone()
        if row and (row[0] == current or error == "unchanged"):
            conn.execute("DELETE FROM pending_commands WHERE mac = ?", (key,))
            row = None
    return row[0] if row else None


def handle_mppt_report(report: dict):
    """Publie le rapport du MPPT ; renvoie la commande en attente, ou None."""
    if "mppt_seen" not in get_gateway_state():   # les entites n'existent qu'avec un MPPT
        set_gateway_state(mppt_seen="1")
        publish_mppt_discovery(mqtt_client)

    publish_victron_link("MPPT", MPPT_SENSOR_TOPIC, MPPT_ERRORS, report)
    if report["charger_off"] is None:   # pas de lecture : la commande attend la prochaine
        return None
    values = {key: report[key] for key in ("panel_v", "panel_w", "battery_v", "battery_a")}
    # Courant des panneaux non fourni par les modeles 10 a 20 A. Sous 1 V (nuit), nul.
    volts, watts = report["panel_v"], report["panel_w"]
    values["panel_a"] = (None if volts is None or watts is None
                         else round(watts / volts, 2) if volts >= 1 else 0.0)
    state = report["state"]
    values["state"] = None if state is None else MPPT_STATES.get(state, f"Inconnue ({state})")
    mqtt_client.publish(f"{MPPT_SENSOR_TOPIC}/state", json.dumps(values))
    mqtt_client.publish(f"{MPPT_SWITCH_TOPIC}/state",
                        "OFF" if report["charger_off"] else "ON", retain=True)

    return next_victron_command(
        MPPT_PENDING_KEY, "charger_off" if report["charger_off"] else "charger_on", report["error"])


# ---------------- Smart BatteryProtect Victron (ARCHITECTURE.md, section 10) ----------------
PROTECT_SENSOR_TOPIC = f"{DISCOVERY_PREFIX}/sensor/victron_protect"
PROTECT_POWERED_TOPIC = f"{DISCOVERY_PREFIX}/binary_sensor/victron_protect_powered"
PROTECT_SWITCH_TOPIC = f"{DISCOVERY_PREFIX}/switch/victron_protect_output"
PROTECT_PENDING_KEY = "#protect"
PROTECT_ACTIONS = {"OFF": "output_off", "ON": "output_on"}
# Bits de VE_REG_DEVICE_OFF_REASON_2.
PROTECT_OFF_REASONS = {
    0x01: "Pas de tension d'entrée",
    0x02: "Interrupteur",
    0x04: "Éteint par logiciel",
    0x08: "Commande à distance (bornes Remote)",
    0x10: "Protection active",
    0x20: "Crédit épuisé",
    0x40: "BMS",
    0x80: "Arrêt moteur détecté",
    0x100: "Analyse de la tension d'entrée",
}
PROTECT_ERRORS = {
    "not_configured": "Adresse du BatteryProtect à renseigner dans la passerelle",
    "not_found": "BatteryProtect introuvable en Bluetooth",
    "connect": "Connexion impossible (VictronConnect ouvert ?)",
    "pin": "Code PIN refusé, plus d'essai avant un redémarrage",
    "pairing": "Appairage impossible",
    "service": "Service Bluetooth Victron introuvable",
    "no_answer": "Le BatteryProtect ne répond pas aux demandes",
    "unchanged": "Commande sans effet sur le BatteryProtect",
    "model": "Modèle de BatteryProtect non pris en charge",
}


def publish_protect_discovery(client):
    common = {
        "availability_topic": AVAILABILITY_TOPIC,
        "device": {
            "identifiers": ["victron_protect"],
            "name": "BatteryProtect Victron",
            "manufacturer": "Victron Energy",
            "model": "Smart BatteryProtect",
        },
    }
    expiry = {"expire_after": SENSOR_EXPIRE_AFTER} if SENSOR_EXPIRE_AFTER else {}
    voltage = {"unit_of_measurement": "V", "device_class": "voltage",
               "state_class": "measurement", "suggested_display_precision": 2}
    sensors = {
        "input_v": ("Tension d'entrée", voltage),
        "output_v": ("Tension de sortie", voltage),
        "off_reason": ("Cause d'arrêt", {"icon": "mdi:information-outline"}),
    }
    for key, (name, details) in sensors.items():
        client.publish(f"{PROTECT_SENSOR_TOPIC}_{key}/config", json.dumps({
            "name": name,
            "unique_id": f"victron_protect_{key}",
            "state_topic": f"{PROTECT_SENSOR_TOPIC}/state",
            "value_template": f"{{{{ value_json.{key} }}}}",
            **details, **expiry, **common,
        }), retain=True)
    client.publish(f"{PROTECT_POWERED_TOPIC}/config", json.dumps({
        "name": "Sortie alimentée",
        "unique_id": "victron_protect_powered",
        "state_topic": f"{PROTECT_POWERED_TOPIC}/state",
        "device_class": "power",
        "payload_on": "ON",
        "payload_off": "OFF",
        **expiry, **common,
    }), retain=True)
    publish_victron_controls(client, PROTECT_SENSOR_TOPIC, PROTECT_SWITCH_TOPIC,
                             "Sortie", "mdi:power-socket", common)


def off_reason_text(reason):
    """Texte des causes d'arret (champ de bits) ; None si la cause n'a pas ete lue."""
    if reason is None:
        return None
    texts = [text for bit, text in PROTECT_OFF_REASONS.items() if reason & bit]
    unknown = reason & ~sum(PROTECT_OFF_REASONS)
    if unknown:
        texts.append(f"Inconnue (0x{unknown:X})")
    return (", ".join(texts) or "Aucune")[:250]   # Home Assistant refuse plus de 255 caracteres


def handle_protect_report(report: dict):
    """Publie le rapport du BatteryProtect ; renvoie la commande en attente, ou None."""
    if "protect_seen" not in get_gateway_state():
        set_gateway_state(protect_seen="1")
        publish_protect_discovery(mqtt_client)
    publish_victron_link("BatteryProtect", PROTECT_SENSOR_TOPIC, PROTECT_ERRORS, report)

    if report["switch_on"] is None:   # pas de lecture : la commande attend la prochaine
        return None
    mqtt_client.publish(f"{PROTECT_SENSOR_TOPIC}/state", json.dumps({
        "input_v": report["input_v"],
        "output_v": report["output_v"],
        "off_reason": off_reason_text(report["off_reason"]),
    }))
    mqtt_client.publish(f"{PROTECT_POWERED_TOPIC}/state", "ON" if report["output_on"] else "OFF")
    mqtt_client.publish(f"{PROTECT_SWITCH_TOPIC}/state",
                        "ON" if report["switch_on"] else "OFF", retain=True)
    # Pas "output_on" : une protection ou l'interrupteur Remote peut garder la sortie coupee.
    return next_victron_command(
        PROTECT_PENDING_KEY, "output_on" if report["switch_on"] else "output_off", report["error"])


# Sujet de commande -> (nom dans le journal, cle de la commande en attente, actions).
VICTRON_SWITCHES = {
    f"{MPPT_SWITCH_TOPIC}/set": ("MPPT", MPPT_PENDING_KEY, MPPT_ACTIONS),
    f"{PROTECT_SWITCH_TOPIC}/set": ("BatteryProtect", PROTECT_PENDING_KEY, PROTECT_ACTIONS),
}


# ---------------- Mise a jour de la passerelle (ARCHITECTURE.md, section 8) ----------------
OTA_DIR = os.environ.get("OTA_DIR") or "/config"
OTA_SCAN_INTERVAL_S = 60
MAX_OTA_FILES = 20                          # au-dela, les plus anciens sont ignores
MAX_OTA_IMAGE_SIZE = 0x640000               # 6400 Ko : emplacement d'application de la carte
MAX_FIRMWARE_CHUNK = 65536                  # octets par GET /firmware
FIRMWARE_SEND_SIZE = 8192                   # octets par envoi : SOCKET_TIMEOUT_S vaut pour chacun
OTA_PROGRESS_STEP = 5                       # pas (en %) de la progression publiee et journalisee

# En-tete : magique, format, taille de l'image, version, carte, SHA-256, signature.
OTA_HEADER = struct.Struct("<8sII32s16s32s64s")
OTA_MAGIC = b"HABGWOTA"
OTA_FORMAT = 1
OTA_BOARDS = ("esp32dev", "lilygo")         # a version egale, la derniere l'emporte
_VERSION_PART = r"(?:0|[1-9][0-9]{0,2})"    # 0 a 999, sans zero initial
VERSION_RE = re.compile(rf"{_VERSION_PART}\.{_VERSION_PART}\.{_VERSION_PART}")

# Codes de "ota_err" envoyes par la passerelle -> texte affiche dans Home Assistant.
OTA_ERRORS = {
    "no_key": "mise à jour à distance désactivée, la passerelle n'a pas de clé publique",
    "header": "paquet refusé, en-tête invalide",
    "signature": "paquet refusé, signature invalide",
    "board": "paquet refusé, prévu pour une autre carte",
    "version": "paquet refusé, version non supérieure à celle en service",
    "space": "paquet trop grand pour la mémoire de la passerelle",
    "flash": "erreur d'écriture dans la mémoire de la passerelle",
    "download": "téléchargement impossible après plusieurs essais",
    "hash": "fichier téléchargé corrompu, rien n'a été installé",
    "boot": "impossible de démarrer sur la nouvelle version, l'ancienne est conservée",
    "rollback": "la nouvelle version n'a pas fonctionné, retour à l'ancienne",
}

OTA_ERROR_RE = re.compile(r"[a-z_]{1,20}")   # un code inconnu est affiche tel quel

UPDATE_TOPIC = f"{DISCOVERY_PREFIX}/update/gateway_firmware"
RESULT_TOPIC = f"{DISCOVERY_PREFIX}/sensor/gateway_firmware_result"
INSTALL_PAYLOAD = b"INSTALL"


class InvalidPackage(ValueError):
    pass


class OtaPackage(NamedTuple):
    name: str       # nom du fichier
    version: str
    board: str
    header: bytes   # identifie le contenu (contient le SHA-256 et la signature)
    data: bytes     # paquet complet, en-tete compris


# Protege ota_package, ota_progress et toute sequence lecture-decision-ecriture de
# gateway_state. Toujours pris AVANT db_lock, jamais a l'interieur d'un "with db()".
ota_lock = threading.RLock()
ota_package = None      # paquet retenu, le seul dont les octets restent en memoire
ota_progress = None     # % telecharge par la passerelle (None : pas commence)
# Un seul parcours du dossier a la fois (thread periodique, page). Pris AVANT ota_lock.
_scan_lock = threading.Lock()
# Reserves au parcours du dossier : nom -> (etat du fichier, paquet sans octets ou None).
_ota_files = {}
_ota_notices = set()    # avertissements du dernier parcours, pour ne pas les repeter


def version_key(version: str) -> tuple:
    return tuple(int(part) for part in version.split("."))


def get_gateway_state() -> dict:
    with db() as conn:
        return dict(conn.execute("SELECT key, value FROM gateway_state").fetchall())


def set_gateway_state(**changes):
    """Enregistre les valeurs donnees (None = effacer) ; date tout nouveau resultat."""
    if "last_result" in changes:
        changes["last_result_at"] = datetime.now().astimezone().isoformat(timespec="seconds")
    with db() as conn:
        for key, value in changes.items():
            if value is None:
                conn.execute("DELETE FROM gateway_state WHERE key = ?", (key,))
            else:
                conn.execute(
                    "INSERT INTO gateway_state (key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )


def parse_ota_package(name: str, data: bytes) -> OtaPackage:
    """Valide un paquet .ota (sauf la signature, verifiee par la passerelle)."""
    if len(data) < OTA_HEADER.size:
        raise InvalidPackage("fichier incomplet")
    magic, fmt, size, version, board, digest, _ = OTA_HEADER.unpack_from(data)
    if magic != OTA_MAGIC:
        raise InvalidPackage("ce n'est pas un paquet de mise à jour")
    if fmt != OTA_FORMAT:
        raise InvalidPackage(f"format {fmt} inconnu")
    if size == 0 or size != len(data) - OTA_HEADER.size:
        raise InvalidPackage("taille incorrecte (copie en cours ou fichier tronqué)")
    # Un octet non ASCII ou nul au milieu reste dans le texte et fait echouer la suite.
    version = version.rstrip(b"\0").decode("latin-1")
    board = board.rstrip(b"\0").decode("latin-1")
    if not VERSION_RE.fullmatch(version):
        raise InvalidPackage("version invalide")
    if board not in OTA_BOARDS:
        raise InvalidPackage("carte inconnue")
    if hashlib.sha256(memoryview(data)[OTA_HEADER.size:]).digest() != digest:
        raise InvalidPackage("SHA-256 incorrect (fichier corrompu ou copie en cours)")
    return OtaPackage(name, version, board, data[:OTA_HEADER.size], data)


def _file_state(path: str) -> tuple:
    st = os.stat(path, follow_symlinks=False)
    return st.st_size, st.st_mtime_ns


def load_ota_file(name: str, state: tuple):
    """Lit et valide un fichier ; None s'il change pendant la lecture (copie en cours)."""
    path = os.path.join(OTA_DIR, name)
    max_size = OTA_HEADER.size + MAX_OTA_IMAGE_SIZE
    if state[0] > max_size:
        raise InvalidPackage(f"fichier trop grand (max {max_size} octets)")
    with open(path, "rb") as f:
        data = f.read(max_size + 1)
    if _file_state(path) != state:
        return None
    return parse_ota_package(name, data)


def list_ota_files(notices: set):
    """{nom: etat} des fichiers *.ota de OTA_DIR ; None si le dossier est illisible."""
    files = {}
    try:
        with os.scandir(OTA_DIR) as entries:
            for entry in entries:
                if entry.name.endswith(".ota") and entry.is_file(follow_symlinks=False):
                    try:
                        files[entry.name] = _file_state(entry.path)
                    except FileNotFoundError:
                        pass  # supprime entre-temps
    except FileNotFoundError:
        notices.add(f"Dossier {OTA_DIR} absent : pas de mise a jour de la passerelle")
    except OSError as e:
        notices.add(f"Dossier {OTA_DIR} illisible : {e.strerror}")
        return None
    if len(files) > MAX_OTA_FILES:
        notices.add(f"Plus de {MAX_OTA_FILES} paquets .ota : les plus anciens sont ignores")
    recent = sorted(files.items(), key=lambda item: (item[1][1], item[0]), reverse=True)
    return dict(recent[:MAX_OTA_FILES])


def scan_ota_dir():
    """Parcourt OTA_DIR et choisit le paquet a proposer (version la plus haute)."""
    global _ota_notices
    with _scan_lock:
        notices = set()
        files = list_ota_files(notices)
        if files is not None:
            packages = _read_packages(files, notices)
            _choose_package(packages, set(files) - {p.name for p in packages}, notices)
        for notice in sorted(notices - _ota_notices):
            log(notice)
        _ota_notices = notices


def _read_packages(files: dict, notices: set) -> list:
    """Paquets valides (sans leurs octets) ; ne relit que les fichiers modifies."""
    global _ota_files
    known = {}
    for name, state in files.items():
        if name in _ota_files and _ota_files[name][0] == state:
            known[name] = _ota_files[name]
            continue
        try:
            package = load_ota_file(name, state)
        except InvalidPackage as e:
            log(f"Paquet ignore : {name!r} : {e}")
            known[name] = (state, None)
        except OSError as e:
            notices.add(f"Paquet illisible : {name!r} : {e.strerror}")
        else:
            if package:
                known[name] = (state, package._replace(data=b""))
    _ota_files = known
    return [package for _, package in known.values() if package]


def _choose_package(packages: list, unusable: set, notices: set):
    """Retient un paquet ; annule l'installation demandee si le sien n'est plus la."""
    global ota_package, ota_progress
    with ota_lock:
        requested = get_gateway_state().get("requested_version")
        current = ota_package
        if requested:
            same_version = [p for p in packages if p.version == requested]
            # Installation en cours : on garde le meme contenu jusqu'au bout, meme si une
            # version plus haute arrive ou si le fichier est en train d'etre recopie.
            if current and current.version == requested:
                kept = [p for p in same_version if p.header == current.header]
                if not kept and current.name in unusable:
                    return
            else:
                kept = same_version
            if kept:
                packages = kept

        # A egalite complete, le nom du fichier rend le choix stable.
        chosen = max(packages, default=None, key=lambda p: (
            version_key(p.version), OTA_BOARDS.index(p.board), p.name))
        if chosen and len({p.board for p in packages if p.version == chosen.version}) > 1:
            notices.add(f"Version {chosen.version} presente pour deux cartes : "
                        f"{chosen.board} retenue ({chosen.name!r})")
        if chosen and current and chosen.header == current.header:
            chosen = current
        elif chosen:
            try:
                chosen = load_ota_file(chosen.name, _ota_files[chosen.name][0])
            except (OSError, InvalidPackage):
                chosen = None
            if chosen is None:
                return  # modifie a l'instant : on decidera au prochain passage

        cancelled = requested and not (chosen and kept)
        if chosen is current and not cancelled:
            return
        ota_package = chosen
        if chosen is not current:
            log(f"Mise a jour de la passerelle disponible : {chosen.version} ({chosen.board}, "
                f"{len(chosen.data)} octets, {chosen.name!r})" if chosen
                else "Plus de mise a jour de la passerelle disponible")
        if cancelled:
            ota_progress = None
            reason = ("le paquet a été remplacé, relancer l'installation" if same_version
                      else "installation annulée, le paquet a été retiré")
            log(f"Installation de {requested} annulee : paquet retire ou remplace")
            set_gateway_state(requested_version=None, last_result=f"{requested} : {reason}")
        publish_firmware_state(mqtt_client)


def ota_scan_loop():
    while True:
        time.sleep(OTA_SCAN_INTERVAL_S)
        safe_scan_ota_dir()


def safe_scan_ota_dir():
    try:
        scan_ota_dir()
    except Exception:  # ni le demarrage ni le thread ne doivent s'arreter
        log("Erreur pendant la recherche des paquets de mise a jour :")
        traceback.print_exc()


def publish_firmware_discovery(client):
    device = {
        "identifiers": ["battery_gateway"],
        "name": "Passerelle",
        "manufacturer": "LILYGO",
        "model": "T-SIM7080G-S3",
    }
    update = {
        "name": "Mise à jour",
        "unique_id": "gateway_firmware",
        "title": "Firmware de la passerelle",
        "device_class": "firmware",
        "state_topic": f"{UPDATE_TOPIC}/state",
        "command_topic": f"{UPDATE_TOPIC}/set",
        "payload_install": INSTALL_PAYLOAD.decode(),
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device,
    }
    result = {
        "name": "Résultat de la mise à jour",
        "unique_id": "gateway_firmware_result",
        "state_topic": f"{RESULT_TOPIC}/state",
        "icon": "mdi:update",
        "entity_category": "diagnostic",
        "availability_topic": AVAILABILITY_TOPIC,
        "device": device,
    }
    client.publish(f"{UPDATE_TOPIC}/config", json.dumps(update), retain=True)
    client.publish(f"{RESULT_TOPIC}/config", json.dumps(result), retain=True)


def publish_firmware_state(client):
    with ota_lock:  # garde les publications dans l'ordre des changements
        state = get_gateway_state()
        installed = state.get("fw_version")
        latest = installed
        # Un paquet plus ancien que la version en service n'est pas une mise a jour.
        if ota_package and (installed is None
                            or version_key(ota_package.version) > version_key(installed)):
            latest = ota_package.version
        in_progress = "requested_version" in state
        payload = {
            "in_progress": in_progress,
            "update_percentage": ota_progress if in_progress else None,
        }
        # Home Assistant refuse null pour les versions : cle omise si inconnue.
        if installed:
            payload["installed_version"] = installed
        if latest:
            payload["latest_version"] = latest
        client.publish(f"{UPDATE_TOPIC}/state", json.dumps(payload), retain=True)
        if "last_result" in state:
            client.publish(f"{RESULT_TOPIC}/state", state["last_result"], retain=True)


def request_install():
    """Demande l'installation du paquet disponible ; renvoie la raison d'un refus, ou None."""
    global ota_progress
    with ota_lock:
        state = get_gateway_state()
        installed = state.get("fw_version")
        if "requested_version" in state:
            log(f"Installation de {state['requested_version']} deja demandee")
            return None
        if ota_package is None:
            refusal = "aucun paquet disponible"
        elif installed is None:
            refusal = "version de la passerelle inconnue, attendre son prochain rapport"
        elif version_key(ota_package.version) <= version_key(installed):
            refusal = f"{ota_package.version} n'est pas plus récente que {installed}, en service"
        else:
            refusal = None
        if refusal:
            log(f"Installation refusee : {refusal}")
            set_gateway_state(last_result=f"Installation refusée : {refusal}")
        else:
            version = ota_package.version
            log(f"Installation de {version} demandee : la passerelle la fera a son prochain rapport")
            ota_progress = None
            set_gateway_state(
                requested_version=version,
                last_result=f"{version} : installation demandée, en attente de la passerelle",
            )
        publish_firmware_state(mqtt_client)
        return refusal


# ---------------- Actions de la page de l'add-on ----------------
PAGE_PACKAGE = "page.ota"   # un seul paquet depose par la page : le suivant le remplace


class ActionRefused(Exception):
    """Action impossible ; le message est affiche a l'utilisateur."""


def _refuse_while_installing():
    requested = get_gateway_state().get("requested_version")
    if requested:
        raise ActionRefused(f"Installation de {requested} en cours : l'annuler d'abord")


def save_uploaded_package(data: bytes):
    """Verifie puis enregistre le paquet envoye par la page."""
    try:
        package = parse_ota_package(PAGE_PACKAGE, data)
    except InvalidPackage as e:
        raise ActionRefused(f"Fichier refusé : {e}. Choisir le fichier .ota créé par paquet_ota.py.")
    with _scan_lock, ota_lock:
        _refuse_while_installing()
        installed = get_gateway_state().get("fw_version")
        if installed and version_key(package.version) <= version_key(installed):
            raise ActionRefused(f"Version {package.version} refusée : la passerelle a déjà la "
                                f"{installed}. Augmenter FIRMWARE_VERSION, recompiler et signer.")
        # Ecrit a cote puis renomme : jamais de fichier a moitie copie sous le nom final.
        path = os.path.join(OTA_DIR, PAGE_PACKAGE)
        try:
            with open(path + ".tmp", "wb") as f:
                f.write(data)
            os.replace(path + ".tmp", path)
        except OSError as e:
            log(f"Enregistrement de {path} impossible : {e.strerror}")
            raise ActionRefused(f"Enregistrement impossible : {e.strerror}")
    log(f"Paquet {package.version} ({package.board}) depose depuis la page")
    scan_ota_dir()


def cancel_install():
    global ota_progress
    with ota_lock:
        requested = get_gateway_state().get("requested_version")
        if not requested:
            raise ActionRefused("Aucune installation en cours")
        ota_progress = None
        log(f"Installation de {requested} annulee depuis la page")
        set_gateway_state(requested_version=None, last_result=f"{requested} : installation annulée")
        publish_firmware_state(mqtt_client)


def delete_package():
    with _scan_lock, ota_lock:
        _refuse_while_installing()
        if ota_package is None:
            raise ActionRefused("Aucun paquet à supprimer")
        try:
            os.remove(os.path.join(OTA_DIR, ota_package.name))
        except FileNotFoundError:
            pass
        except OSError as e:
            raise ActionRefused(f"Suppression impossible : {e.strerror}")
        log(f"Paquet {ota_package.name!r} supprime depuis la page")
    scan_ota_dir()


def get_page_state() -> dict:
    """Etat affiche par la page (dates en ISO 8601, converties par le navigateur)."""
    with db() as conn:
        last_report = conn.execute(
            "SELECT strftime('%Y-%m-%dT%H:%M:%SZ', MAX(updated_at)) FROM battery_state").fetchone()[0]
    with ota_lock:
        state = get_gateway_state()
        installed, requested = state.get("fw_version"), state.get("requested_version")
        package = ota_package and {
            "version": ota_package.version, "board": ota_package.board, "size": len(ota_package.data),
            "newer": installed is None or version_key(ota_package.version) > version_key(installed),
        }
        return {
            "installed": installed, "requested": requested, "package": package,
            "progress": ota_progress if requested else None, "last_report": last_report,
            "last_result": state.get("last_result"), "last_result_at": state.get("last_result_at"),
            "log_watchdog": log_watchdog,
        }


def handle_gateway_report(fw, ota_err):
    """Traite les champs "fw" et "ota_err" ; renvoie la mise a jour a proposer, ou None."""
    global ota_progress
    if fw is None and ota_err is None:
        return None
    with ota_lock:
        state = get_gateway_state()
        requested = state.get("requested_version")
        changes = {}
        if ota_err:
            version, code = ota_err
            log(f"Mise a jour {version} en echec sur la passerelle : {code}")
            changes["last_result"] = f"{version} : {OTA_ERRORS.get(code, f'échec ({code})')}"
            if version == requested:
                requested = changes["requested_version"] = None
        if fw and fw != state.get("fw_version"):
            log(f"Version de la passerelle : {fw}")
            changes["fw_version"] = fw
        if fw and requested and version_key(fw) >= version_key(requested):
            # Plus haute que la version demandee : passerelle reprogrammee par cable.
            log(f"Mise a jour {requested} terminee (version en service : {fw})")
            changes["last_result"] = (
                f"{fw} : mise à jour réussie" if fw == requested
                else f"{requested} : installation annulée, version {fw} déjà en service")
            requested = changes["requested_version"] = None
        if changes:
            if requested is None:
                ota_progress = None
            set_gateway_state(**changes)
            publish_firmware_state(mqtt_client)
        if fw and requested and ota_package and ota_package.version == requested:
            return {"version": requested, "size": len(ota_package.data)}
    return None


def get_requested_package(version: str):
    """Paquet dont l'installation est demandee, s'il s'agit de cette version."""
    with ota_lock:
        if (ota_package and ota_package.version == version
                and get_gateway_state().get("requested_version") == version):
            return ota_package
    return None


def record_firmware_progress(package: OtaPackage, end: int):
    """Met a jour la progression apres l'envoi des octets du paquet jusqu'a "end"."""
    global ota_progress
    with ota_lock:
        if get_requested_package(package.version) is not package:
            return  # demande terminee ou annulee pendant l'envoi
        if end <= OTA_HEADER.size and ota_progress is not None:
            return  # en-tete relu avant une reprise : ne pas repartir de 0 %
        percent = end * 100 // len(package.data)
        percent -= percent % OTA_PROGRESS_STEP
        if percent != ota_progress:
            ota_progress = percent
            log(f"Mise a jour {package.version} : {percent} % envoyes a la passerelle")
            publish_firmware_state(mqtt_client)


@mqtt_callback
def on_connect(client, userdata, flags, rc):
    if rc != 0:
        log(f"Connexion MQTT refusee : {mqtt.connack_string(rc)} (nouvel essai automatique)")
        return
    log("MQTT connecte")
    for slug in BATTERIES.values():
        publish_discovery(client, slug)
        client.subscribe(command_topic(slug), qos=1)
    publish_firmware_discovery(client)
    publish_firmware_state(client)
    client.subscribe(f"{UPDATE_TOPIC}/set", qos=1)
    seen = get_gateway_state()
    if "mppt_seen" in seen:
        publish_mppt_discovery(client)
    if "protect_seen" in seen:
        publish_protect_discovery(client)
    client.publish(AVAILABILITY_TOPIC, "online", qos=1, retain=True)


@mqtt_callback
def on_connect_fail(client, userdata):
    log(f"Broker MQTT injoignable ({MQTT_HOST}:{MQTT_PORT}), nouvel essai automatique")


@mqtt_callback
def on_disconnect(client, userdata, rc):
    if rc != 0:
        log(f"MQTT deconnecte de facon inattendue (code {rc}), reconnexion automatique")


@mqtt_callback
def on_message(client, userdata, msg):
    if msg.topic == f"{UPDATE_TOPIC}/set":
        if msg.retain:
            # Rejoue par le broker a chaque connexion : ce n'est pas un clic.
            log("Demande d'installation ignoree : message MQTT retenu")
        elif msg.payload != INSTALL_PAYLOAD:
            log(f"Demande d'installation ignoree : valeur inattendue {msg.payload[:20]!r}")
        else:
            request_install()
        return
    if msg.topic in VICTRON_SWITCHES:
        device, key, actions = VICTRON_SWITCHES[msg.topic]
        action = actions.get(msg.payload.decode("ascii", errors="replace"))
        if msg.retain or action is None:
            log(f"Commande du {device} ignoree : retenue ou inattendue {msg.payload[:20]!r}")
        else:
            queue_command(key, action)
        return
    # L'utilisateur a bascule le switch "decharge" dans Home Assistant.
    mac = next((m for m, s in BATTERIES.items() if command_topic(s) == msg.topic), None)
    if not mac:
        return
    payload = msg.payload.decode("ascii", errors="replace").strip()
    action = SWITCH_ACTIONS.get(payload)
    if action is None:
        log(f"Commande MQTT ignoree pour {mac} : valeur inattendue {payload[:20]!r}")
        return
    queue_command(mac, action)


def get_all_status():
    """Renvoie le dernier etat connu de chaque batterie (pour GET /status)."""
    result = {}
    with db() as conn:
        rows = conn.execute(
            "SELECT mac, voltage, current, soc, soh, discharge_off, updated_at "
            "FROM battery_state"
        ).fetchall()
    for mac, voltage, current, soc, soh, discharge_off, updated_at in rows:
        slug = BATTERIES.get(mac, mac)
        result[slug] = {
            "mac": mac,
            "voltage_v": voltage,
            "current_a": current,
            "soc_pct": soc,
            "soh_pct": soh,
            "discharge_off": bool(discharge_off),
            "updated_at": updated_at,
        }
    return result


# ---------------- Securite : cle API et validation des rapports ----------------
def api_key_valid(given) -> bool:
    """Compare la cle recue a API_KEY en temps constant (anti timing-attack)."""
    if not API_KEY or given is None:
        return False
    return secrets.compare_digest(given.encode("utf-8"), API_KEY.encode("utf-8"))


class InvalidReport(ValueError):
    pass


def _number(data: dict, key: str, integer: bool = False):
    value = data.get(key)
    allowed = int if integer else (int, float)
    # bool est un int en Python : on le refuse explicitement.
    if isinstance(value, bool) or not isinstance(value, allowed):
        raise InvalidReport(f"{key} manquant ou de type invalide")
    low, high = LIMITS[key]
    if not (low <= value <= high):  # rejette aussi NaN et l'infini
        raise InvalidReport(f"{key} hors plage ({low} a {high})")
    return value


# Champs de mise a jour mal formes : ignores, jamais refuses. La passerelle les repete
# jusqu'a ce qu'un rapport soit accepte : un refus bloquerait les mesures et les
# commandes de decharge.
def _version(value):
    if isinstance(value, str) and VERSION_RE.fullmatch(value):
        return value
    log(f"Champ fw ignore : {str(value)[:40]!r}")
    return None


def _ota_error(value):
    version, _, code = value.partition(":") if isinstance(value, str) else ("", "", "")
    if VERSION_RE.fullmatch(version) and OTA_ERROR_RE.fullmatch(code):
        return version, code
    log(f"Champ ota_err ignore : {str(value)[:40]!r}")
    return None


def parse_report(data) -> dict:
    """Valide le JSON d'un rapport ; renvoie un dict normalise ou leve InvalidReport."""
    if not isinstance(data, dict):
        raise InvalidReport("le corps doit etre un objet JSON")
    battery_id = data.get("battery_mac")
    if not isinstance(battery_id, str) or not BATTERY_ID_RE.fullmatch(battery_id):
        raise InvalidReport("battery_mac manquant ou invalide")
    discharge_off = data.get("discharge_off")
    if not isinstance(discharge_off, bool):
        raise InvalidReport("discharge_off doit etre un booleen")
    return {
        "mac": battery_id,
        "voltage": float(_number(data, "voltage_v")),
        "current": float(_number(data, "current_a")),
        "soc": _number(data, "soc_pct", integer=True),
        "soh": _number(data, "soh_pct", integer=True),
        "discharge_off": discharge_off,
        # Facultatifs : absents des rapports d'une passerelle ancienne.
        "fw": _version(data["fw"]) if "fw" in data else None,
        "ota_err": _ota_error(data["ota_err"]) if "ota_err" in data else None,
    }


def _parse_victron_report(data, device: str, states: tuple, measures: tuple) -> dict:
    """Valide le JSON d'un appareil Victron : une lecture (booleens "states", tous presents),
    un echec ("error"), ou les deux. Une mesure absente (null) ou aberrante vaut None."""
    if not isinstance(data, dict):
        raise InvalidReport("le corps doit etre un objet JSON")
    error, seen = data.get("error"), data.get("seen", "")
    if error is not None and not (isinstance(error, str) and OTA_ERROR_RE.fullmatch(error)):
        raise InvalidReport("error invalide")
    if not isinstance(seen, str) or len(seen) > 200 or not seen.isprintable():
        raise InvalidReport("seen invalide")
    detail = data.get("detail")   # aide au diagnostic : jamais une raison de refuser
    if not isinstance(detail, str) or len(detail) > 250 or not detail.isprintable():
        detail = ""
    report = {"error": error, "seen": seen, "detail": detail, **{key: data.get(key) for key in states}}
    if all(report[key] is None for key in states):
        if error is None:
            raise InvalidReport(f"{' et '.join(states)} ou error attendu")
    else:
        for key in states:
            if not isinstance(report[key], bool):
                raise InvalidReport(f"{key} doit etre un booleen")
    for key in measures:
        report[key] = None
        if data.get(key) is not None:
            try:
                report[key] = _number(data, key, integer=key in ("state", "off_reason"))
            except InvalidReport as e:
                log(f"{device} : mesure ignoree : {e}")   # ne doit pas bloquer les commandes
    return report


def parse_mppt_report(data) -> dict:
    return _parse_victron_report(data, "MPPT", ("charger_off",),
                                 ("panel_v", "panel_w", "battery_v", "battery_a", "state"))


def parse_protect_report(data) -> dict:
    return _parse_victron_report(data, "BatteryProtect", ("switch_on", "output_on"),
                                 ("input_v", "output_v", "off_reason"))


def parse_firmware_query(query: str) -> tuple:
    """Valide "version=X.Y.Z&offset=N&length=L" ; renvoie (version, offset, length)."""
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=3)
    except ValueError:
        raise HttpError(400, "parametres invalides")
    params = dict(pairs)
    if len(pairs) != 3 or set(params) != {"version", "offset", "length"}:
        raise HttpError(400, "parametres attendus : version, offset et length, une fois chacun")
    if not VERSION_RE.fullmatch(params["version"]):
        raise HttpError(400, "version invalide")
    for key in ("offset", "length"):
        if not re.fullmatch(r"[0-9]{1,8}", params[key]):
            raise HttpError(400, f"{key} invalide")
    offset, length = int(params["offset"]), int(params["length"])
    if not 1 <= length <= MAX_FIRMWARE_CHUNK:
        raise HttpError(400, f"length hors plage (1 a {MAX_FIRMWARE_CHUNK})")
    return params["version"], offset, length


# ---------------- Serveur HTTP ----------------
class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class Handler(BaseHTTPRequestHandler):
    server_version = "BatteryBackend"   # ne divulgue pas la version de Python
    timeout = SOCKET_TIMEOUT_S
    streaming = False                   # True : envoi d'un bloc de firmware commence

    def version_string(self):
        return self.server_version

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _dispatch(self, handler):
        try:
            handler()
        except HttpError as e:
            self._send_json(e.status, {"error": e.message})
        except (TimeoutError, ConnectionError):
            log(f"{self.client_address[0]} : connexion trop lente ou interrompue")
            self.close_connection = True
        except Exception:
            log("Erreur interne pendant le traitement d'une requete :")
            traceback.print_exc()
            if self.streaming:  # en-tetes deja partis : ne rien ajouter aux octets du bloc
                self.close_connection = True
            else:
                self._send_json(500, {"error": "erreur interne"})

    def _require_api_key(self):
        if not api_key_valid(self.headers.get("X-API-Key")):
            log(f"Cle API invalide depuis {self.client_address[0]}")
            raise HttpError(401, "cle API invalide")

    def _read_json_body(self):
        length_header = self.headers.get("Content-Length")
        if length_header is None:
            raise HttpError(411, "en-tete Content-Length requis")
        try:
            length = int(length_header)
        except ValueError:
            raise HttpError(400, "en-tete Content-Length invalide")
        if length <= 0:
            raise HttpError(400, "corps de requete vide")
        if length > MAX_BODY_SIZE:
            raise HttpError(413, f"corps de requete trop grand (max {MAX_BODY_SIZE} octets)")
        body = self.rfile.read(length)
        if len(body) != length:
            raise HttpError(400, "corps de requete incomplet")
        try:
            return json.loads(body)
        except (ValueError, RecursionError):
            raise HttpError(400, "JSON invalide")

    def do_GET(self):
        self._dispatch(self._handle_get)

    def do_POST(self):
        self._dispatch(self._handle_post)

    def _send_firmware(self, query: str):
        version, offset, length = parse_firmware_query(query)
        package = get_requested_package(version)
        if package is None:
            raise HttpError(404, "version non demandee")
        end = offset + length
        if end > len(package.data):
            raise HttpError(400, "bloc hors du paquet")
        self.streaming = True
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store, no-transform")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        # Le timeout de la socket borne chaque write() en entier : par petits envois,
        # une liaison lente mais vivante n'est pas coupee.
        for start in range(offset, end, FIRMWARE_SEND_SIZE):
            self.wfile.write(package.data[start:min(start + FIRMWARE_SEND_SIZE, end)])
        record_firmware_progress(package, end)

    def _handle_get(self):
        path, _, query = self.path.partition("?")
        if self.path == "/health":
            self._send_json(200, {"status": "ok"})
        elif self.path == "/status":
            self._require_api_key()
            self._send_json(200, get_all_status())
        elif path == "/firmware":
            self._require_api_key()
            self._send_firmware(query)
        else:
            raise HttpError(404, "not found")

    def _handle_post(self):
        if self.path not in ("/report", "/mppt", "/protect"):
            raise HttpError(404, "not found")
        self._require_api_key()

        if self.path != "/report":
            try:
                body = self._read_json_body()
                command = (handle_mppt_report(parse_mppt_report(body)) if self.path == "/mppt"
                           else handle_protect_report(parse_protect_report(body)))
            except InvalidReport as e:
                raise HttpError(400, str(e))
            self._send_json(200, {"commands": [command] if command else []})
            return

        try:
            report = parse_report(self._read_json_body())
        except InvalidReport as e:
            raise HttpError(400, str(e))

        mac = report["mac"]
        if mac not in BATTERIES:
            log(f"Rapport refuse : batterie inconnue {mac}")
            raise HttpError(404, "batterie inconnue")

        slug = BATTERIES[mac]
        voltage, current = report["voltage"], report["current"]
        soc, soh = report["soc"], report["soh"]
        discharge_off = report["discharge_off"]

        # Avant de retirer la commande en attente : une erreur ici ne doit pas la perdre.
        firmware = handle_gateway_report(report["fw"], report["ota_err"])

        with db() as conn:
            conn.execute(
                "INSERT INTO battery_state (mac, voltage, current, soc, soh, "
                "discharge_off, updated_at) VALUES (?, ?, ?, ?, ?, ?, datetime('now')) "
                "ON CONFLICT(mac) DO UPDATE SET voltage=excluded.voltage, "
                "current=excluded.current, soc=excluded.soc, soh=excluded.soh, "
                "discharge_off=excluded.discharge_off, updated_at=excluded.updated_at",
                (mac, voltage, current, soc, soh, int(discharge_off)),
            )
            row = conn.execute(
                "SELECT action FROM pending_commands WHERE mac = ?", (mac,)
            ).fetchone()
            pending = row[0] if row else None
            if pending:
                conn.execute("DELETE FROM pending_commands WHERE mac = ?", (mac,))

        # Republie l'etat reel dans Home Assistant (sensor + switch).
        mqtt_client.publish(
            f"{DISCOVERY_PREFIX}/sensor/{slug}/state",
            json.dumps({"voltage": voltage, "current": current, "soc": soc, "soh": soh}),
        )
        mqtt_client.publish(
            f"{DISCOVERY_PREFIX}/switch/{slug}_discharge/state",
            "OFF" if discharge_off else "ON",
            retain=True,
        )

        response = {"commands": [pending] if pending else []}
        if firmware:
            response["firmware"] = firmware
        self._send_json(200, response)

    def log_request(self, code="-", size="-"):
        # Firmware : la progression est journalisee a la place de chaque bloc.
        if self.streaming:
            return
        # Controle reussi du Supervisor, toutes les 2 min : masque par defaut. Un echec,
        # ou un appel a /health venu d'ailleurs, reste toujours journalise.
        if (not log_watchdog and code == 200 and self.path == "/health"
                and self.client_address[0] == SUPERVISOR_IP):
            return
        super().log_request(code, size)

    def log_message(self, fmt, *args):
        log(f"{self.address_string()} - {fmt % args}")


# Page de l'add-on (ingress) : Home Assistant authentifie l'utilisateur puis relaie ses
# requetes depuis PAGE_PEER. Serveur separe du port 8000, qui est public via Cloudflare.
PAGE_PORT = 8099                            # = ingress_port de config.yaml
PAGE_PEER = os.environ.get("PAGE_PEER") or SUPERVISOR_IP
PAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "page.html")
PAGE_ACTIONS = {
    "/install": request_install, "/cancel": cancel_install, "/delete": delete_package,
    "/log-watchdog/on": lambda: set_log_watchdog(True),
    "/log-watchdog/off": lambda: set_log_watchdog(False),
}


class PageHandler(Handler):
    def _check_peer(self):
        if self.client_address[0] != PAGE_PEER:
            log(f"Page refusee a {self.client_address[0]}")
            raise HttpError(403, "acces par Home Assistant seulement")

    def _handle_get(self):
        self._check_peer()
        if self.path == "/state":
            self._send_json(200, get_page_state())
        elif self.path == "/":
            with open(PAGE_PATH, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        else:
            raise HttpError(404, "not found")

    def _handle_post(self):
        self._check_peer()
        # Un autre site ne peut pas ajouter cet en-tete : pas d'action a l'insu de l'utilisateur.
        if self.headers.get("X-Requested-With") != "battery-backend":
            raise HttpError(403, "requete refusee")
        try:
            if self.path == "/package":
                save_uploaded_package(self._read_package())
            elif self.path in PAGE_ACTIONS:
                refusal = PAGE_ACTIONS[self.path]()
                if refusal:
                    raise ActionRefused(f"Installation refusée : {refusal}")
            else:
                raise HttpError(404, "not found")
        except ActionRefused as e:
            raise HttpError(409, str(e))
        self._send_json(200, get_page_state())

    def _read_package(self) -> bytes:
        max_size = OTA_HEADER.size + MAX_OTA_IMAGE_SIZE
        length = self.headers.get("Content-Length") or ""
        if not re.fullmatch(r"[0-9]{1,10}", length):
            raise HttpError(411, "taille du fichier inconnue")
        if int(length) > max_size:
            self.close_connection = True
            raise HttpError(413, f"Fichier trop grand (max {max_size} octets)")
        data = self.rfile.read(int(length))
        if len(data) != int(length):
            raise HttpError(400, "Envoi incomplet, recommencer")
        return data

    def log_request(self, code="-", size="-"):
        pass   # la page se rafraichit toute seule : les actions sont journalisees ailleurs


class BackendHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer qui borne le nombre de connexions traitees en parallele."""

    request_queue_size = MAX_CONNECTIONS

    def __init__(self, server_address, handler_class, max_connections=MAX_CONNECTIONS):
        super().__init__(server_address, handler_class)
        self._slots = threading.BoundedSemaphore(max_connections)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            log(f"Trop de connexions simultanees : {client_address[0]} refuse")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def make_server(host="0.0.0.0", port=HTTP_PORT, **kwargs):
    return BackendHTTPServer((host, port), Handler, **kwargs)


def make_page_server(host="0.0.0.0", port=PAGE_PORT):
    return BackendHTTPServer((host, port), PageHandler)


def check_api_key():
    if not API_KEY:
        log("ERREUR : l'option api_key est vide, tous les rapports seront refuses.")
    elif API_KEY in DEFAULT_API_KEYS or len(API_KEY) < MIN_API_KEY_LENGTH:
        log(
            "ATTENTION : la cle API est une valeur d'exemple ou fait moins de "
            f"{MIN_API_KEY_LENGTH} caracteres. Remplace-la par une valeur longue et "
            "aleatoire (ex. : python -c \"import secrets; print(secrets.token_urlsafe(32))\") "
            "dans l'add-on ET dans la passerelle."
        )


def check_expire_after():
    # Une valeur enregistree avant la 1.1.1 (900 s) n'est pas remplacee par le
    # nouveau defaut : les capteurs clignoteraient "indisponible" entre deux rapports.
    if 0 < SENSOR_EXPIRE_AFTER <= GATEWAY_MAX_REPORT_GAP_S:
        log(
            f"ATTENTION : sensor_expire_after = {SENSOR_EXPIRE_AFTER} s, alors que la passerelle "
            f"peut rester {GATEWAY_MAX_REPORT_GAP_S} s sans rapport : les capteurs passeront "
            "'indisponible' entre deux rapports. Regle-le a 10800 dans la configuration de l'add-on."
        )


def start_mqtt():
    if MQTT_USERNAME:
        mqtt_client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)
    mqtt_client.on_connect = on_connect
    mqtt_client.on_connect_fail = on_connect_fail
    mqtt_client.on_disconnect = on_disconnect
    mqtt_client.on_message = on_message
    mqtt_client.reconnect_delay_set(min_delay=1, max_delay=120)
    # Publie "offline" a notre place si l'add-on disparait sans se deconnecter.
    mqtt_client.will_set(AVAILABILITY_TOPIC, "offline", qos=1, retain=True)
    # connect_async + loop_start : le thread paho retente la connexion (premiere
    # comprise) tant que le broker est injoignable, le serveur HTTP demarre quand meme.
    mqtt_client.connect_async(MQTT_HOST, MQTT_PORT, keepalive=60)
    mqtt_client.loop_start()


def stop_mqtt():
    # Une deconnexion volontaire ne declenche pas le LWT : on annonce "offline" nous-memes.
    if mqtt_client.is_connected():
        try:
            mqtt_client.publish(AVAILABILITY_TOPIC, "offline", qos=1, retain=True).wait_for_publish(timeout=2)
        except (RuntimeError, ValueError):
            pass
    mqtt_client.disconnect()
    mqtt_client.loop_stop()


def main():
    check_api_key()
    check_expire_after()
    log("Batteries : " + (", ".join(f"{slug} ({bid})" for bid, slug in BATTERIES.items()) or "aucune"))
    init_db()
    # Premier passage avant de repondre : une installation demandee avant un
    # redemarrage de l'add-on reprend des le premier rapport.
    safe_scan_ota_dir()
    threading.Thread(target=ota_scan_loop, daemon=True).start()
    start_mqtt()

    server = make_server()
    page_server = make_page_server()
    threading.Thread(target=page_server.serve_forever, daemon=True).start()

    def request_stop(signum, frame):
        log("Arret demande, fermeture propre...")
        # shutdown() attend la fin de serve_forever() : a appeler depuis un autre thread.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    log(f"Serveur demarre sur le port {HTTP_PORT}")
    try:
        server.serve_forever()
    finally:
        server.server_close()
        page_server.shutdown()
        page_server.server_close()
        stop_mqtt()
        log("Serveur arrete")


if __name__ == "__main__":
    main()