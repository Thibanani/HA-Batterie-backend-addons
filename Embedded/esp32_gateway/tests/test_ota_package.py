"""Test PC des paquets de mise a jour : outil tools/paquet_ota.py contre src/ota_package.cpp.

Depuis Embedded/esp32_gateway (Linux ou WSL) :
    python3 tests/test_ota_package.py -v
Necessite g++, mbedtls 2.28 comme la passerelle (apt install libmbedtls-dev) et pip install cryptography.
"""
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

RACINE = Path(__file__).resolve().parent.parent
OUTIL = RACINE / "tools" / "paquet_ota.py"
sys.path.insert(0, str(OUTIL.parent))
import paquet_ota  # noqa: E402

TAILLE_MAX = 0x640000


def faux_firmware(cle, version="1.1.0", carte="lilygo", plus=b""):
    return (b"\xe9" + bytes(range(256)) * 8 + f"HABGW_VERSION={version};\0HABGW_BOARD={carte};\0".encode()
            + paquet_ota.cle_publique_hex(cle).encode() + b"\0" + plus)


class TestPaquetOta(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.dossier = Path(cls.tmp.name)
        cls.programme = cls.dossier / "ota_check"
        subprocess.run(["g++", "-std=c++11", "-Wall", "-Wextra", "-Werror", "-fsanitize=address,undefined",
                        str(RACINE / "tests" / "ota_check.cpp"), str(RACINE / "src" / "ota_package.cpp"),
                        "-lmbedcrypto", "-o", str(cls.programme)], check=True)
        cls.cle = paquet_ota.creer_cle(cls.dossier / "cle.pem")
        cls.image = faux_firmware(cls.cle)
        cls.paquet = paquet_ota.signer(cls.image, cls.cle)[0]

    def passerelle(self, *args):
        return subprocess.run([str(self.programme), *args], check=True, capture_output=True,
                              text=True).stdout.strip()

    def verifier(self, paquet, cle=None, carte="lilygo", version="1.0.0", taille=TAILLE_MAX):
        fichier = self.dossier / "essai.ota"
        fichier.write_bytes(paquet)
        cle_hex = cle if isinstance(cle, str) else paquet_ota.cle_publique_hex(cle or self.cle)
        return self.passerelle("paquet", str(fichier), cle_hex, carte, version, str(taille))

    def outil(self, *args):
        return subprocess.run([sys.executable, str(OUTIL), *map(str, args)], capture_output=True, text=True)

    # ---------------- Passerelle ----------------
    def test_paquet_valide(self):
        self.assertEqual(len(self.paquet), 160 + len(self.image))
        self.assertEqual(self.verifier(self.paquet),
                         f"ok 1.1.0 lilygo {len(self.image)} {hashlib.sha256(self.image).hexdigest()}")

    def test_tout_octet_altere_est_refuse(self):
        for i in range(160):
            with self.subTest(octet=i):
                altere = bytearray(self.paquet)
                altere[i] ^= 1
                self.assertEqual(self.verifier(bytes(altere)), "header" if i < 12 else "signature")

    def test_signature_nulle(self):
        self.assertEqual(self.verifier(self.paquet[:96] + bytes(64) + self.image), "signature")

    def test_autre_cle_ou_cle_invalide(self):
        autre = paquet_ota.creer_cle(self.dossier / "autre.pem")
        self.assertEqual(self.verifier(self.paquet, cle=autre), "signature")
        bonne = paquet_ota.cle_publique_hex(self.cle)
        for cle in (bonne[:-2], bonne + "00", "04" + "0" * 128, "zz" + bonne[2:], bonne[:-1] + "g"):
            self.assertEqual(self.verifier(self.paquet, cle=cle), "signature")

    def test_carte_version_taille(self):
        self.assertEqual(self.verifier(self.paquet, carte="esp32dev"), "board")
        for version in ("1.1.0", "1.1.1", "2.0.0"):
            self.assertEqual(self.verifier(self.paquet, version=version), "version")
        self.assertEqual(self.verifier(self.paquet, taille=len(self.image) - 1), "space")
        self.assertTrue(self.verifier(self.paquet, taille=len(self.image)).startswith("ok "))

    def test_ordre_des_controles(self):
        altere = self.paquet[:150] + bytes(10) + self.image
        self.assertEqual(self.verifier(altere, carte="esp32dev", version="9.0.0", taille=1), "signature")
        self.assertEqual(self.verifier(self.paquet, carte="esp32dev", version="9.0.0", taille=1), "board")
        self.assertEqual(self.verifier(self.paquet, version="9.0.0", taille=1), "version")

    def test_champs_signes_mais_invalides(self):
        for version, carte in (("1.1", "lilygo"), ("", "lilygo"), ("1.1.0" + "\0x", "lilygo"),
                               ("1" * 32, "lilygo"), ("1.1.0", ""), ("1.1.0", "l" * 16)):
            with self.subTest(version=version, carte=carte):
                self.assertEqual(self.verifier(
                    paquet_ota.construire_paquet(self.image, version, carte, self.cle)), "header")
        self.assertEqual(self.verifier(
            paquet_ota.construire_paquet(b"", "1.1.0", "lilygo", self.cle)), "header")

    def test_versions(self):
        for v in ("0.0.0", "1.0.0", "999.999.999", "10.20.30"):
            self.assertEqual(self.passerelle("version", v), "valide", v)
            self.assertIsNotNone(paquet_ota.VERSION_RE.fullmatch(v), v)
        for v in ("", "1", "1.0", "1.0.0.0", "1.0.0 ", "v1.0.0", "1..0", "1000.0.0", "01.0.0", "1.0.00", "1.-1.0"):
            self.assertEqual(self.passerelle("version", v), "invalide", v)
            self.assertIsNone(paquet_ota.VERSION_RE.fullmatch(v), v)
        for a, signe, b in (("1.0.0", "<", "1.0.1"), ("1.9.0", "<", "1.10.0"), ("2.0.0", ">", "1.999.999"),
                            ("1.2.3", "=", "1.2.3")):
            self.assertEqual(self.passerelle("version", a, b), signe)

    # ---------------- Outil ----------------
    def test_outil_de_bout_en_bout(self):
        cle = self.dossier / "sous" / "cle.pem"
        creation = self.outil("cle", "--cle", cle)
        self.assertEqual(creation.returncode, 0, creation.stderr)
        ligne = creation.stdout.strip().splitlines()[-1]
        self.assertRegex(ligne, r'^#define SECRET_OTA_PUBLIC_KEY "04[0-9a-f]{128}"$')
        if os.name == "posix":
            self.assertEqual(stat.S_IMODE(cle.stat().st_mode), 0o600)
        avant = cle.read_bytes()
        self.assertNotEqual(self.outil("cle", "--cle", cle).returncode, 0)
        self.assertEqual(cle.read_bytes(), avant)

        for carte, nom in (("lilygo", "passerelle-1.1.0.ota"), ("esp32dev", "passerelle-1.1.0-esp32dev.ota")):
            firmware = self.dossier / "firmware.bin"
            firmware.write_bytes(faux_firmware(paquet_ota.lire_cle(cle), carte=carte))
            resultat = self.outil("signer", firmware, "--cle", cle, "--sortie", self.dossier)
            self.assertEqual(resultat.returncode, 0, resultat.stderr)
            self.assertTrue(self.verifier((self.dossier / nom).read_bytes(), cle=ligne.split('"')[1],
                                          carte=carte).startswith("ok 1.1.0"))

    def test_refus_de_signer(self):
        autre = paquet_ota.creer_cle(self.dossier / "refus.pem")
        cas = {
            "pas une image": b"\x7f" + self.image[1:],
            "cle API factice": faux_firmware(self.cle, plus=b"TON_API_KEY"),
            "cle publique absente": faux_firmware(autre),
            "deux versions": faux_firmware(self.cle, plus=b"HABGW_VERSION=1.2.0;"),
            "deux cartes": faux_firmware(self.cle, plus=b"HABGW_BOARD=esp32dev;"),
            "sans marqueur": self.image.replace(b"HABGW_", b"XXXXX_"),
            "version invalide": faux_firmware(self.cle, version="1.1"),
            "carte inconnue": faux_firmware(self.cle, carte="autre"),
        }
        for nom, image in cas.items():
            with self.subTest(nom), self.assertRaises(paquet_ota.Erreur):
                paquet_ota.signer(image, self.cle)


if __name__ == "__main__":
    unittest.main()
