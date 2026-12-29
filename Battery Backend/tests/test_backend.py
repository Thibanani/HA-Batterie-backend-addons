"""
Tests du backend (bibliotheque standard + paho-mqtt) :

    python -m unittest discover -s "Battery Backend/tests" -v

MQTT est remplace par un faux client : aucun broker n'est necessaire.
"""

import contextlib
import hashlib
import http.client
import io
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

_TMP = tempfile.TemporaryDirectory()
os.environ["DB_PATH"] = os.path.join(_TMP.name, "test.db")
os.environ["API_KEY"] = "cle-de-test-suffisamment-longue"
os.environ["OTA_DIR"] = os.path.join(_TMP.name, "ota")
os.environ["OPTIONS_PATH"] = os.path.join(_TMP.name, "absent.json")  # -> batteries par defaut

import main  # noqa: E402

API_KEY = os.environ["API_KEY"]
KNOWN_ID = next(iter(main.BATTERIES))
UPDATE = "homeassistant/update/gateway_firmware"
RESULT = "homeassistant/sensor/gateway_firmware_result"


class FakeMessageInfo:
    def wait_for_publish(self, timeout=None):
        pass


class FakeMqtt:
    def __init__(self, connected=True):
        self.published = []
        self.subscribed = []
        self.connected = connected
        self.disconnected = False

    def publish(self, topic, payload=None, qos=0, retain=False):
        self.published.append((topic, payload, retain))
        return FakeMessageInfo()

    def subscribe(self, topic, qos=0):
        self.subscribed.append(topic)

    def is_connected(self):
        return self.connected

    def disconnect(self):
        self.disconnected = True

    def loop_stop(self):
        pass


def valid_report(**overrides):
    report = {
        "battery_mac": KNOWN_ID,
        "voltage_v": 13.25,
        "current_a": -2.4,
        "soc_pct": 75,
        "soh_pct": 98,
        "discharge_off": False,
    }
    report.update(overrides)
    return report


class BackendTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        main.init_db()
        cls.server = main.make_server("127.0.0.1", 0)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.mqtt = FakeMqtt()
        main.mqtt_client = self.mqtt
        with main.db() as conn:
            conn.execute("DELETE FROM pending_commands")
            conn.execute("DELETE FROM battery_state")
            conn.execute("DELETE FROM gateway_state")
            conn.execute("DELETE FROM settings")
        main.load_log_watchdog()

    def request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            if isinstance(body, (dict, list)):
                body = json.dumps(body)
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            try:
                payload = json.loads(raw) if raw else None
            except ValueError:
                payload = raw
            return resp.status, payload, resp
        finally:
            conn.close()

    def post_report(self, report, key=API_KEY):
        headers = {"Content-Type": "application/json"}
        if key is not None:
            headers["X-API-Key"] = key
        return self.request("POST", "/report", report, headers)


class AuthTests(BackendTestCase):
    def test_report_without_key_is_refused(self):
        status, _, _ = self.post_report(valid_report(), key=None)
        self.assertEqual(status, 401)

    def test_report_with_wrong_key_is_refused(self):
        status, _, _ = self.post_report(valid_report(), key="mauvaise-cle")
        self.assertEqual(status, 401)
        self.assertEqual(self.mqtt.published, [])

    def test_status_requires_key(self):
        self.assertEqual(self.request("GET", "/status")[0], 401)
        status, payload, _ = self.request("GET", "/status", headers={"X-API-Key": API_KEY})
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, dict)

    def test_health_is_public(self):
        status, payload, _ = self.request("GET", "/health")
        self.assertEqual((status, payload), (200, {"status": "ok"}))

    def test_empty_api_key_refuses_everything(self):
        saved, main.API_KEY = main.API_KEY, ""
        try:
            self.assertFalse(main.api_key_valid(""))
            self.assertEqual(self.post_report(valid_report(), key="")[0], 401)
        finally:
            main.API_KEY = saved

    def test_non_ascii_key_does_not_crash(self):
        self.assertFalse(main.api_key_valid("clé-étrange"))


class ReportValidationTests(BackendTestCase):
    def assertRejected(self, report, status=400):
        got, payload, _ = self.post_report(report)
        self.assertEqual(got, status, payload)
        self.assertEqual(self.mqtt.published, [])

    def test_valid_report_is_accepted_and_published(self):
        status, payload, _ = self.post_report(valid_report())
        self.assertEqual((status, payload), (200, {"commands": []}))
        topics = [t for t, _, _ in self.mqtt.published]
        slug = main.BATTERIES[KNOWN_ID]
        self.assertIn(f"homeassistant/sensor/{slug}/state", topics)
        self.assertIn(f"homeassistant/switch/{slug}_discharge/state", topics)

    def test_integer_voltage_is_accepted(self):
        self.assertEqual(self.post_report(valid_report(voltage_v=13))[0], 200)

    def test_wrong_types_are_rejected(self):
        for field, value in [
            ("voltage_v", "13.2"),
            ("current_a", None),
            ("soc_pct", True),
            ("soc_pct", 75.5),
            ("soh_pct", "98"),
            ("discharge_off", "false"),
            ("discharge_off", 0),
            ("battery_mac", 42),
        ]:
            with self.subTest(field=field, value=value):
                self.assertRejected(valid_report(**{field: value}))

    def test_out_of_range_values_are_rejected(self):
        for field, value in [
            ("voltage_v", -1),
            ("voltage_v", 500.0),
            ("current_a", 5000),
            ("soc_pct", 101),
            ("soh_pct", -5),
        ]:
            with self.subTest(field=field, value=value):
                self.assertRejected(valid_report(**{field: value}))

    def test_nan_and_infinity_are_rejected(self):
        for literal in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(literal=literal):
                body = json.dumps(valid_report()).replace("13.25", literal)
                self.assertRejected(body)

    def test_missing_field_is_rejected(self):
        report = valid_report()
        del report["soh_pct"]
        self.assertRejected(report)

    def test_suspicious_battery_ids_are_rejected(self):
        for battery_id in ["", "a/b", "battery#", "x" * 65, "AA:BB\n"]:
            with self.subTest(battery_id=battery_id):
                self.assertRejected(valid_report(battery_mac=battery_id))

    def test_unknown_battery_is_rejected(self):
        self.assertRejected(valid_report(battery_mac="00:00:00:00:00:00"), status=404)

    def test_malformed_bodies_are_rejected(self):
        for body in ["pas du json", "[1, 2]", "42", "[" * 3000]:
            with self.subTest(body=body[:20]):
                self.assertRejected(body)

    def test_oversized_body_is_rejected(self):
        report = valid_report(padding="x" * (main.MAX_BODY_SIZE + 1))
        self.assertRejected(report, status=413)


