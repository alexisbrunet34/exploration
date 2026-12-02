# Validation par lots : découpage en récits

## Le workflow visé

Les scans sont validés par **lots**, du nombre de cas que l'on veut
(par exemple 10, puis 20, 30, 50, 100...). À la fin de chaque lot, on
compare les réponses de Ludo à celles du script :

- **stats bonnes** : on peut passer à un lot plus grand ;
- **stats insuffisantes** : on recommence (après ajustement du prompt)
  avec un nouveau lot de même taille.

La taille n'est jamais imposée : c'est le nombre de cas de l'archive
envoyée.

```
 PC (Alexis)                         Pi (serveur)                    Téléphone (Ludo)
 ───────────                         ────────────                    ────────────────
 controle_scan_jev.py --export
   └─ export/lot.zip ──── upload ──▶ /admin : nouveau lot (N cas)  
                                       lot actif ─────────────────▶ valide les cas
                                                                     (reprise possible)
                                       dernier cas jugé
                                       └─ analyse automatique
 /admin : rapport, verdict ◀──────── analyse.html, cas.csv
          conseil pour le lot suivant
```

## Récits

### R1 — Le serveur gère des lots successifs

*En tant qu'Alexis, je veux que chaque session d'analyse de Ludo soit un
lot distinct, pour que les réponses d'un lot ne se mélangent pas avec
celles du suivant.*

- Table `lots` (numéro, nombre de cas, statut, dates, résultat).
- Chaque réponse est rattachée à un lot ; une réponse ne remplace que la
  réponse au même cas **du même lot**.
- Un seul lot est **actif** : c'est celui que Ludo voit.
- Les fichiers d'un lot sont dans `donnees/lots/<n>/` (`site/` servi à
  Ludo, `prive/` jamais servi). Les URL des vues contiennent le numéro du
  lot : pas d'image d'un ancien lot gardée en cache.
- Migration : un lot déjà en ligne (`export/site`) devient le lot n° 1 au
  premier démarrage, avec les réponses existantes.

### R2 — Ludo reprend là où il s'était arrêté

*En tant que Ludo, je veux retrouver mon lot là où je l'ai laissé, même
après avoir fermé la page ou perdu le réseau.*

Déjà en place : chaque réponse est enregistrée dès le geste (file hors
ligne sur le téléphone), et la page repart au premier cas sans réponse.
Ajouts :

- la reprise se fait **dans le lot actif** (les réponses d'un ancien lot
  ne comptent pas) ;
- message « Reprise : cas 8 sur 20 » à la réouverture d'un lot entamé ;
- une réponse restée en attente sur le téléphone pour un lot qui n'est
  plus actif est refusée proprement (le lot a changé).

### R3 — Espace administrateur

*En tant qu'Alexis, je veux une page `/admin`, réservée aux comptes
administrateurs, qui montre l'état des lots.*

- Comptes administrateurs : `VALIDATION_ADMINS=alexis` dans `.env`.
- Page `/admin` : lot actif (nombre de cas, progression de Ludo, statut),
  historique des lots avec leurs indicateurs et verdicts.
- Ludo (non administrateur) reçoit 403 sur `/admin`.
- Seules les réponses de Ludo comptent : alexis (admin) a la page de
  validation en mode test (bandeau, vue 3D comprise), ses réponses sont
  rangées sous son compte et n'entrent ni dans l'avancement ni dans
  l'analyse ; tout autre compte est refusé.

### R4 — Envoyer un lot depuis l'admin

*En tant qu'Alexis, je veux déposer depuis mon PC, dans le navigateur, le
lot que Ludo doit valider, sans SSH.*

- `controle_scan_jev.py --export` produit aussi `export/lot.zip`
  (`site/` + `prive/`).
- Formulaire d'envoi dans `/admin`, barre de progression. Nombre de cas
  libre.
- Contrôles : archive valide (lot.json, decisions_jev.json, chemins sûrs),
  taille maximale du fichier.
- Le nouveau lot devient actif. S'il y a un lot entamé et pas fini, il
  faut confirmer son abandon.

### R5 — Analyser les réponses depuis l'admin, et automatiquement

*En tant qu'Alexis, je veux l'analyse de l'accord dès que Ludo a fini un
lot, sans rien lancer à la main, et pouvoir la relancer.*

- Quand Ludo a répondu à tous les cas du lot actif, le lot passe
  « terminé » et l'analyse se lance sur le Pi (même calcul que
  `analyse_accord.py`, limité aux réponses du lot).
- Si Ludo modifie une réponse après (annulation, motif ajouté),
  l'analyse est refaite.
- Bouton « Lancer l'analyse » (aussi sur un lot pas fini : analyse
  partielle).
- Rapport HTML et tableau CSV consultables et téléchargeables dans
  `/admin`. La transcription des commentaires vocaux reste sur le PC
  (`analyse_accord.py --transcrire`).

### R6 — Verdict et conseil pour le lot suivant

*En tant qu'Alexis, je veux savoir si les stats sont bonnes et s'il faut
grandir ou recommencer.*

- Critères (réglables dans `.env`) : **aucun défaut manqué** et
  **kappa ≥ 0,6** par défaut.
- Verdict affiché pour chaque lot analysé, et conseil pour le suivant :
  lot plus grand si le verdict est bon, lot de même taille sinon. La
  taille reste au choix d'Alexis.

## Hors périmètre (pour plus tard)

- Lancer l'analyse Jev sur le Pi (elle reste sur le PC : rendus 3D, clé
  API).
- Transcription des vocaux sur le Pi.
- Revalider un même scan dans deux lots : chaque lot est jugé
  indépendamment ; pour comparer une nouvelle version du prompt sur des
  réponses existantes, `analyse_accord.py` reste utilisable sur le PC.
