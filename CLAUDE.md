# Project Overview

TMO est une application de bureau Python qui enregistre automatiquement des vidéos de préparation de commandes e-commerce. Un opérateur scanne un QR code/Data Matrix sur un ticket (type ticket de caisse) avec une webcam, ou avec une douchette USB externe (`input_mode=external_scanner_keyboard` : émulation clavier HID, ou `external_scanner_serial` : port COM virtuel, ex. Tera 9000 — caméra en film uniquement dans les deux cas) ; l'app démarre un enregistrement MP4 horodaté et ouvre la page de commande dans Chrome. Une extension Chrome ferme automatiquement les anciens onglets pour garder l'interface nette, et relaie un raccourci clavier d'impression d'étiquette vers la page de commande (voir `notes/guide_architecture_impression.md`).

# Architecture

```
main.py              — Orchestrateur principal : GUI CustomTkinter, event loop, threads
core/
  recorder.py        — Capture vidéo (OpenCV), détection QR (pyzbar), écriture MP4
  serial_scanner.py  — Lecture en tâche de fond d'une douchette en mode USB-COM Virtual
                        Serial Port (pyserial) — pas de dépendance au focus fenêtre
  storage.py         — Gestion fichiers : chemins, nettoyage rétention, espace disque
  config.py          — Chargement/sauvegarde config JSON, surcharge par variables d'env
  logging_setup.py   — RotatingFileHandler (1 MB × 3 backups, tmo.log)
  updater.py         — Mise à jour automatique via GitHub Releases (signature ed25519 du .sha256, version signée plus récente,
                        puis SHA256 de TMO_Setup.exe)
  site_link.py       — Client signé TMO → WCBM (`wcbm-tmo/v1`) : HMAC + horodatage croissant, réponses signées vérifiées,
                        HTTPS seul, jamais de redirection, 1 requête à la fois ≥ 1 s ; secret du poste chiffré par DPAPI
  video_jobs.py      — Vidéo de préparation à la demande : relève (démarrage puis 2 min, 15 min après 3 échecs),
                        fichiers {ID}.mp4/{ID}_N.mp4, réencodage H.264, envoi par morceaux avec reprise, journaux du poste ;
                        jamais pendant un enregistrement (reprise 60 s après). Contrat : spec WCBM
                        notes/specs/tmo-video-a-la-demande-2026-12-14.md §11, vecteurs tests/fixtures/prep-video-hmac-vectors.json
  product_check.py   — Scan des produits à la préparation : reconnaît un code d'article (EAN/UPC normalisé, même règle que WCBM)
  site_client.py     — Envoi au site par le même canal signé (`/orders/{id}/checks`) : `start` au ticket, puis chaque bip ;
                        le site juge et affiche le verdict dans la fenêtre « Vérification de commande », TMO n'affiche rien
chrome_extension/
  background.js      — Service worker MV3 : suit les onglets TMO ouverts, ferme les anciens ;
                        relaie le raccourci global d'impression (chrome.commands) vers l'onglet actif
  reuse.js           — Réutilisation de l'onglet commande déjà chargé (chargé par background.js) :
                        fait ouvrir la commande par la page WCBM (`tmo-open-order`) au lieu de
                        recharger wp-admin ; repli sur le nouvel onglet au moindre doute
  content_script.js  — Injecté sur wp-admin/admin.php* : écoute le raccourci "onglet actif"
                        (paramétrable, voir options.js) et les messages relayés par background.js ;
                        émet l'event DOM `tmo-print-request` que le plugin WordPress écoute
                        relaie aussi `tmo-open-order` / `tmo-open-order-ack` (réutilisation d'onglet)
  options.html/.js   — Page de réglages : choix du raccourci "onglet actif" (chrome.storage.sync)
  manifest.json      — Permissions : tabs, storage, alarms ; content script sur wp-admin/admin.php*
```

### Modèle de threads
- **Thread principal** : boucle UI tkinter
- **Thread capture** : lecture caméra à ~30fps, détection QR
- **Thread writer** : encodage MP4 en fond (découplé via queue)
- **Threads daemon** : ouverture navigateur (non bloquant)

### Flux principal
1. Scan QR code `Tk-{ORDER_ID}` → `_handle_order_id()`
2. Arrêt de l'enregistrement précédent (si actif)
3. Démarrage nouvel enregistrement
4. Ouverture Chrome sur `/wp-admin/admin.php?page=wc-better-management&orderCheck={order_id}&tmoTab=1[&carrierCode=…]` (`tmoTab=1` : marqueur lu par l'extension, conservé après l'impression contrairement à `orderCheck`)
5. Extension Chrome : si un onglet commande est déjà chargé, il ouvre la commande et le nouvel onglet est fermé (`notes/guide_architecture_impression.md` §7) ; sinon elle ferme les anciens onglets TMO
6. Prochain scan ou STOP manuel → enregistrement arrêté