class HttpHardeningTests(BackendTestCase):
    def test_security_headers_and_no_python_version(self):
        _, _, resp = self.request("GET", "/health")
        self.assertEqual(resp.getheader("Server"), "BatteryBackend")
        self.assertEqual(resp.getheader("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store")

    def test_errors_are_json(self):
        status, payload, _ = self.request("GET", "/inexistant")
        self.assertEqual((status, payload), (404, {"error": "not found"}))

    def test_log_escapes_control_characters(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main.log("ligne\nFAUSSE LIGNE\x1b[31m")
        self.assertTrue(out.getvalue().endswith("] ligne\\x0aFAUSSE LIGNE\\x1b[31m\n"))
        self.assertEqual(out.getvalue().count("\n"), 1)

    def test_log_lines_are_timestamped(self):
        out = io.StringIO()
        before = datetime.now().replace(microsecond=0)
        with contextlib.redirect_stdout(out):
            main.log("MQTT connecte")
        after = datetime.now()
        match = re.fullmatch(r"\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] MQTT connecte\n", out.getvalue())
        self.assertIsNotNone(match, out.getvalue())
        logged = datetime.strptime(match.group(1), "%Y-%m-%d %H:%M:%S")
        self.assertTrue(before <= logged <= after)


class SlowClientTests(unittest.TestCase):
    """Serveur dedie avec un timeout court et une seule connexion a la fois."""

    def setUp(self):
        class FastTimeoutHandler(main.Handler):
            timeout = 0.5

        self.server = main.BackendHTTPServer(("127.0.0.1", 0), FastTimeoutHandler, max_connections=1)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def open_idle_connection(self):
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        sock.sendall(b"POST /report HTTP/1.1\r\n")  # requete jamais terminee
        return sock

    def test_slow_client_is_disconnected(self):
        with contextlib.redirect_stdout(io.StringIO()), self.open_idle_connection() as sock:
            start = time.monotonic()
            self.assertEqual(sock.recv(1024), b"")
            self.assertLess(time.monotonic() - start, 3)

    def test_connections_beyond_limit_are_refused(self):
        with contextlib.redirect_stdout(io.StringIO()) as out, self.open_idle_connection():
            time.sleep(0.2)  # laisse le serveur accepter la premiere connexion
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            with self.assertRaises((http.client.RemoteDisconnected, ConnectionError)):
                conn.request("GET", "/health")
                conn.getresponse()
            conn.close()
        self.assertIn("Trop de connexions simultanees", out.getvalue())


class PendingCommandTests(BackendTestCase):
    def test_pending_command_is_delivered_once(self):
        with main.db() as conn:
            conn.execute(
                "INSERT INTO pending_commands (mac, action) VALUES (?, ?)",
                (KNOWN_ID, "discharge_off"),
            )
        self.assertEqual(self.post_report(valid_report())[1], {"commands": ["discharge_off"]})
        self.assertEqual(self.post_report(valid_report())[1], {"commands": []})


class FakeMessage:
    def __init__(self, topic, payload, retain=False):
        self.topic = topic
        self.payload = payload
        self.retain = retain


class MqttCallbackTests(BackendTestCase):
    def pending(self):
        with main.db() as conn:
            return dict(conn.execute("SELECT mac, action FROM pending_commands").fetchall())

    def switch_message(self, payload, slug=None):
        slug = slug or main.BATTERIES[KNOWN_ID]
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_message(self.mqtt, None, FakeMessage(main.command_topic(slug), payload))

    def test_off_and_on_queue_the_matching_command(self):
        self.switch_message(b"OFF")
        self.assertEqual(self.pending(), {KNOWN_ID: "discharge_off"})
        self.switch_message(b"ON")
        self.assertEqual(self.pending(), {KNOWN_ID: "discharge_on"})

    def test_unexpected_payloads_are_ignored(self):
        for payload in [b"", b"on", b"TOGGLE", b"\xff\xfe", b"OFF; DROP TABLE"]:
            with self.subTest(payload=payload):
                self.switch_message(payload)
                self.assertEqual(self.pending(), {})

    def test_unknown_topic_is_ignored(self):
        self.switch_message(b"OFF", slug="inconnue")
        self.assertEqual(self.pending(), {})

    def test_callback_exception_does_not_escape(self):
        saved = main.db

        def broken_db():
            raise RuntimeError("base indisponible")

        main.db = broken_db
        try:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                main.on_message(self.mqtt, None, FakeMessage(main.command_topic(main.BATTERIES[KNOWN_ID]), b"OFF"))
        finally:
            main.db = saved

    def test_refused_connection_publishes_nothing(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 5)
        self.assertEqual((self.mqtt.published, self.mqtt.subscribed), ([], []))

    def test_connection_publishes_discovery_and_subscribes(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 0)
        self.assertEqual(
            sorted(self.mqtt.subscribed),
            sorted([main.command_topic(s) for s in main.BATTERIES.values()] + [UPDATE + "/set"]),
        )
        configs = [t for t, _, retain in self.mqtt.published if t.endswith("/config") and retain]
        self.assertEqual(len(configs), 5 * len(main.BATTERIES) + 2)


def gateway_error_codes(device_file):
    """Codes d'erreur que la passerelle peut envoyer, releves dans son code source."""
    folder = Path(__file__).resolve().parents[2] / "Embedded/esp32_gateway/src"
    codes = set()
    for name in ("victron_ble.cpp", device_file):
        for line in (folder / name).read_text(encoding="utf-8").splitlines():
            if re.search(r"\breturn\b|\berror = ", line):
                codes.update(re.findall(r'"([a-z_]+)"', line))
    return codes


class MpptTests(BackendTestCase):
    SENSOR = "homeassistant/sensor/victron_mppt"
    SWITCH = "homeassistant/switch/victron_mppt_charger"
    READING = {"charger_off": False, "state": 3, "panel_v": 20.0, "panel_w": 100.0,
               "battery_v": 13.4, "battery_a": 7.3}

    def post_mppt(self, report, key=API_KEY):
        with contextlib.redirect_stdout(io.StringIO()):
            return self.request("POST", "/mppt", report, {"X-API-Key": key})[:2]

    def last(self, topic):
        return [p for t, p, _ in self.mqtt.published if t == topic][-1]

    def switch(self, payload, retain=False):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_message(self.mqtt, None, FakeMessage(self.SWITCH + "/set", payload, retain))

    def test_reading_is_published(self):
        self.assertEqual(self.post_mppt(self.READING), (200, {"commands": []}))
        self.assertEqual(json.loads(self.last(self.SENSOR + "/state")), {
            "panel_v": 20.0, "panel_w": 100.0, "panel_a": 5.0,
            "battery_v": 13.4, "battery_a": 7.3, "state": "Bulk"})
        self.assertEqual(self.last(self.SWITCH + "/state"), "ON")
        self.assertEqual(self.last(self.SENSOR + "_link/state"), "OK")

    def test_night_and_missing_values(self):
        self.post_mppt({**self.READING, "panel_v": 0.4, "panel_w": 0, "state": 99})
        state = json.loads(self.last(self.SENSOR + "/state"))
        self.assertEqual((state["panel_a"], state["state"]), (0.0, "Inconnue (99)"))
        self.assertEqual(self.post_mppt({"charger_off": True, "panel_w": None})[0], 200)
        self.assertIsNone(json.loads(self.last(self.SENSOR + "/state"))["panel_a"])
        self.assertEqual(self.last(self.SWITCH + "/state"), "OFF")

    def test_entities_are_created_once_then_at_each_connection(self):
        def configs():
            return [t for t, _, _ in self.mqtt.published if "victron" in t and t.endswith("/config")]
        self.post_mppt(self.READING)
        self.post_mppt(self.READING)
        self.assertEqual((len(configs()), self.mqtt.subscribed), (8, [self.SWITCH + "/set"]))
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 0)
        self.assertEqual(len(configs()), 16)

    def test_command_is_repeated_until_the_state_is_read_back(self):
        self.switch(b"OFF")
        self.assertEqual(self.post_report(valid_report())[1], {"commands": []})
        self.assertEqual(self.post_mppt({"error": "connect"}), (200, {"commands": []}))
        off = {**self.READING, "charger_off": True}
        self.assertEqual(self.post_mppt(self.READING)[1], {"commands": ["charger_off"]})
        self.assertEqual(self.post_mppt(self.READING)[1], {"commands": ["charger_off"]})
        self.assertEqual(self.post_mppt(off)[1], {"commands": []})
        self.assertEqual(self.post_mppt(self.READING)[1], {"commands": []})
        self.switch(b"ON")
        self.assertEqual(self.post_mppt(off)[1], {"commands": ["charger_on"]})
        self.assertEqual(self.post_mppt({**off, "error": "unchanged"})[1], {"commands": []})
        self.assertEqual(self.post_mppt(off)[1], {"commands": []})

    def test_retained_or_unexpected_commands_are_ignored(self):
        self.switch(b"OFF", retain=True)
        self.switch(b"off")
        self.assertEqual(self.post_mppt(self.READING)[1], {"commands": []})

    def test_errors_are_explained(self):
        seen = "SmartSolar HQ1 c0:00:00:00:00:01 -60 dBm"
        self.post_mppt({"error": "not_configured", "seen": seen})
        link = self.last(self.SENSOR + "_link/state")
        self.assertIn("Adresse du MPPT", link)
        self.assertIn(seen, link)
        self.assertNotIn(self.SENSOR + "/state", [t for t, _, _ in self.mqtt.published])

    def test_absurd_value_is_dropped_without_blocking_the_command(self):
        self.switch(b"OFF")
        report = {**self.READING, "panel_v": 500, "state": 3.5, "battery_a": True}
        self.assertEqual(self.post_mppt(report)[1], {"commands": ["charger_off"]})
        state = json.loads(self.last(self.SENSOR + "/state"))
        self.assertEqual([state[k] for k in ("panel_v", "panel_a", "battery_a", "state")], [None] * 4)
        self.assertEqual(state["battery_v"], 13.4)

    def test_every_gateway_error_has_a_text(self):
        self.assertEqual(gateway_error_codes("mppt.cpp"), set(main.MPPT_ERRORS))

    def test_invalid_reports_are_refused(self):
        for report in [{}, [], {"charger_off": 1}, {"error": "X" * 30}, {"error": "a", "seen": "\n"}]:
            with self.subTest(report=report):
                self.assertEqual(self.post_mppt(report)[0], 400)
        self.assertEqual(self.post_mppt(self.READING, key="fausse")[0], 401)
        self.assertEqual(self.mqtt.published, [])


class ProtectTests(BackendTestCase):
    SENSOR = "homeassistant/sensor/victron_protect"
    POWERED = "homeassistant/binary_sensor/victron_protect_powered"
    SWITCH = "homeassistant/switch/victron_protect_output"
    READING = {"switch_on": True, "output_on": True, "input_v": 13.4, "output_v": 13.38,
               "off_reason": 0}
    OFF = {**READING, "switch_on": False, "output_on": False, "output_v": 0, "off_reason": 4}

    def post(self, report, path="/protect", key=API_KEY):
        headers = {} if key is None else {"X-API-Key": key}
        with contextlib.redirect_stdout(io.StringIO()) as self.out:
            return self.request("POST", path, report, headers)[:2]

    def commands(self, report, path="/protect"):
        status, body = self.post(report, path)
        self.assertEqual(status, 200)
        return body["commands"]

    def last(self, topic):
        return [(p, retain) for t, p, retain in self.mqtt.published if t == topic][-1]

    def measures(self):
        return json.loads(self.last(self.SENSOR + "/state")[0])

    def switch(self, payload, retain=False, topic=SWITCH):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_message(self.mqtt, None, FakeMessage(topic + "/set", payload, retain))

    def test_key_is_required(self):
        for key in (None, "fausse"):
            self.assertEqual(self.post(self.READING, key=key)[0], 401)
        self.assertEqual(self.mqtt.published, [])

    def test_reading_is_published(self):
        self.assertEqual(self.post(self.READING), (200, {"commands": []}))
        self.assertEqual(self.measures(),
                         {"input_v": 13.4, "output_v": 13.38, "off_reason": "Aucune"})
        self.assertEqual(self.last(self.SENSOR + "/state")[1], False)
        self.assertEqual(self.last(self.SWITCH + "/state"), ("ON", True))
        self.assertEqual(self.last(self.POWERED + "/state"), ("ON", False))
        self.assertEqual(self.last(self.SENSOR + "_link/state"), ("OK", True))

    def test_detail_is_logged_only(self):
        for path, topic in (("/protect", self.SENSOR), ("/mppt", "homeassistant/sensor/victron_mppt")):
            with self.subTest(path=path):
                self.assertEqual(self.commands({"error": "no_answer", "detail": "S21 I22:000100"}, path), [])
                self.assertIn("[S21 I22:000100]", self.out.getvalue())
                self.assertNotIn("S21", self.last(topic + "_link/state")[0])
                for bad in (1, "x" * 251, "a\nb", None):
                    self.assertEqual(self.commands({"error": "no_answer", "detail": bad}, path), [])
                    self.assertNotIn(" [", self.out.getvalue().split("demandes")[1].split("\n")[0])

    def test_optional_values_may_be_missing(self):
        self.assertEqual(self.commands({"switch_on": False, "output_on": False, "input_v": None}), [])
        self.assertEqual(self.measures(), {"input_v": None, "output_v": None, "off_reason": None})
        self.assertEqual(self.last(self.SWITCH + "/state")[0], "OFF")
        self.assertEqual(self.last(self.POWERED + "/state")[0], "OFF")

    def test_off_reasons(self):
        for reason, text in [
            (None, None), (0, "Aucune"), (0x01, "Pas de tension d'entrée"), (0x02, "Interrupteur"),
            (0x04, "Éteint par logiciel"), (0x08, "Commande à distance (bornes Remote)"),
            (0x10, "Protection active"), (0x20, "Crédit épuisé"), (0x40, "BMS"),
            (0x80, "Arrêt moteur détecté"), (0x100, "Analyse de la tension d'entrée"),
            (0x14, "Éteint par logiciel, Protection active"),
            (0x8000, "Inconnue (0x8000)"), (0x210, "Protection active, Inconnue (0x200)"),
        ]:
            with self.subTest(reason=reason):
                self.assertEqual(main.off_reason_text(reason), text)
        self.assertLessEqual(len(main.off_reason_text(0xFFFFFFFF)), 250)

    def test_errors_are_explained(self):
        seen = "BatteryProtect HQ2 c0:00:00:00:00:02 -60 dBm"
        self.post({"error": "not_found", "seen": seen})
        link = self.last(self.SENSOR + "_link/state")[0]
        self.assertIn("BatteryProtect introuvable", link)
        self.assertIn(seen, link)
        self.post({"error": "model"})
        self.assertEqual(self.last(self.SENSOR + "_link/state")[0],
                         "Modèle de BatteryProtect non pris en charge")
        self.post({"error": "nouveau_code", "seen": "x" * 200})
        link = self.last(self.SENSOR + "_link/state")[0]
        self.assertTrue(link.startswith("Échec (nouveau_code)"))
        self.assertLessEqual(len(link), 250)
        topics = [t for t, _, _ in self.mqtt.published]
        for topic in (self.SENSOR, self.POWERED, self.SWITCH):
            self.assertNotIn(topic + "/state", topics)

    def test_invalid_reports_are_refused(self):
        for report in [{}, [], {"switch_on": True}, {"output_on": True},
                       {"switch_on": True, "output_on": None},
                       {"switch_on": True, "error": "unchanged"},
                       {"switch_on": 1, "output_on": True}, {"switch_on": True, "output_on": "ON"},
                       {**self.READING, "error": "X" * 30}, {"error": 3},
                       {"error": "connect", "seen": "\n"}, {"error": "connect", "seen": "x" * 201}]:
            with self.subTest(report=report):
                self.assertEqual(self.post(report)[0], 400)
        self.assertEqual(self.mqtt.published, [])

    def test_every_gateway_error_has_a_text(self):
        self.assertEqual(gateway_error_codes("battery_protect.cpp"), set(main.PROTECT_ERRORS))
        self.assertEqual(set(main.PROTECT_ERRORS), set(main.MPPT_ERRORS) | {"model"})

    def test_absurd_values_are_dropped_without_blocking_the_command(self):
        self.switch(b"OFF")
        for bad in [{"input_v": 70.1, "output_v": -1, "off_reason": 2 ** 32},
                    {"input_v": "13", "output_v": True, "off_reason": 1.5}, {"off_reason": -1}]:
            with self.subTest(bad=bad):
                self.assertEqual(self.commands({**self.READING, **bad}), ["output_off"])
                self.assertEqual([self.measures()[key] for key in bad], [None] * len(bad))
                self.assertEqual(self.out.getvalue().count("BatteryProtect : mesure ignoree"), len(bad))
        self.commands({**self.READING, "input_v": 70, "off_reason": 2 ** 32 - 1})
        self.assertEqual(self.measures()["input_v"], 70)
        self.assertIsNotNone(self.measures()["off_reason"])

    def test_command_is_repeated_until_the_mode_is_read_back(self):
        self.switch(b"OFF")
        self.assertEqual(self.commands(self.READING), ["output_off"])
        self.assertEqual(self.commands({"error": "connect"}), [])   # lecture ratee
        self.assertEqual(self.commands({"error": "unchanged"}), [])  # sans lecture : gardee
        self.assertEqual(self.commands(self.READING), ["output_off"])
        self.assertEqual(self.commands(self.OFF), [])
        self.assertEqual(self.commands(self.READING), [])
        self.switch(b"ON")
        self.assertEqual(self.commands(self.OFF), ["output_on"])
        self.assertEqual(self.commands(self.READING), [])
        self.assertEqual(self.commands(self.OFF), [])

    def test_unchanged_ends_the_command(self):
        self.switch(b"OFF")
        self.assertEqual(self.commands(self.READING), ["output_off"])
        self.assertEqual(self.commands({**self.READING, "error": "unchanged"}), [])
        self.assertEqual(self.commands(self.READING), [])
        self.assertEqual(self.last(self.SWITCH + "/state")[0], "ON")

    def test_last_click_wins(self):
        self.switch(b"OFF")
        self.switch(b"ON")
        self.assertEqual(self.commands(self.READING), [])

    def test_output_kept_off_does_not_repeat_the_command(self):
        self.switch(b"ON")
        self.assertEqual(self.commands(self.OFF), ["output_on"])
        blocked = {**self.READING, "output_on": False, "output_v": 0, "off_reason": 0x08}
        self.assertEqual(self.commands(blocked), [])
        self.assertEqual(self.last(self.SWITCH + "/state")[0], "ON")
        self.assertEqual(self.last(self.POWERED + "/state")[0], "OFF")
        self.assertEqual(self.measures()["off_reason"], "Commande à distance (bornes Remote)")
        self.assertEqual(self.last(self.SENSOR + "_link/state")[0], "OK")
        # Sortie encore alimentee alors que l'arret est demande : la commande est aussi terminee.
        self.switch(b"OFF")
        self.assertEqual(self.commands({**self.OFF, "output_on": True}), [])
        self.assertEqual(self.commands(self.READING), [])

    def test_retained_or_unexpected_commands_are_ignored(self):
        self.switch(b"OFF", retain=True)
        for payload in (b"off", b" OFF", b"OFF\n", b"", b"0", b"\xff", b"output_off"):
            self.switch(payload)
        self.assertEqual(self.commands(self.READING), [])

    def test_commands_of_each_device_are_independent(self):
        self.switch(b"OFF")
        self.switch(b"OFF", topic=MpptTests.SWITCH)
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_message(self.mqtt, None, FakeMessage(
                main.command_topic(main.BATTERIES[KNOWN_ID]), b"OFF"))
        self.assertEqual(self.commands(self.READING), ["output_off"])
        self.assertEqual(self.commands(MpptTests.READING, "/mppt"), ["charger_off"])
        self.assertEqual(self.commands(valid_report(), "/report"), ["discharge_off"])
        # Terminer l'une ne termine pas les autres.
        self.assertEqual(self.commands(self.OFF), [])
        self.assertEqual(self.commands(MpptTests.READING, "/mppt"), ["charger_off"])
        self.switch(b"ON")
        self.commands({**MpptTests.READING, "charger_off": True}, "/mppt")
        self.assertEqual(self.commands(self.OFF), ["output_on"])

    def configs(self):
        return [(t, json.loads(p)) for t, p, retain in self.mqtt.published
                if "victron" in t and t.endswith("/config") and retain]

    def test_discovery(self):
        self.post(self.READING)
        configs = dict(self.configs())
        self.assertEqual({t: c["name"] for t, c in configs.items()}, {
            self.SENSOR + "_input_v/config": "Tension d'entrée",
            self.SENSOR + "_output_v/config": "Tension de sortie",
            self.SENSOR + "_off_reason/config": "Cause d'arrêt",
            self.SENSOR + "_link/config": "Liaison",
            self.POWERED + "/config": "Sortie alimentée",
            self.SWITCH + "/config": "Sortie",
        })
        self.assertEqual(len({c["unique_id"] for c in configs.values()}), 6)
        for topic, config in configs.items():
            with self.subTest(topic=topic):
                self.assertEqual(config["availability_topic"], main.AVAILABILITY_TOPIC)
                self.assertEqual((config["device"]["name"], config["device"]["model"]),
                                 ("BatteryProtect Victron", "Smart BatteryProtect"))
                self.assertIn(config["state_topic"], [t for t, _, _ in self.mqtt.published])
                expires = not topic.endswith(("_link/config", "_output/config"))
                self.assertEqual(config.get("expire_after"),
                                 main.SENSOR_EXPIRE_AFTER if expires else None)
        self.assertEqual(configs[self.POWERED + "/config"]["device_class"], "power")
        self.assertEqual(configs[self.SENSOR + "_link/config"]["entity_category"], "diagnostic")
        self.assertEqual(configs[self.SWITCH + "/config"]["command_topic"], self.SWITCH + "/set")

    def test_entities_are_created_once_then_at_each_connection(self):
        self.post({"error": "connect"})
        self.post(self.READING)
        self.assertEqual((len(self.configs()), self.mqtt.subscribed), (6, [self.SWITCH + "/set"]))
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 0)
        self.assertEqual(len(self.configs()), 12)
        self.assertEqual(self.mqtt.subscribed.count(self.SWITCH + "/set"), 2)


