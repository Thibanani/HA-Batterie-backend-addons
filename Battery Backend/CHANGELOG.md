# Changelog

## 1.6.1

- Quand la lecture d'un appareil Victron échoue, le journal indique entre crochets les étapes du
  dialogue Bluetooth, pour diagnostiquer à distance (passerelle 1.2.1 ou plus).

## 1.6.0

- Smart BatteryProtect Victron, lu en Bluetooth par la passerelle (firmware 1.2.0 ou plus requis) : nouvel
  appareil « BatteryProtect Victron » avec tensions d'entrée et de sortie, cause d'arrêt et « Liaison »
  (dit pourquoi il n'est pas lu, et liste les appareils Victron à portée).
- Interrupteur « Sortie » : coupe ou rétablit la sortie du BatteryProtect. La commande est appliquée au
  prochain rapport de la passerelle, donc jusqu'à 1 h plus tard. Rien n'est jamais coupé automatiquement.
- « Sortie alimentée » montre l'état réel de la sortie. L'interrupteur filaire Remote ou une protection
  (batterie faible par exemple) peut la garder coupée alors que « Sortie » est sur marche : voir « Cause d'arrêt ».
- Nouveau `POST /protect` (en-tête `X-API-Key`). L'appareil n'apparaît qu'après le premier rapport du
  BatteryProtect.

## 1.5.0

- MPPT Victron SmartSolar, lu en Bluetooth par la passerelle (firmware 1.1.0 ou plus) : nouvel appareil
  « MPPT Victron » avec tension, courant et puissance solaires, tension et courant batterie, phase de charge.
- Interrupteur « Chargeur » : arrête ou relance la charge solaire au prochain rapport de la passerelle.
  L'arrêt reste mémorisé dans le MPPT : penser à le relancer.
- Capteur « Liaison » : dit pourquoi le MPPT n'est pas lu, et liste les appareils Victron à portée.
- Nouveau `POST /mppt` (en-tête `X-API-Key`). L'appareil n'apparaît qu'après le premier rapport du MPPT.

## 1.4.0

- Les contrôles réussis du watchdog de Home Assistant (`GET /health`, toutes les 2 minutes) ne
  remplissent plus le journal. La page de l'add-on propose « Journaliser les contrôles du
  watchdog » pour les afficher (désactivé par défaut, effet immédiat). Les échecs restent journalisés.

## 1.3.0

- Nouvelle page de l'add-on (bouton « Ouvrir l'interface web », ou menu de gauche en activant
  « Afficher dans la barre latérale ») : choisir le fichier `.ota`, l'installer, suivre la progression, annuler.
  Plus besoin de Samba ni de File editor.
- La page est réservée aux administrateurs de Home Assistant et n'est pas accessible par
  l'adresse publique de l'add-on.
- Le dossier de l'add-on devient accessible en écriture, pour y enregistrer le fichier déposé. Y copier un
  paquet à la main fonctionne toujours.

## 1.2.0

### Mise à jour à distance de la passerelle
- L'add-on détecte les paquets `.ota` déposés dans son dossier et propose la version la plus
  haute dans Home Assistant : appareil « Passerelle », entité « Mise à jour » (version en
  service, version disponible, progression) et capteur « Résultat de la mise à jour ».
- Rien n'est installé sans une demande dans Home Assistant. La passerelle vérifie la signature
  du paquet et revient seule à l'ancienne version si la nouvelle ne fonctionne pas.
- `POST /report` accepte les champs facultatifs `fw` et `ota_err` ; nouveau `GET /firmware`
  (en-tête `X-API-Key`), qui ne sert que la version demandée. Une passerelle ancienne continue
  de fonctionner sans changement.

### Installer un nouveau firmware
1. Une seule fois : installer par câble un firmware de passerelle qui sait se mettre à jour à
   distance, avec sa clé publique. Son premier rapport affiche la version en service.
2. Créer le paquet signé sur le PC (`tools/paquet_ota.py` de la passerelle).
3. Le copier dans le dossier de l'add-on, `/addon_configs/<identifiant>_battery_backend/`,
   avec l'add-on Samba (partage `addon_configs`) ou File editor. Il est détecté en une minute ;
   un paquet refusé est expliqué dans le journal de l'add-on.
4. Dans Home Assistant, ouvrir l'entité « Mise à jour » et choisir « Installer ». La passerelle
   commence à son prochain rapport (jusqu'à 1 h) et peut avoir besoin de plusieurs réveils.
5. Pour annuler tant que ce n'est pas terminé : retirer le fichier du dossier.

**Le paquet contient la clé API** : ne jamais le publier ni l'envoyer à quelqu'un, et le retirer
du dossier une fois la mise à jour réussie (les sauvegardes de l'add-on le contiennent aussi).

## 1.1.2

- Chaque message du journal commence par la date et l'heure locale de Home Assistant,
  par exemple `[2026-12-25 14:32:10] MQTT connecte`.

## 1.1.1

- `sensor_expire_after` passe à 10800 s (3 h) par défaut : la passerelle ne remonte plus
  qu'en cas de changement ou une fois par heure (économie de data LTE-M).
- Avertissement au démarrage si `sensor_expire_after` vaut 3600 s ou moins.

### À faire après la mise à jour
- Une valeur déjà enregistrée (900 s) n'est **pas** remplacée : la passer à **10800** dans la
  configuration de l'add-on, sinon les capteurs passent « indisponible » entre deux rapports.

## 1.1.0

### Sécurité
- Clé API comparée en temps constant ; une clé vide refuse tout.
- `GET /status` exige désormais l'en-tête `X-API-Key` (`/health` reste public).
- Rapports validés strictement : types, plages physiques (tension 0-70 V, courant ±1000 A,
  SOC/SOH 0-100), `discharge_off` booléen, NaN refusé, taille du corps limitée à 4 Ko.
- Serveur HTTP durci : timeout de 15 s, 16 connexions simultanées au plus, version de
  Python masquée, logs protégés contre l'injection de caractères de contrôle.
- Interrupteur « décharge » : seules les valeurs `ON` / `OFF` sont acceptées.
- Option `api_key` masquée dans l'interface ; avertissement si la clé est une valeur
  d'exemple ou fait moins de 16 caractères.

### Fiabilité
- L'add-on démarre même si le broker MQTT est absent (y compris quand le service MQTT
  n'est pas installé) et se reconnecte automatiquement.
- Arrêt propre (SIGTERM) ; watchdog du Supervisor sur `/health`.
- Entités indisponibles si l'add-on s'arrête (LWT) ou si la passerelle ne remonte plus
  rien pendant `sensor_expire_after` secondes.

### Nouveautés
- Option `batteries` : liste des batteries (`id` envoyé par la passerelle, `name` utilisé
  dans Home Assistant) modifiable sans reconstruire l'add-on.
- Option `sensor_expire_after` (900 s par défaut, 0 = désactivé).
- Capteurs avec `state_class` (statistiques long terme), précision d'affichage et icônes.

### À vérifier après la mise à jour
- Remplacer la clé API d'exemple, dans l'add-on **et** dans la passerelle.
- Renseigner les vraies batteries dans l'option `batteries`. Changer le `name` d'une
  batterie crée de nouvelles entités dans Home Assistant.