# Tech Stack

- **Python 3.12+** (typage strict, dataclasses)
- **CustomTkinter** — GUI moderne dark mode
- **OpenCV (cv2)** — Capture webcam, encodage MP4, fallback QR
- **pyzbar** — Détection QR rapide (bibliothèque C) avec fallback OpenCV
- **pyserial** — Lecture douchette USB en mode port COM virtuel (`input_mode=external_scanner_serial`)
- **Pillow (PIL)** — Conversion frames pour affichage tkinter
- **PyInstaller** — Compilation → EXE Windows
- **Inno Setup** — Installeur Windows (produit `TMO_Setup.exe`)
- **GitHub Actions** — CI/CD : build + release automatique sur tag `v*`
- **Chrome Extension MV3** — Service worker, `chrome.storage.local`, `chrome.alarms`

# Coding Conventions

- Type hints partout (Python 3.12+, `from __future__ import annotations` si besoin)
- Dataclass pour la config (`AppConfig`)
- Gestion d'erreurs : try/except sur toutes les opérations I/O ; les erreurs ne bloquent jamais l'enregistrement en cours
- Les opérations lentes (browser, encodage) sont systématiquement déportées dans des threads daemon
- Les events entre threads transitent par une `queue.Queue` lue dans `_poll_events()` toutes les 100ms
- Format de fichier vidéo : `output/YYYY/MM/DD/{ORDER_ID}.mp4`
- Format QR attendu : voir `TicketPrinter/schema/ticket-qr-contract.md` (repo TicketPrinter) — source de vérité, ne pas dupliquer les règles ici
- Logging structuré via `logging` Python ; `api_key` et URLs sensibles ne sont jamais loggués

# Folder Structure

```
TMO/
├── main.py                  # Point d'entrée, classes TmoApp / ConfigWindow / OverlayWindow / DeadManSwitchDialog
├── core/                    # Modules métier (recorder, serial_scanner, storage, config, logging_setup, updater)
├── chrome_extension/        # Extension Chrome (manifest.json + background.js)
├── .github/workflows/       # CI/CD GitHub Actions (build-windows.yml)
├── .github/dependabot.yml   # Mise à jour automatique des actions GitHub (hebdomadaire)
├── TMO.spec                 # Configuration PyInstaller
├── installer.iss            # Configuration Inno Setup (version FR+EN)
├── build_win.py             # Script de build Windows
├── requirements.in          # Dépendances directes
├── requirements.txt         # Lock haché (uv pip compile --generate-hashes)
├── release_signing.py       # Clé et signature ed25519 des releases
└── output/                  # Vidéos enregistrées (YYYY/MM/DD/{ORDER_ID}.mp4) — gitignore
```

# Commands

```bash
# Développement local
pip install --require-hashes -r requirements.txt
python main.py

# Build Windows (depuis Windows ou GitHub Actions)
python build_win.py          # PyInstaller → dist/TMO.exe
# puis Inno Setup sur installer.iss → TMO_Setup.exe
```

# Versioning & Release

Les trois fichiers suivants doivent toujours être synchronisés sur la même version :
- `main.py` → `__version__ = "X.Y.Z"`
- `installer.iss` → `#define MyAppVersion "X.Y.Z"`
- `chrome_extension/manifest.json` → `"version": "X.Y.Z"`

```bash
git commit -m "chore: bump version to X.Y.Z"
git tag vX.Y.Z
git push origin main && git push origin vX.Y.Z
# GitHub Actions crée automatiquement la release avec TMO_Setup.exe, TMO_Setup.exe.sha256
# et TMO_Setup.exe.sha256.sig (signé avec le secret TMO_SIGNING_KEY, voir release_signing.py).
# Tag refusé s'il n'est pas sur main ou s'il diffère de `__version__` : pousser main d'abord.
```

# Configuration

Fichier : `%APPDATA%\TMO\config.json` (Windows) / `~/.config/TMO/config.json` (Linux/Mac)