class HomeAssistantEntityTests(BackendTestCase):
    def discovery(self, slug):
        main.publish_discovery(self.mqtt, slug)
        return {t: json.loads(p) for t, p, _ in self.mqtt.published if t.endswith("/config")}

    def test_sensors_have_statistics_availability_and_expiry(self):
        configs = self.discovery("battery_1")
        voltage = configs["homeassistant/sensor/battery_1_voltage/config"]
        self.assertEqual(voltage["state_class"], "measurement")
        self.assertEqual(voltage["availability_topic"], main.AVAILABILITY_TOPIC)
        self.assertEqual(voltage["expire_after"], main.SENSOR_EXPIRE_AFTER)
        switch = configs["homeassistant/switch/battery_1_discharge/config"]
        self.assertEqual(switch["availability_topic"], main.AVAILABILITY_TOPIC)
        self.assertNotIn("expire_after", switch)

    def test_expiry_can_be_disabled(self):
        saved, main.SENSOR_EXPIRE_AFTER = main.SENSOR_EXPIRE_AFTER, 0
        try:
            configs = self.discovery("battery_1")
        finally:
            main.SENSOR_EXPIRE_AFTER = saved
        self.assertNotIn("expire_after", configs["homeassistant/sensor/battery_1_soc/config"])

    def test_online_is_announced_after_discovery(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 0)
        self.assertEqual(self.mqtt.published[-1], (main.AVAILABILITY_TOPIC, "online", True))

    def test_clean_stop_announces_offline(self):
        main.stop_mqtt()
        self.assertEqual(self.mqtt.published, [(main.AVAILABILITY_TOPIC, "offline", True)])
        self.assertTrue(self.mqtt.disconnected)

    def test_stop_without_connection_only_disconnects(self):
        self.mqtt.connected = False
        main.stop_mqtt()
        self.assertEqual(self.mqtt.published, [])
        self.assertTrue(self.mqtt.disconnected)

    def test_null_mqtt_service_values_do_not_crash_startup(self):
        # Broker absent : bashio peut renvoyer "null" ou rien pour le service MQTT.
        env = dict(os.environ, MQTT_HOST="", MQTT_PORT="null")
        result = subprocess.run(
            [sys.executable, "-c", "import main; print(main.MQTT_HOST, main.MQTT_PORT)"],
            cwd=str(Path(main.__file__).parent), env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines()[-1], "localhost 1883")

    def test_invalid_integer_option_falls_back_to_default_value(self):
        os.environ["TEST_ENTIER"] = "null"
        try:
            self.assertEqual(main._int_env("TEST_ENTIER", 900), 900)
        finally:
            del os.environ["TEST_ENTIER"]

    def test_default_expiry_covers_hourly_reports(self):
        self.assertGreater(main.SENSOR_EXPIRE_AFTER, main.GATEWAY_MAX_REPORT_GAP_S)

    def test_short_expiry_is_reported_at_startup(self):
        for value, warned in [(900, True), (3600, True), (10800, False), (0, False)]:
            with self.subTest(value=value):
                saved, main.SENSOR_EXPIRE_AFTER = main.SENSOR_EXPIRE_AFTER, value
                try:
                    with contextlib.redirect_stdout(io.StringIO()) as out:
                        main.check_expire_after()
                finally:
                    main.SENSOR_EXPIRE_AFTER = saved
                self.assertEqual("sensor_expire_after" in out.getvalue(), warned)


