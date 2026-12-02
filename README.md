# Contrôle qualité des empreintes numériques implantaires

`controle_scan_jev.py` vérifie qu'une empreinte numérique (scan intra-oral
exporté en STL) est exploitable au laboratoire avant de l'envoyer au
prothésiste. Pour chaque cas, il :

1. **analyse** les fichiers : nettoyage, petits trous, localisation du
   scanbody, superposition scanbody / arcade, contacts occlusaux ;
2. **rend** des vues 2D (globales et agrandissements du site implantaire) ;
3. **demande une décision à Jev** : `CONFORME_PRODUCTION`, `NON_CONFORME`
   ou `CONTROLE_HUMAIN`. La décision est sécurisée par un seuil de confiance
   et des alertes automatiques ;
4. **produit un rapport HTML** autonome avec tous les cas ;
5. avec `--export`, **prépare les cas pour la page de validation** par un
   prothésiste (voir plus bas).

## Préparer les cas

Un sous-dossier par patient dans `cas_patient/`, à la racine du projet :

```
cas_patient/
    cas_001/   UpperJaw.stl  ScanbodyUpper.stl  LowerJaw.stl
    cas_002/   UpperJaw.stl  LowerJaw.stl  PreOpUpperJaw.stl
```

Le rôle de chaque fichier est déduit de son nom :

| Fichier | Rôle | |
|---|---|---|
| `*scanbody*` | scan du scanbody | recommandé |
| `*preop*` | scan pré-opératoire de l'arcade de travail | facultatif |
| `*upper*`, `*maxil*` / `*lower*`, `*mandib*` | arcades | arcade de travail obligatoire |

L'arcade de travail est celle du scanbody, sinon celle du scan
pré-opératoire. Les autres STL sont ignorés et listés dans le rapport.

## Clé API Jev

Copie `.env.example` en `.env` et renseigne `TYPESAFE_API_KEY`. Le fichier
`.env` n'est jamais versionné. Sans clé, utilise `--sans-jev` (analyse et
rendus seulement).

## Utilisation avec Docker (recommandé)