| Clé | Défaut | Description |
|-----|--------|-------------|
| `camera_index` | `0` | Index caméra OpenCV |
| `camera_flip` | `"none"` | `none` / `horizontal` / `vertical` / `both` |
| `output_dir` | `~/TMO/output/` | Dossier de sortie vidéos |
| `retention_days` | `45` | Rétention vidéos (jours) |
| `max_recording_minutes` | `15` | Dead man's switch (0 = désactivé) |
| `site_url` | `""` | URL du site WooCommerce (doit commencer par `https://` ou `http://`) |
| `input_mode` | `"camera"` | `camera` (scan QR/DataMatrix dans l'image) / `external_scanner_keyboard` (douchette USB en émulation clavier HID — nécessite le focus fenêtre) / `external_scanner_serial` (douchette USB en port COM virtuel, lue en tâche de fond sans focus) |
| `scanner_serial_port` | `""` | Port COM de la douchette en mode `external_scanner_serial` (ex. `COM5`) |
| `scanner_serial_baud` | `9600` | Vitesse (baud) du port série de la douchette |
| `video_key_id` / `video_key_protected` | `""` | Poste associé au site (QR `TMOPAIR:` scanné ou code dans Config) ; secret DPAPI, jamais en clair, jamais envoyé avec les journaux |

Labo : `TMO_VIDEO_DEV=1` autorise `http://localhost:81xx` pour la vidéo à la demande (variable d'environnement seulement).

Simulateur Mac : `TMO_SIMULATION=1` (variable d'environnement seulement) : caméra simulée (`core/recorder.py::SimulatedCamera`, rien n'est filmé), page commande ouverte derrière TMO (`open -g`). Avec `TMO_SIM_SCENARIO` (JSON écrit par le lanceur), `core/sim_table.py` ouvre une table de préparation virtuelle : ticket et articles cliquables (pièges compris), un clic passe par `_start_from_raw` comme la douchette. Lanceur : `~/Downloads/UC/simulateur-preparation-2026-12-17/`.

Toutes les clés sont surchargeables par variables d'environnement `TMO_*`.

# Important Rules

- **Ne jamais bloquer le thread principal** : toute opération lente passe par un thread daemon ou une queue
- **L'enregistrement vidéo est prioritaire** : les erreurs navigateur ou stockage ne doivent jamais interrompre un enregistrement en cours
- **Caméra 1 perdue ou absente** : fermée après 1 s de lectures ratées, rouverte toutes les 5 s (`RETRY_S`) ; la commande continue (page du site, scan des produits) et le film reprend dans un nouveau fichier `{ID}_N.mp4`. « REC » et « Enregistrement en cours » ne s'affichent que si `Recorder.film_problem` est vide ; sinon « Rien n'est filmé » en rouge (fenêtre et overlay). Le fichier d'une commande s'ouvre à la première image, dans le thread de capture ; dossier vidéo inaccessible : même avertissement, nouvel essai toutes les 5 s
- **Numéros de caméra sous Windows** : une caméra débranchée décale les suivantes ; ne rouvrir que par `reopen_camera()`, qui attend qu'il n'en manque plus
- **Sécurité fichiers** : `sanitize_order_id()` doit être appelée sur tout ORDER_ID avant usage dans un chemin de fichier
- **Synchronisation versions** : toujours bumper les 3 fichiers de version ensemble (main.py, installer.iss, manifest.json)
- **Dead man's switch** : si `max_recording_minutes > 0`, un dialogue de confirmation apparaît à l'expiration — l'enregistrement s'arrête automatiquement après 60s sans réponse
- **Espace disque** : alerte rouge < 2 Go, orange < 10 Go ; la rétention se nettoie au démarrage et à chaque sauvegarde de config
- **Extension Chrome** : installée en mode non-packagé (dossier `chrome_extension/`) — l'utilisateur doit la recharger manuellement après une mise à jour de l'app
- **Intégrité des mises à jour** : la CI publie `TMO_Setup.exe.sha256` et sa signature ed25519 `TMO_Setup.exe.sha256.sig` (secret `TMO_SIGNING_KEY`) ; `download_update()` refuse tout installateur sans signature valide pour `UPDATE_SIGNING_PUBLIC_KEY`, dont la version signée (3e mot du `.sha256`) manque, diffère du tag ou n'est pas plus récente, ou dont le SHA256 diffère, télécharge dans un dossier `mkdtemp` ; hôte final (redirections) contrôlé, taille plafonnée. Mise à jour automatique (`prepare_update`, au lancement puis toutes les 24 h, EXE seulement) : installateur lancé au clic « Installer » (refusé pendant un enregistrement) ou à la fermeture, après revérification du hash par `run_installer` Changer de clé = nouvelle clé publique dans `core/updater.py` + nouveau secret, dans la même release
- **Dépendances épinglées** : `requirements.in` liste les dépendances directes (runtime + build + CI) ; `requirements.txt` est le lock haché généré par `uv pip compile requirements.in --universal --python-version 3.12 --generate-hashes -o requirements.txt`, installé partout avec `pip install --require-hashes -r requirements.txt` ; `pip-audit` bloque la CI ; toutes les actions GitHub sont épinglées par SHA complet
- **Scan des produits** : actif seulement si l'URL du site et la clé du poste sont présentes ; un code de 8 à 14 chiffres pendant un enregistrement est un scan produit, jamais une commande ; il part au site (un envoi à la fois, dans l'ordre) et TMO n'affiche rien (overlay inchangé : refus d'Arnaud du 17/12/2026, le verdict va sur la page de la commande) ; informe sans jamais bloquer la vidéo ni l'impression
- **QR scanner** : `_qr_available` n'est mis à `False` qu'après `_QR_ERROR_THRESHOLD` (10) exceptions consécutives — un succès remet le compteur à zéro
