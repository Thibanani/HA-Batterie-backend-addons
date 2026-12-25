#!/usr/bin/env python3
"""Prepare les mises a jour a distance de la passerelle (ARCHITECTURE.md, paragraphe 8).

Une seule fois, creer la cle de signature :
    python tools/paquet_ota.py cle
puis copier la ligne affichee dans include/secrets.h et televerser ce firmware par USB.

A chaque nouvelle version (FIRMWARE_VERSION dans src/version.h) :
    pio run -e lilygo-release
    python tools/paquet_ota.py signer .pio/build/lilygo-release/firmware.bin
puis deposer passerelle-X.Y.Z.ota dans le dossier de l'add-on.

Necessite Python 3 et le paquet "cryptography" (pip install cryptography).
"""
import argparse
import hashlib
import os
import re
import struct
import sys
from pathlib import Path

try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
except ImportError:
    sys.exit("Paquet Python manquant : pip install cryptography")

CLE_PAR_DEFAUT = Path.home() / ".ha-batterie" / "cle_ota.pem"
SORTIE_PAR_DEFAUT = Path(__file__).resolve().parent.parent   # esp32_gateway : *.ota y est ignore par git
VERSION_RE = re.compile(r"(0|[1-9]\d{0,2})(\.(0|[1-9]\d{0,2})){2}", re.ASCII)
CARTES = ("lilygo", "esp32dev")


class Erreur(Exception):
    """Refus explique a l'utilisateur, sans trace Python."""


def cle_publique_hex(cle):
    """Point P-256 non compresse, tel que compile dans la passerelle."""
    return cle.public_key().public_bytes(serialization.Encoding.X962,
                                         serialization.PublicFormat.UncompressedPoint).hex()


def creer_cle(chemin):
    chemin.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    cle = ec.generate_private_key(ec.SECP256R1())
    pem = cle.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    try:
        fd = os.open(chemin, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise Erreur(f"{chemin} existe deja : cle conservee. La remplacer empecherait la passerelle "
                     "installee d'accepter les prochaines mises a jour.") from None
    with os.fdopen(fd, "wb") as fichier:
        fichier.write(pem)
    return cle


def lire_cle(chemin):
    try:
        cle = serialization.load_pem_private_key(chemin.read_bytes(), password=None)
    except FileNotFoundError:
        raise Erreur(f"Cle privee absente : {chemin} (la creer avec la commande « cle »).") from None
    except (ValueError, TypeError):
        raise Erreur(f"Cle privee illisible : {chemin}") from None
    if not isinstance(cle, ec.EllipticCurvePrivateKey) or not isinstance(cle.curve, ec.SECP256R1):
        raise Erreur(f"{chemin} n'est pas une cle ECDSA P-256.")
    return cle


def lire_marqueur(image, nom):
    valeurs = set(re.findall(nom.encode() + rb"=([0-9A-Za-z._-]{1,31});", image))
    if len(valeurs) != 1:
        raise Erreur(f"Marqueur {nom} : {len(valeurs)} valeur(s) trouvee(s) au lieu d'une "
                     "(firmware anterieur a la mise a jour a distance ?).")
    return valeurs.pop().decode()


def construire_paquet(image, version, carte, cle):
    """En-tete de 160 octets (ARCHITECTURE.md, 8.1) suivi de l'image."""
    debut = struct.pack("<8sII32s16s32s", b"HABGWOTA", 1, len(image), version.encode(),
                        carte.encode(), hashlib.sha256(image).digest())
    r, s = decode_dss_signature(cle.sign(debut, ec.ECDSA(hashes.SHA256())))
    return debut + r.to_bytes(32, "big") + s.to_bytes(32, "big") + image


def signer(image, cle):
    """Controle l'image et renvoie (paquet, version, carte)."""
    if image[:1] != b"\xe9":
        raise Erreur("Ce fichier n'est pas une image ESP32 (choisir firmware.bin, pas firmware.elf).")
    version = lire_marqueur(image, "HABGW_VERSION")
    carte = lire_marqueur(image, "HABGW_BOARD")
    if not VERSION_RE.fullmatch(version):
        raise Erreur(f"Version invalide : {version} (attendu X.Y.Z, chaque nombre de 0 a 999).")
    if carte not in CARTES:
        raise Erreur(f"Carte inconnue : {carte}")
    if b"TON_API_KEY" in image:
        raise Erreur("Firmware compile sans include/secrets.h (cle API factice) : une fois installe, "
                     "il ne pourrait plus joindre le serveur.")
    if cle_publique_hex(cle).encode() not in image:
        raise Erreur("La cle publique correspondant a cette cle privee n'est pas dans le firmware : une "
                     "fois installe, il refuserait toute mise a jour suivante. Verifier "
                     "SECRET_OTA_PUBLIC_KEY dans include/secrets.h.")
    return construire_paquet(image, version, carte, cle), version, carte


def commande_cle(args):
    cle = creer_cle(args.cle)
    print(f"Cle privee creee : {args.cle}")
    print("La sauvegarder en lieu sur et ne jamais la publier : sans elle, plus de mise a jour a distance.")
    print("Ligne a mettre dans include/secrets.h :\n")
    print(f'#define SECRET_OTA_PUBLIC_KEY "{cle_publique_hex(cle)}"')


def commande_signer(args):
    cle = lire_cle(args.cle)
    try:
        image = args.firmware.read_bytes()
    except OSError as err:
        raise Erreur(f"Lecture impossible : {args.firmware} ({err.strerror})") from None
    paquet, version, carte = signer(image, cle)
    suffixe = "" if carte == "lilygo" else f"-{carte}"
    sortie = args.sortie / f"passerelle-{version}{suffixe}.ota"
    try:
        args.sortie.mkdir(parents=True, exist_ok=True)
        sortie.write_bytes(paquet)
    except OSError as err:
        raise Erreur(f"Ecriture impossible : {sortie} ({err.strerror})") from None
    print(f"Paquet cree : {sortie}")
    print(f"Version {version}, carte {carte}, {len(paquet)} octets.")
    print("Il contient la cle API : ne pas le publier.")


def main():
    parser = argparse.ArgumentParser(description="Mise a jour a distance de la passerelle : cle et paquets signes.")
    commandes = parser.add_subparsers(dest="commande", required=True)
    p = commandes.add_parser("cle", help="cree la cle privee de signature (une seule fois)")
    p.add_argument("--cle", type=Path, default=CLE_PAR_DEFAUT, help="fichier a creer (defaut : %(default)s)")
    p.set_defaults(action=commande_cle)
    p = commandes.add_parser("signer", help="signe un firmware.bin et produit le paquet .ota")
    p.add_argument("firmware", type=Path)
    p.add_argument("--cle", type=Path, default=CLE_PAR_DEFAUT, help="cle privee (defaut : %(default)s)")
    p.add_argument("--sortie", type=Path, default=SORTIE_PAR_DEFAUT, help="dossier du paquet (defaut : %(default)s)")
    p.set_defaults(action=commande_signer)
    args = parser.parse_args()
    try:
        args.action(args)
    except Erreur as err:
        sys.exit(f"REFUS : {err}")


if __name__ == "__main__":
    main()
