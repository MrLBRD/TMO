# Changelog TMO

## [1.5.1] - 2026-12-17

### Ajouté

- Bip d'alerte au poste quand le site juge un article bipé mauvais (mauvaise taille, hors commande) ; le détail reste sur la page du site.
- Extension Chrome : raccourci global « Compté » (Ctrl+Maj+9 par défaut, pour une touche du mini-clavier) qui compte l'article sans code-barres dans la fenêtre « Vérification de commande », sans lui prendre le focus.

## [1.5.0] - 2026-12-17

### Ajouté

- Scan des produits à la préparation : chaque produit bipé après le ticket part au site par le canal signé du poste (même clé que la vidéo) ; le verdict s'affiche dans la fenêtre « Vérification de commande » du site, l'overlay de TMO ne change pas. Actif quand le réglage WCBM « Scan des produits (TMO) » est coché. Mode simulation sur Mac (`TMO_SIMULATION=1`).
- Deuxième caméra (facultative) : deux fichiers par commande, même début et même fin ; débranchée, la caméra 1 continue et un message le dit. Résolution réglable par caméra (Auto, 1080p, 720p ; Auto = 1080p si la caméra le tient) ; le site choisit les deux fichiers ou une vidéo avec incrustation, composée par TMO à l'envoi. Vidéos envoyées en 1080p quand elles sont filmées en 1080p.