class BatteryOptionsTests(unittest.TestCase):
    def load(self, content):
        path = os.path.join(_TMP.name, "options.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        with contextlib.redirect_stdout(io.StringIO()) as out:
            batteries = main.load_batteries(path)
        return batteries, out.getvalue()

    def test_batteries_are_read_from_options(self):
        batteries, _ = self.load({"batteries": [
            {"id": "60:55:F9:21:CB:A2", "name": "service"},
            {"id": "60:55:F9:21:CB:A3", "name": "moteur_2"},
        ]})
        self.assertEqual(batteries, {"60:55:F9:21:CB:A2": "service", "60:55:F9:21:CB:A3": "moteur_2"})

    def test_invalid_and_duplicate_entries_are_ignored(self):
        batteries, out = self.load({"batteries": [
            {"id": "AA:01", "name": "ok"},
            {"id": "AA:02", "name": "a/b"},          # casserait les sujets MQTT
            {"id": "AA:03", "name": "#"},
            {"id": "AA 04", "name": "espace"},
            {"id": "AA:01", "name": "doublon_id"},
            {"id": "AA:05", "name": "ok"},           # doublon de nom
            "pas un objet",
            {"id": 42, "name": "type"},
        ]})
        self.assertEqual(batteries, {"AA:01": "ok"})
        self.assertEqual(out.count("Batterie ignoree"), 7)

    def test_missing_or_unreadable_options_fall_back_to_defaults(self):
        self.assertEqual(main.load_batteries(os.path.join(_TMP.name, "nope.json")), main.DEFAULT_BATTERIES)
        for content in ["{pas du json", {"api_key": "x"}, "[]"]:
            with self.subTest(content=content):
                self.assertEqual(self.load(content)[0], main.DEFAULT_BATTERIES)

    def test_empty_list_means_no_battery(self):
        batteries, out = self.load({"batteries": []})
        self.assertEqual(batteries, {})
        self.assertIn("aucune batterie valide", out)


def make_package(version="1.1.0", board="lilygo", image=None, **overrides):
    """Paquet .ota du contrat (ARCHITECTURE.md, 8.1), avec une signature factice."""
    if image is None:
        image = bytes(range(256)) * 400
    fields = {"magic": b"HABGWOTA", "format": 1, "size": len(image), "version": version.encode(),
              "board": board.encode(), "sha": hashlib.sha256(image).digest(), "signature": b"S" * 64}
    fields.update(overrides)
    header = struct.pack("<8sII32s16s32s64s", *fields.values())
    assert len(header) == 160
    return header + image


class OtaTestCase(BackendTestCase):
    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name
        self.addCleanup(setattr, main, "OTA_DIR", main.OTA_DIR)
        main.OTA_DIR = tmp.name
        self.forget_memory()

    @staticmethod
    def forget_memory():
        """Etat en memoire apres un redemarrage de l'add-on."""
        main.ota_package = main.ota_progress = None
        main._ota_files, main._ota_notices = {}, set()

    def drop(self, data, name="passerelle.ota"):
        path = os.path.join(self.dir, name)
        previous = os.stat(path).st_mtime_ns if os.path.exists(path) else 0
        with open(path, "wb") as f:
            f.write(data)
        # Horloge du systeme de fichiers peu precise : garantit une date differente.
        mtime = max(os.stat(path).st_mtime_ns, previous + 1_000_000)
        os.utime(path, ns=(mtime, mtime))

    def remove(self, name="passerelle.ota"):
        os.remove(os.path.join(self.dir, name))

    def scan(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            main.scan_ota_dir()
        return out.getvalue()

    def available(self):
        return main.ota_package and main.ota_package.version

    def install(self, payload=b"INSTALL", retain=False):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_message(self.mqtt, None, FakeMessage(UPDATE + "/set", payload, retain))

    def requested(self):
        return main.get_gateway_state().get("requested_version")

    def report(self, **fields):
        status, payload, _ = self.post_report(valid_report(**fields))
        self.assertEqual(status, 200, payload)
        return payload

    def firmware(self, query, key=API_KEY):
        return self.request("GET", "/firmware" + query, headers={"X-API-Key": key} if key else {})

    def block(self, version, offset, length):
        return self.firmware(f"?version={version}&offset={offset}&length={length}")

    def last(self, topic):
        return next((p for t, p, _ in reversed(self.mqtt.published) if t == topic), None)

    def state(self):
        return json.loads(self.last(UPDATE + "/state"))

    def result(self):
        return self.last(RESULT + "/state")

    def ready(self, data=None):
        """Passerelle en 1.0.0, paquet 1.1.0 depose, installation demandee."""
        data = data or make_package()
        self.report(fw="1.0.0")
        self.drop(data)
        self.scan()
        self.install()
        self.assertEqual(self.requested(), "1.1.0")
        return data


class OtaDetectionTests(OtaTestCase):
    def test_valid_package_is_offered(self):
        data = make_package()
        self.drop(data)
        self.assertIn("1.1.0", self.scan())
        self.assertEqual((self.available(), main.ota_package.data), ("1.1.0", data))
        self.assertEqual(self.state(), {"latest_version": "1.1.0", "in_progress": False,
                                        "update_percentage": None})

    def test_invalid_packages_are_logged_once_per_state(self):
        good = make_package()
        cases = {
            "vide": b"",
            "en-tete seul": good[:100],
            "tronque": good[:-1],
            "octet en trop": good + b"x",
            "sha": good[:-1] + b"\x01",
            "magique": make_package(magic=b"AUTRECHO"),
            "format": make_package(format=2),
            "image vide": make_package(image=b""),
            "carte": make_package(board="autre"),
            "carte bourree": make_package(board="lilygo\0x"),
        }
        for version in ["1.1", "1.1.0.0", "1.1.1000", "01.1.0", "v1.1.0", "1.1.0\n", "1.1.0\0x", ""]:
            cases[f"version {version!r}"] = make_package(version)
        for label, data in cases.items():
            with self.subTest(label):
                self.drop(data)
                self.assertIn("Paquet ignore", self.scan())
                self.assertIsNone(self.available())
                self.assertEqual(self.scan(), "")
        self.drop(good)
        self.scan()
        self.assertEqual(self.available(), "1.1.0")

    def test_unchanged_files_are_not_read_again(self):
        self.drop(make_package())
        self.drop(b"x" * 500, "faux.ota")
        self.scan()
        saved, main.load_ota_file = main.load_ota_file, None  # un appel leverait TypeError
        try:
            self.assertEqual(self.scan(), "")
        finally:
            main.load_ota_file = saved
        self.assertEqual(self.available(), "1.1.0")

    def test_file_modified_during_read_waits_for_next_scan(self):
        self.drop(make_package())
        saved = main._file_state
        calls = []

        def moving(path):
            calls.append(path)
            return saved(path)[0], len(calls)

        main._file_state = moving
        try:
            self.assertEqual(self.scan(), "")
        finally:
            main._file_state = saved
        self.assertIsNone(self.available())
        self.scan()
        self.assertEqual(self.available(), "1.1.0")

    def test_highest_version_wins_numerically(self):
        for version in ["1.9.0", "1.10.0", "0.99.99"]:
            self.drop(make_package(version), f"{version}.ota")
        self.scan()
        self.assertEqual(self.available(), "1.10.0")
        self.remove("1.10.0.ota")
        self.scan()
        self.assertEqual(self.available(), "1.9.0")
        self.assertEqual(main.ota_package.data, make_package("1.9.0"))

    def test_same_version_for_two_boards_prefers_lilygo(self):
        self.drop(make_package(board="esp32dev"), "z.ota")
        self.scan()
        self.assertEqual(main.ota_package.board, "esp32dev")
        self.drop(make_package(board="lilygo"), "a.ota")
        self.assertIn("deux cartes", self.scan())
        self.assertEqual(main.ota_package.board, "lilygo")
        self.assertEqual(self.scan(), "")

    def test_other_files_links_and_folders_are_ignored(self):
        self.drop(make_package(), "paquet.bin")
        os.mkdir(os.path.join(self.dir, "dossier.ota"))
        try:
            os.symlink(os.path.join(self.dir, "paquet.bin"), os.path.join(self.dir, "lien.ota"))
        except OSError:
            pass  # Windows sans droit de creer des liens
        self.assertEqual(self.scan(), "")
        self.assertIsNone(self.available())

    def test_size_and_file_count_are_bounded(self):
        with open(os.path.join(self.dir, "enorme.ota"), "wb") as f:
            f.truncate(main.MAX_OTA_IMAGE_SIZE + 161)
        self.assertIn("trop grand", self.scan())
        for i in range(main.MAX_OTA_FILES):
            self.drop(b"", f"{i}.ota")
        self.assertIn("les plus anciens sont ignores", self.scan())
        self.assertEqual(len(main._ota_files), main.MAX_OTA_FILES)

    def test_missing_folder_is_logged_once(self):
        main.OTA_DIR = os.path.join(self.dir, "absent")
        self.assertIn("absent", self.scan())
        self.assertEqual(self.scan(), "")

    def test_disappearance_cancels_the_request(self):
        self.ready()
        self.remove()
        self.scan()
        self.assertIsNone(self.requested())
        self.assertEqual(self.result(), "1.1.0 : installation annulée, le paquet a été retiré")
        self.assertEqual(self.state(), {"installed_version": "1.0.0", "latest_version": "1.0.0",
                                        "in_progress": False, "update_percentage": None})
        self.assertEqual(self.report(fw="1.0.0"), {"commands": []})
        self.assertEqual(self.block("1.1.0", 0, 160)[0], 404)

    def test_download_survives_file_being_copied_again(self):
        data = self.ready()
        self.drop(data[:5000])  # recopie en cours
        self.scan()
        self.assertEqual(self.block("1.1.0", 6000, 1000)[1], data[6000:7000])
        self.drop(data)
        self.scan()
        self.assertEqual(self.requested(), "1.1.0")

    def test_different_content_for_same_version_cancels_the_request(self):
        self.ready()
        other = make_package(image=b"autre image" * 100)
        self.drop(other)
        self.scan()
        self.assertIsNone(self.requested())
        self.assertIn("remplacé", self.result())
        self.assertEqual(main.ota_package.data, other)

    def test_higher_version_waits_for_the_end_of_the_installation(self):
        self.ready()
        self.drop(make_package("1.2.0"), "suivante.ota")
        self.scan()
        self.assertEqual((self.requested(), self.available()), ("1.1.0", "1.1.0"))
        self.report(fw="1.1.0")
        self.scan()
        self.assertEqual(self.available(), "1.2.0")
        self.assertEqual(self.state()["latest_version"], "1.2.0")


class OtaInstallTests(OtaTestCase):
    def test_full_update(self):
        data = make_package()
        self.report(fw="1.0.0")
        self.assertEqual(self.state()["latest_version"], "1.0.0")  # aucun paquet
        self.drop(data)
        self.scan()
        self.assertEqual(self.report(fw="1.0.0"), {"commands": []})  # pas encore demandee
        self.install()
        self.assertEqual(self.state(), {"installed_version": "1.0.0", "latest_version": "1.1.0",
                                        "in_progress": True, "update_percentage": None})
        self.assertEqual(self.report(fw="1.0.0"),
                         {"commands": [], "firmware": {"version": "1.1.0", "size": len(data)}})

        status, received, resp = self.block("1.1.0", 0, 160)
        self.assertEqual((status, received), (200, data[:160]))
        self.assertEqual(resp.getheader("Content-Type"), "application/octet-stream")
        self.assertEqual(resp.getheader("Content-Length"), "160")
        self.assertEqual(resp.getheader("Cache-Control"), "no-store, no-transform")
        self.wait_progress(0)
        self.assertEqual(self.state()["update_percentage"], 0)
        percents = []
        while len(received) < len(data):
            length = min(32768, len(data) - len(received))
            received += self.block("1.1.0", len(received), length)[1]
            self.wait_progress(len(received) * 100 // len(data) // 5 * 5)
            percents.append(self.state()["update_percentage"])
        self.assertEqual(received, data)
        self.assertEqual(percents, [30, 60, 95, 100])

        self.assertEqual(self.report(fw="1.1.0"), {"commands": []})
        self.assertIsNone(self.requested())
        self.assertEqual(self.result(), "1.1.0 : mise à jour réussie")
        self.assertEqual(self.state(), {"installed_version": "1.1.0", "latest_version": "1.1.0",
                                        "in_progress": False, "update_percentage": None})
        self.assertEqual(self.block("1.1.0", 0, 160)[0], 404)

    def wait_progress(self, percent):
        # La progression est enregistree juste apres l'envoi des octets.
        deadline = time.monotonic() + 3
        while main.ota_progress != percent and time.monotonic() < deadline:
            time.sleep(0.005)
        with main.ota_lock:  # publication terminee
            self.assertEqual(main.ota_progress, percent)

    def test_header_read_again_does_not_reset_progress(self):
        self.ready()
        self.block("1.1.0", 160, 60000)
        self.wait_progress(55)
        self.block("1.1.0", 0, 160)
        time.sleep(0.1)
        self.assertEqual(main.ota_progress, 55)

    def test_largest_block_is_exact(self):
        data = self.ready()
        self.assertEqual(self.block("1.1.0", 7, main.MAX_FIRMWARE_CHUNK)[1],
                         data[7:7 + main.MAX_FIRMWARE_CHUNK])

    def test_blocks_are_not_logged_one_by_one(self):
        self.ready()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            for offset in range(0, 2000, 100):
                self.block("1.1.0", offset, 100)
            self.wait_progress(0)
        self.assertNotIn("GET /firmware", out.getvalue())
        self.assertEqual(out.getvalue().count(" % envoyes"), 1)

    def test_every_failure_code_cancels_with_a_clear_result(self):
        for code, text in main.OTA_ERRORS.items():
            with self.subTest(code):
                self.ready()
                self.assertEqual(self.report(fw="1.0.0", ota_err=f"1.1.0:{code}"), {"commands": []})
                self.assertIsNone(self.requested())
                self.assertEqual(self.result(), f"1.1.0 : {text}")
                self.assertLess(len(self.result()), 255)
                self.assertFalse(self.state()["in_progress"])
                self.assertEqual(self.state()["latest_version"], "1.1.0")

    def test_rollback_text_and_date(self):
        self.ready()
        self.report(fw="1.0.0", ota_err="1.1.0:rollback")
        self.assertEqual(self.result(),
                         "1.1.0 : la nouvelle version n'a pas fonctionné, retour à l'ancienne")
        datetime.fromisoformat(main.get_gateway_state()["last_result_at"])

    def test_failure_of_another_version_keeps_the_request(self):
        self.ready()
        answer = self.report(fw="1.0.0", ota_err="1.0.5:download")
        self.assertEqual(answer["firmware"]["version"], "1.1.0")
        self.assertEqual(self.requested(), "1.1.0")
        self.assertTrue(self.result().startswith("1.0.5 : "))

    def test_newer_version_in_service_ends_the_request(self):
        self.ready()
        self.assertEqual(self.report(fw="1.3.0"), {"commands": []})
        self.assertIsNone(self.requested())
        self.assertEqual(self.state()["latest_version"], "1.3.0")

    def test_old_gateway_is_unchanged(self):
        self.ready()
        published = len(self.mqtt.published)
        self.assertEqual(self.report(), {"commands": []})
        self.assertEqual(len(self.mqtt.published), published + 2)  # batterie seulement
        self.assertEqual(self.requested(), "1.1.0")

    def test_pending_command_and_firmware_in_the_same_answer(self):
        self.ready()
        with main.db() as conn:
            conn.execute("INSERT INTO pending_commands VALUES (?, 'discharge_off')", (KNOWN_ID,))
        answer = self.report(fw="1.0.0")
        self.assertEqual(answer["commands"], ["discharge_off"])
        self.assertIn("firmware", answer)

    def test_unchanged_report_publishes_nothing_more(self):
        self.report(fw="1.0.0")
        self.mqtt.published.clear()
        self.report(fw="1.0.0")
        self.assertIsNone(self.last(UPDATE + "/state"))

    def test_unknown_error_code_is_shown_and_ends_the_request(self):
        self.ready()
        self.assertEqual(self.report(fw="1.0.0", ota_err="1.1.0:nouveau"), {"commands": []})
        state = main.get_gateway_state()
        self.assertNotIn("requested_version", state)
        self.assertIn("nouveau", state["last_result"])

    def test_invalid_fields_are_ignored_without_blocking_the_report(self):
        cases = [("fw", v) for v in (None, 1, "", "1.0", "1.0.0 ", "1.0.0\n", "1.0.1000", "\u0661.0.0")]
        cases += [("ota_err", v) for v in (None, [], "", "1.1.0", "1.1.0:", ":boot",
                                           "1.1:boot", "1.1.0:boot:boot", "1.1.0:boot\n")]
        for field, value in cases:
            with self.subTest(field=field, value=value):
                self.assertEqual(self.report(**{field: value}), {"commands": []})
        self.assertEqual(main.get_gateway_state(), {})

    def test_refused_report_changes_nothing(self):
        self.ready()
        before = main.get_gateway_state()
        fields = {"fw": "1.1.0", "ota_err": "1.1.0:boot"}
        self.assertEqual(self.post_report(valid_report(battery_mac="00:00", **fields))[0], 404)
        self.assertEqual(self.post_report(valid_report(soc_pct=101, **fields))[0], 400)
        self.assertEqual(self.post_report(valid_report(**fields), key="mauvaise")[0], 401)
        self.assertEqual(main.get_gateway_state(), before)

    def test_request_survives_a_restart(self):
        data = self.ready()
        self.drop(make_package("1.2.0"), "suivante.ota")
        self.forget_memory()
        self.assertEqual(self.report(fw="1.0.0"), {"commands": []})  # paquet pas encore relu
        self.scan()
        self.assertEqual(self.report(fw="1.0.0")["firmware"], {"version": "1.1.0", "size": len(data)})
        self.mqtt.published.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 0)
        self.assertEqual(self.state()["installed_version"], "1.0.0")
        self.assertTrue(self.state()["in_progress"])
        self.assertIn("en attente", self.result())


class OtaMqttTests(OtaTestCase):
    def test_discovery(self):
        with contextlib.redirect_stdout(io.StringIO()):
            main.on_connect(self.mqtt, None, {}, 0)
        update = json.loads(self.last(UPDATE + "/config"))
        self.assertEqual(update["command_topic"], UPDATE + "/set")
        self.assertEqual(update["state_topic"], UPDATE + "/state")
        self.assertEqual(update["payload_install"], "INSTALL")
        sensor = json.loads(self.last(RESULT + "/config"))
        self.assertEqual(sensor["state_topic"], RESULT + "/state")
        for config in (update, sensor):
            self.assertEqual(config["availability_topic"], main.AVAILABILITY_TOPIC)
            self.assertEqual(config["device"]["name"], "Passerelle")
        # Versions inconnues : cles absentes, jamais null.
        self.assertEqual(self.state(), {"in_progress": False, "update_percentage": None})
        self.assertTrue(all(retain for t, _, retain in self.mqtt.published if "gateway_firmware" in t))

    def test_retained_or_unexpected_messages_are_ignored(self):
        self.report(fw="1.0.0")
        self.drop(make_package())
        self.scan()
        self.install(retain=True)
        for payload in (b"", b"install", b"INSTALL ", b"ON", b"\xff"):
            self.install(payload)
        self.assertIsNone(self.requested())
        self.assertIsNone(self.result())

    def test_impossible_installations_are_explained(self):
        self.install()
        self.assertEqual(self.result(), "Installation refusée : aucun paquet disponible")
        self.drop(make_package())
        self.scan()
        self.install()
        self.assertIn("version de la passerelle inconnue", self.result())
        for fw in ("1.1.0", "1.10.0"):
            self.report(fw=fw)
            self.install()
            self.assertIn("n'est pas plus récente", self.result())
        self.assertIsNone(self.requested())

    def test_second_click_keeps_the_progress(self):
        self.ready()
        main.ota_progress = 40
        self.install()
        self.assertEqual(main.ota_progress, 40)


class FirmwareRequestTests(OtaTestCase):
    def test_key_is_required(self):
        self.ready()
        for key in (None, "mauvaise-cle"):
            self.assertEqual(self.firmware("?version=1.1.0&offset=0&length=160", key)[0], 401)
        self.assertEqual(self.firmware("", None)[0], 401)

    def test_invalid_parameters_are_rejected(self):
        size = len(self.ready())
        for query in [
            "", "?", "?version=1.1.0", "?version=1.1.0&offset=0",
            "?version=1.1.0&offset=0&length=0",
            f"?version=1.1.0&offset=0&length={main.MAX_FIRMWARE_CHUNK + 1}",
            "?version=1.1.0&offset=-1&length=10",
            "?version=1.1.0&offset=%2B1&length=10",
            "?version=1.1.0&offset=1_0&length=10",
            "?version=1.1.0&offset=0x1&length=10",
            "?version=1.1.0&offset=%D9%A1&length=10",
            "?version=1.1.0&offset=&length=10",
            "?version=1.1.0&offset=999999999&length=10",
            "?version=1.1&offset=0&length=10",
            "?version=1.1.0%0A&offset=0&length=10",
            "?version=1.1.0&offset=0&offset=5&length=10",
            "?version=1.1.0&offset=0&length=10&autre=1",
            "?version=1.1.0&offset=0&length=10&",
            f"?version=1.1.0&offset={size}&length=1",
            f"?version=1.1.0&offset={size - 5}&length=6",
        ]:
            with self.subTest(query):
                self.assertEqual(self.firmware(query)[0], 400)
        self.assertEqual(self.block("1.1.0", size - 5, 5)[0], 200)

    def test_only_the_requested_version_is_served(self):
        self.report(fw="1.0.0")
        self.drop(make_package())
        self.scan()
        self.assertEqual(self.block("1.1.0", 0, 160)[0], 404)  # disponible, pas demandee
        self.install()
        self.assertEqual(self.block("1.0.0", 0, 160)[0], 404)
        self.assertEqual(self.block("1.1.0", 0, 160)[0], 200)

    def test_other_paths_still_refuse_parameters(self):
        for path in ("/health?a=1", "/status?a=1", "/firmware/"):
            self.assertEqual(self.request("GET", path, headers={"X-API-Key": API_KEY})[0], 404)


class PageTests(OtaTestCase):
    """Page de l'add-on (ingress) : depot du paquet, installation, annulation."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, main, "PAGE_PEER", main.PAGE_PEER)
        main.PAGE_PEER = "127.0.0.1"
        server = main.make_page_server("127.0.0.1", 0)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.page_port = server.server_address[1]

    def page(self, method, path, body=None, headers=None):
        api_port, self.port = self.port, self.page_port
        try:
            if headers is None:
                headers = {"X-Requested-With": "battery-backend"}
            with contextlib.redirect_stdout(io.StringIO()):
                return self.request(method, path, body=body, headers=headers)[:2]
        finally:
            self.port = api_port

    def test_page_is_served(self):
        status, body = self.page("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<!DOCTYPE html>", body)

    def test_only_home_assistant_can_reach_the_page(self):
        main.PAGE_PEER = "172.30.32.2"
        for method, path in (("GET", "/"), ("GET", "/state"), ("POST", "/package"), ("POST", "/install")):
            self.assertEqual(self.page(method, path, body=b"x" if method == "POST" else None)[0], 403)

    def test_page_is_not_on_the_public_port(self):
        self.assertEqual(self.request("GET", "/")[0], 404)
        self.assertEqual(self.request("GET", "/state")[0], 404)
        for path in ("/package", "/install", "/cancel", "/delete", "/log-watchdog/on"):
            self.assertEqual(self.request("POST", path, headers={"X-API-Key": API_KEY})[0], 404)

    def test_action_without_the_page_header_is_refused(self):
        self.report(fw="1.0.0")
        self.assertEqual(self.page("POST", "/package", make_package(), headers={})[0], 403)
        self.assertIsNone(self.available())

    def test_upload_then_install(self):
        self.report(fw="1.0.0")
        data = make_package()
        status, state = self.page("POST", "/package", data)
        self.assertEqual(status, 200, state)
        self.assertEqual(state["package"], {"version": "1.1.0", "board": "lilygo", "size": len(data), "newer": True})
        self.assertEqual((state["installed"], state["requested"]), ("1.0.0", None))
        self.assertEqual(os.listdir(self.dir), [main.PAGE_PACKAGE])  # pas de fichier temporaire
        status, state = self.page("POST", "/install")
        self.assertEqual((status, state["requested"], state["progress"]), (200, "1.1.0", None))
        self.assertIn("firmware", self.report(fw="1.0.0"))
        self.assertEqual(self.block("1.1.0", 0, 160)[1], data[:160])
        self.report(fw="1.1.0")
        state = self.page("GET", "/state")[1]
        self.assertEqual((state["installed"], state["requested"]), ("1.1.0", None))
        self.assertFalse(state["package"]["newer"])
        self.assertEqual(state["last_result"], "1.1.0 : mise à jour réussie")
        self.assertRegex(state["last_report"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")

    def test_new_upload_replaces_the_previous_one(self):
        self.report(fw="1.0.0")
        self.page("POST", "/package", make_package("1.3.0"))
        self.page("POST", "/package", make_package("1.2.0"))
        self.assertEqual(self.available(), "1.2.0")

    def test_bad_uploads_are_refused(self):
        self.report(fw="1.1.0")
        cases = {b"MZ" + b"x" * 500: "paquet de mise à jour", make_package()[:-1]: "taille incorrecte",
                 make_package("1.1.0"): "déjà la 1.1.0", make_package("1.0.9"): "déjà la 1.1.0"}
        for data, reason in cases.items():
            status, payload = self.page("POST", "/package", data)
            self.assertEqual(status, 409)
            self.assertIn(reason, payload["error"])
        too_big = {"X-Requested-With": "battery-backend", "Content-Length": str(main.MAX_OTA_IMAGE_SIZE + 161)}
        self.assertEqual(self.page("POST", "/package", b"", headers=too_big)[0], 413)
        self.assertEqual(os.listdir(self.dir), [])

    def test_unwritable_folder_is_reported(self):
        main.OTA_DIR = os.path.join(self.dir, "absent")
        status, payload = self.page("POST", "/package", make_package())
        self.assertEqual(status, 409)
        self.assertIn("Enregistrement impossible", payload["error"])

    def test_install_needs_a_known_version(self):
        self.page("POST", "/package", make_package())
        status, payload = self.page("POST", "/install")
        self.assertEqual(status, 409)
        self.assertIn("inconnue", payload["error"])

    def test_cancel_keeps_the_package(self):
        self.ready()
        status, state = self.page("POST", "/cancel")
        self.assertEqual((status, state["requested"], state["package"]["version"]), (200, None, "1.1.0"))
        self.assertEqual(self.report(fw="1.0.0"), {"commands": []})
        self.assertEqual(self.block("1.1.0", 0, 160)[0], 404)
        self.assertEqual(self.page("POST", "/cancel")[0], 409)

    def test_nothing_changes_during_an_installation(self):
        self.ready()
        self.assertEqual(self.page("POST", "/package", make_package("1.2.0"))[0], 409)
        self.assertEqual(self.page("POST", "/delete")[0], 409)
        self.assertEqual((self.requested(), self.available()), ("1.1.0", "1.1.0"))

    def test_delete(self):
        self.page("POST", "/package", make_package())
        status, state = self.page("POST", "/delete")
        self.assertEqual((status, state["package"], os.listdir(self.dir)), (200, None, []))
        self.assertEqual(self.page("POST", "/delete")[0], 409)

    def health_log(self, path="/health"):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.request("GET", path)
        return out.getvalue()

    def test_watchdog_checks_are_logged_on_demand(self):
        self.addCleanup(setattr, main, "SUPERVISOR_IP", main.SUPERVISOR_IP)
        main.SUPERVISOR_IP = "127.0.0.1"
        self.assertIs(self.page("GET", "/state")[1]["log_watchdog"], False)
        self.assertEqual(self.health_log(), "")
        status, state = self.page("POST", "/log-watchdog/on")
        self.assertEqual((status, state["log_watchdog"]), (200, True))
        self.assertIn('"GET /health HTTP/1.1" 200', self.health_log())
        main.log_watchdog = False
        main.init_db()   # redemarrage de l'add-on : le reglage est conserve
        self.assertTrue(main.log_watchdog)
        self.assertIs(self.page("POST", "/log-watchdog/off")[1]["log_watchdog"], False)
        self.assertEqual(self.health_log(), "")

    def test_other_requests_are_always_logged(self):
        self.assertIn("/health", self.health_log())   # ne vient pas du Supervisor
        self.addCleanup(setattr, main, "SUPERVISOR_IP", main.SUPERVISOR_IP)
        main.SUPERVISOR_IP = "127.0.0.1"
        self.assertIn("404", self.health_log("/inexistant"))
        self.addCleanup(setattr, main.Handler, "_handle_get", main.Handler._handle_get)

        def failure(handler):
            raise main.HttpError(500, "panne")
        main.Handler._handle_get = failure
        self.assertIn('"GET /health HTTP/1.1" 500', self.health_log())

    def test_log_setting_needs_the_page_header(self):
        self.assertEqual(self.page("POST", "/log-watchdog/on", headers={})[0], 403)
        self.assertFalse(main.log_watchdog)


if __name__ == "__main__":
    unittest.main()