Il faut [Docker](https://docs.docker.com/get-docker/) avec Docker Compose.
La première commande construit l'image (quelques minutes, une seule fois).

Analyser tout le lot `cas_patient/` :

```bash
docker compose run --rm controle
```

Analyser sans appeler Jev :

```bash
docker compose run --rm controle --lot --sans-jev
```

Analyser et exporter pour la page de validation, avec 3 appels à Jev par
cas :

```bash
docker compose run --rm controle --lot --export ./export --repetitions 3
```

Tout ce qui suit `controle` est passé au script : les options sont les mêmes
qu'en Python (liste plus bas). Les chemins sont relatifs au dossier du
projet, monté dans le conteneur. Les résultats arrivent dans
`renders_test/` (rapport et vues) et `export/`.

Après une mise à jour du code, reconstruis l'image :

```bash
docker compose build
```

**Linux uniquement** : les fichiers produits appartiennent à l'utilisateur
1000. Si ton identifiant est différent (`id -u`), indique `UID` et `GID`
dans `.env` (voir `.env.example`).

## Utilisation sans Docker

Python 3.10 ou plus, dans un environnement virtuel :

```bash
python -m pip install -r requirements.txt
```

```bash
python controle_scan_jev.py --lot
```

Sous Linux sans écran, le rendu 3D a besoin d'OSMesa
(`sudo apt install libosmesa6`).

## Options

| Option | Rôle |
|---|---|
| `--lot [DOSSIER]` | un cas par sous-dossier (défaut : `./cas_patient`) |
| `--dossier DOSSIER` | un seul cas, rôles déduits des noms |
| `--travail`, `--scanbody`, `--antagoniste`, `--preop` | un seul cas, fichiers indiqués un par un |
| `--arcade maxillaire\|mandibule` | impose l'arcade de travail |
| `--roi x,y,z` | impose le centre des agrandissements (mm, pas en mode lot) |
| `--sortie DOSSIER` | dossier du rapport et des vues (défaut : `./renders_test`) |
| `--seuil-confiance F` | sous ce seuil, le cas part en contrôle humain (défaut : 0.5) |
| `--sans-jev` | analyse et rendus seulement |
| `--repetitions N` | appelle Jev N fois par cas pour mesurer sa stabilité (défaut : 1) |
| `--export DOSSIER` | exporte les cas pour la page de validation |
| `--part-test F` | avec `--export` : part des cas réservés à la mesure finale (défaut : 0.3) |

## Export pour la page de validation

Pour vérifier que les décisions du script rejoignent celles d'un prothésiste,
celui-ci juge les mêmes cas **à l'aveugle** sur une page web mobile.
`--export DOSSIER` prépare ces cas :

```
export/
    site/                       à copier sur le serveur de validation
        lot.json                liste des cas, dans l'ordre de présentation
        cas/<id>/vues/*.jpg     vues fixes, sans les contours rouges des trous
        cas/<id>/modeles/*.drc  fichiers 3D compressés (Draco)
    prive/                      reste sur le PC
        decisions_jev.json      décisions de Jev, groupes, mesures
```

- **Rien de la décision n'est envoyé au site** : ni la décision de Jev, ni sa
  confiance, ni les alertes, ni les trous détectés.
- **Modèles 3D complets** : aucun triangle retiré ni simplifié.
  L'arrondi des coordonnées dû à la compression est mesuré pour chaque
  fichier (`ecart_max_um` dans `prive/`), de l'ordre du micron.
- **Répétitions** (`--repetitions`) : la décision retenue est celle du
  premier appel ; tous les appels et leur accord sont enregistrés dans
  `prive/`.
- **Groupes** : chaque cas est classé `ajustement` (sert à corriger le
  prompt) ou `test` (réservé à la mesure finale). Le groupe dépend seulement
  du nom du cas : il ne change pas si on ajoute des cas au lot.
- **Version du prompt** : `prive/` contient une empreinte des consignes
  envoyées à Jev, pour savoir avec quelle version chaque décision a été
  prise.
- **Archive** : `export/lot.zip` regroupe `site/` et `prive/` ; c'est le
  fichier à déposer dans l'administration du serveur (voir plus bas).
- **Écrasement** : le dossier d'export est vidé à chaque export. Le script
  refuse un dossier non vide qu'il n'a pas créé lui-même.

## Serveur de la page de validation

Le dossier `serveur/` contient le site sur lequel le prothésiste valide les
cas. Seules les réponses de son compte (`VALIDATION_COMPTE_REFERENCE`,
`ludo` par défaut) servent à l'analyse. Un compte administrateur a la page de validation
(vue 3D comprise) en **mode test** : ses réponses sont enregistrées sous son
propre compte et n'entrent ni dans l'avancement du lot ni dans l'analyse.
Tout autre compte est refusé.
Il est prévu pour tourner sur un Raspberry Pi, exposé sur internet par
un tunnel qui fournit le HTTPS. Le serveur n'écoute que sur la machine
elle-même (`127.0.0.1:8000`) : c'est le tunnel qui s'y branche.

> Mise en ligne sur le Raspberry Pi avec Tailscale Funnel, envoi des lots
> et sauvegardes : voir [DEPLOIEMENT.md](DEPLOIEMENT.md).

### Lots (administration)

La validation se fait par **lots**, du nombre de cas que tu veux. Si les
stats d'un lot sont bonnes, tu peux passer à un lot plus grand ; sinon on
recommence avec un lot de même taille. Découpage en récits :
[docs/recits-lots.md](docs/recits-lots.md).

1. Sur le PC, analyse et export d'un nouveau lot (autant de cas que tu
   veux dans `cas_patient/`) :

   ```bash
   python controle_scan_jev.py --lot --export ./export
   ```

2. Dans le navigateur, page **`/admin`** du serveur (compte
   administrateur) : dépose `export/lot.zip`. Le lot devient le **lot
   actif** : c'est celui que Ludo voit. Un lot entamé et pas fini doit
   être abandonné explicitement (ses réponses restent en base).
3. Ludo valide les cas. Il peut s'arrêter et reprendre quand il veut : la
   page repart au premier cas sans réponse **du lot actif** et l'indique
   (« Reprise au cas 8 sur 20 »).
4. Dès qu'il a jugé tous les cas, le lot passe **terminé** et l'analyse de
   l'accord se lance sur le serveur (même calcul que `analyse_accord.py`,
   sur les seules réponses du lot). S'il annule ou complète ensuite une
   réponse, l'analyse est refaite. Le bouton **Lancer l'analyse** la fait à
   la demande, même sur un lot pas fini (analyse partielle).
5. `/admin` affiche le verdict et le conseil pour le lot suivant (plus
   grand si les stats sont bonnes, même taille sinon),
   le rapport (`analyse.html`) et le tableau (`cas.csv`), et l'historique
   de tous les lots.

**Stats bonnes** : aucun défaut manqué et kappa ≥ 0,6, sur tous les cas du
lot. Réglages dans `.env` (voir `.env.example`) :

| Variable | Rôle | Défaut |
|---|---|---|
| `VALIDATION_ADMINS` | comptes qui ont accès à `/admin` | aucun |
| `VALIDATION_COMPTE_REFERENCE` | compte du prothésiste | `ludo` |
| `VALIDATION_KAPPA_MIN` | kappa minimal | `0.6` |
| `VALIDATION_DEFAUTS_MAX` | défauts manqués tolérés | `0` |
| `VALIDATION_ANALYSE_AUTO` | analyse à la fin d'un lot (`0` : non) | `1` |

Les fichiers des lots sont dans `donnees/lots/<numéro>/` : `site/` (servi
à Ludo, sous `/lot/<numéro>/`), `prive/` (décisions du script, jamais
servies) et `analyse/`. Un lot copié avant l'administration
(`export/site`, `scripts/envoyer_lot.ps1`) est repris comme lot n° 1 avec
ses réponses ; faute de décisions du script sur le serveur, son analyse se
fait sur le PC. La transcription des commentaires vocaux reste sur le PC
(`analyse_accord.py --transcrire`, avec `--lot N` pour un seul lot).

### Validation

Le prothésiste voit un cas par carte, avec ses vues en vignettes :

| Geste | Bouton | Décision |
|---|---|---|
| glisser à droite | ✓ | conforme |
| glisser à gauche | ✕ | non conforme |
| glisser vers le haut | ? | impossible à juger sur ces images |

- Après « non conforme » ou « impossible », il choisit un ou plusieurs
  motifs et peut ajouter un commentaire. Après « conforme », une remarque
  reste possible.
- Dans ce même panneau, le bouton **Commentaire vocal** enregistre un
  message (3 minutes au plus) : un appui pour démarrer, un pour arrêter.
  L'enregistrement est envoyé dès l'arrêt, peut être réécouté, supprimé ou
  refait. Le navigateur demande l'accès au micro la première fois.
- Chaque réponse peut être annulée pendant quelques secondes : le cas
  revient.
- Toucher l'image l'agrandit (pincer pour zoomer, double appui pour
  zoomer ou revenir).
- Le bouton **3D** ouvre les fichiers du cas dans leur repère commun :
  un doigt pour tourner, deux pour zoomer et déplacer. Vues prédéfinies
  (occlusale, côtés A et B, site implantaire), lumière de face ou
  rasante, et chaque fichier peut être rendu transparent ou masqué.
  L'antagoniste est masqué en vue occlusale et sur le site, affiché sur
  les côtés ; le pré-opératoire est masqué à l'ouverture. Les trois
  décisions sont aussi disponibles dans la 3D.
- Sur ordinateur : flèches droite, gauche et haut ; Échap pour fermer.

### Sans réseau

Les décisions, motifs, annulations et commentaires vocaux sont d'abord
gardés sur le téléphone (IndexedDB), puis envoyés dans l'ordre dès que le
réseau le permet. Une pastille en haut de l'écran indique « Hors ligne » et
le nombre de réponses en attente d'envoi.

- La file survit à une fermeture ou un rechargement de la page : elle part
  à la prochaine ouverture avec du réseau.
- Une réponse annulée avant son envoi n'arrive jamais au serveur.
- Chaque réponse et chaque audio portent un identifiant créé par le
  téléphone : un renvoi après une coupure n'est enregistré qu'une fois.
- Les vues des 3 cas suivants sont préchargées, pour continuer quelques cas
  sans réseau.
- Limites : la page doit être ouverte avec du réseau (le premier
  chargement et la liste des cas viennent du serveur), et la 3D d'un cas
  n'est disponible que si elle a déjà été ouverte ou si le réseau est là.
- La réponse est enregistrée dès le geste. Il peut s'arrêter et reprendre
  plus tard : la page repart au premier cas sans réponse du lot actif.
- Une réponse restée sur le téléphone pendant qu'un nouveau lot a été mis
  en ligne est rattachée au lot sur lequel elle a été donnée.

Pour chaque réponse, la base `donnees/validation.db` (table `reponses`)
garde : la décision, les motifs, le commentaire, le temps passé sur le cas
(hors moments où l'appli est en arrière-plan), les vues regardées, le
nombre d'agrandissements, le nombre d'ouvertures de la 3D, le geste
utilisé (swipe, bouton ou 3d), l'identifiant créé par le téléphone
(`client_id`) et le moment de la décision sur le téléphone
(`horodatage_client`, en millisecondes), qui peut précéder l'enregistrement
sur le serveur (`cree_le`) si la réponse a attendu le réseau. Une
réponse annulée ou remplacée reste en base avec sa date d'annulation.

Les commentaires vocaux sont dans `donnees/audio/<compte>/`, au format
fourni par le téléphone (WebM sur Android, M4A sur iPhone), et listés
dans la table `audios` avec la réponse à laquelle ils se rattachent. Un
audio supprimé par le prothésiste est marqué en base, mais son fichier est
conservé.

### Mise en place

Depuis le dossier du projet, crée les dossiers des données et du lot :

```bash
mkdir -p donnees export/site
```

Crée un compte. Le mot de passe est demandé deux fois, sans s'afficher.
L'identifiant ne tient pas compte des majuscules : le compte `ludo` accepte
aussi `Ludo` à la connexion.

```bash
docker compose run --rm serveur compte ludo
```

Ou génère une phrase de passe facile à dicter, affichée une seule fois :

```bash
docker compose run --rm serveur compte ludo --generer
```

Lance le serveur. Il redémarre tout seul avec le Pi :

```bash
docker compose up -d serveur
```

Envoie ensuite les lots depuis `/admin` (voir « Lots »), avec
ton compte déclaré dans `VALIDATION_ADMINS`.

### three.js

La vue 3D utilise [three.js](https://threejs.org) (licence MIT), copié dans
`serveur/static/vendor/three/` : le site n'appelle aucun serveur externe.
Seules les classes utiles sont gardées, en un fichier minifié. Pour changer
de version (Node.js nécessaire) :

```bash
serveur/outils/maj_three.sh 0.186.1
```

### Comptes

- **Changer un mot de passe** : relance `docker compose run --rm serveur
  compte NOM`. L'ancien est remplacé et les appareils connectés avec sont
  déconnectés.
- **Supprimer un compte** : `docker compose run --rm serveur compte NOM
  --supprimer`. Ses sessions sont fermées.
- **Lister les comptes** : `docker compose run --rm serveur comptes`.

Les mots de passe ne sont jamais stockés : `donnees/comptes.json` ne
contient que leur empreinte (scrypt avec sel). Une connexion reste valable
60 jours sur l'appareil.

### Sécurité

- Toutes les adresses demandent une connexion, y compris les images et les
  fichiers 3D ; seule `/sante` (qui répond `ok`) est publique.
- Après 5 échecs sur un compte en 15 minutes, ce compte est bloqué
  15 minutes. Après 20 échecs depuis une même adresse en une heure, cette
  adresse est bloquée. Derrière le tunnel, indique dans `.env` l'en-tête
  qui porte l'adresse du visiteur (`VALIDATION_ENTETE_IP`, voir
  `.env.example`), sinon tous les visiteurs partagent la même adresse.
- Le cookie de connexion n'est envoyé qu'en HTTPS. Pour tester en
  `http://localhost` sans tunnel, mets `VALIDATION_COOKIE_SECURE=0` dans
  `.env`, et remets-le à 1 ensuite.
- Sauvegarde régulièrement le dossier `donnees/` : il contient les
  réponses et les commentaires vocaux du prothésiste.
  `docker compose run --rm serveur sauvegarder` en fait une archive
  cohérente dans `donnees/sauvegardes/` (les 14 dernières sont gardées) ;
  `scripts/recuperer_donnees.ps1` la rapatrie sur le PC.
- Le journal du serveur (`docker compose logs serveur`) trace les
  connexions et les échecs, avec l'adresse du visiteur.

## Analyse de l'accord prothésiste / script

L'administration du serveur fait cette analyse d'elle-même pour chaque
lot. Sur le PC, elle reste utile pour transcrire les commentaires vocaux
ou comparer une autre version du prompt. Une fois que Ludo a validé des
cas, récupère ses réponses (voir
[DEPLOIEMENT.md](DEPLOIEMENT.md), `scripts\recuperer_donnees.ps1`), puis :

```bash
python analyse_accord.py --export ./export --reponses ./sauvegardes/validation-20261201-031700.tar.gz
```

Ou avec Docker :

```bash
docker compose run --rm analyse --export ./export --reponses ./sauvegardes/validation-20261201-031700.tar.gz
```

Le rapport `analyse/analyse.html` et le tableau `analyse/cas.csv` (à ouvrir
dans Excel) comparent la décision de Ludo, prise comme référence, à celle
du script :

- **accord** et **kappa de Cohen** (accord corrigé du hasard : 1 parfait,
  0 hasard), pour tous les cas, le groupe d'ajustement et le groupe test ;
- **défauts manqués** : scans jugés non conformes par Ludo que le script
  aurait envoyés en production. C'est l'erreur à ramener à zéro ;
- part des envois en production validés par Ludo, et part des scans
  conformes que le script reconnaît ;
- matrices de confusion, avant et après les sécurités du script (seuil de
  confiance, alertes) ;
- stabilité de Jev (avec `--repetitions` à l'export), motifs de Ludo,
  temps de décision, décisions très rapides sans zoom ni 3D ;
- chaque désaccord, du plus grave au moins grave, avec une vue du cas,
  les motifs et commentaires de Ludo, la décision, la confiance et les
  alertes du script.

Les désaccords du **groupe test** ne sont pas détaillés par défaut : ces
cas servent à la mesure finale et ne doivent pas guider l'ajustement du
prompt. Ajoute `--details-test` une fois le prompt figé.

**Commentaires vocaux** : `--transcrire` les transcrit sur ce PC, sans
service externe, avec [faster-whisper](https://github.com/SYSTRAN/faster-whisper)
(le modèle est téléchargé au premier usage). Les transcriptions sont
gardées dans `analyse/transcriptions.json` et ne sont pas refaites (sauf
avec un autre modèle). La transcription se lance sans Docker : l'image ne
contient pas faster-whisper.

```bash
python -m pip install faster-whisper
```

```bash
python analyse_accord.py --export ./export --reponses ./sauvegardes/validation-20261201-031700.tar.gz --transcrire
```

**Un seul lot** : `--lot N` (numéro affiché dans `/admin`) ne garde que
les réponses de ce lot ; `--export` désigne alors l'export de ce lot.

**Ajuster le prompt** : modifie les consignes, refais l'export dans un
autre dossier (`--export ./export_v2`), puis relance l'analyse sur les
mêmes réponses (`--export ./export_v2 --sortie ./analyse_v2`). Les
réponses de Ludo portent sur les scans, pas sur une version du prompt :
elles restent valables d'une version à l'autre.

## Tests

Les tests utilisent des cas synthétiques générés à la volée.

Avec Docker, pour le script puis pour le serveur :

```bash
docker compose --profile dev run --rm tests
```

```bash
docker compose --profile dev run --rm tests-serveur
```

Sans Docker :

```bash
python -m pip install -r requirements-dev.txt
```

```bash
python -m pytest tests
```

Pour le serveur :

```bash
python -m pip install -r serveur/requirements-dev.txt
```

```bash
python -m pytest serveur/tests
```
