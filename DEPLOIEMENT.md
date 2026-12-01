# Déploiement de la page de validation sur le Raspberry Pi

La page de validation tourne sur le Pi dans Docker. Elle n'écoute que sur
le Pi lui-même (`127.0.0.1:8000`), et **Tailscale Funnel** l'expose sur
internet en HTTPS. Ton PC (Windows) prépare les lots et récupère les
réponses.

```
téléphone de Ludo ──HTTPS──▶ Tailscale Funnel (:8443) ──▶ 127.0.0.1:8000 ──▶ conteneur « serveur »
                                                        sur le Pi
PC ──ssh/scp──▶ Pi : envoi des lots (export/site), récupération des sauvegardes (donnees/)
```

> Les commandes Tailscale ci-dessous suivent la syntaxe actuelle de
> `tailscale funnel`. Je n'ai pas pu les vérifier sur la documentation en
> ligne : en cas de doute, `tailscale funnel --help` sur le Pi fait foi.

## 1. Prérequis sur le Pi

- Raspberry Pi OS **64 bits** (`uname -m` affiche `aarch64`).
- Tailscale installé et connecté (déjà le cas pour le RAG commercial).
- Docker et son plugin Compose :

  ```bash
  curl -fsSL https://get.docker.com | sh
  ```

  ```bash
  sudo usermod -aG docker $USER
  ```

  Déconnecte-toi puis reconnecte-toi pour que le groupe `docker` soit pris
  en compte, puis vérifie :

  ```bash
  docker compose version
  ```

- Depuis ton PC, une connexion SSH au Pi sans mot de passe (clé SSH)
  rend les scripts plus agréables, mais n'est pas obligatoire.

## 2. Installer le projet

Le dépôt est privé : clone-le avec une clé SSH déclarée sur GitHub, ou
avec un jeton d'accès personnel.

```bash
git clone git@github.com:alexisbrunet34/exploration.git ~/dentalAi
```

```bash
cd ~/dentalAi
```

```bash
mkdir -p donnees export
```

Crée le fichier `.env` (il n'est jamais versionné) :

```bash
cp .env.example .env
```

Dans `.env`, renseigne :

```
# Identifiant de ton utilisateur sur le Pi : commandes `id -u` et `id -g`
UID=1000
GID=1000
# Adresse du visiteur transmise par Tailscale Funnel
VALIDATION_ENTETE_IP=X-Forwarded-For
# Comptes qui ont accès à l'administration (/admin)
VALIDATION_ADMINS=alexis
```

`TYPESAFE_API_KEY` n'est pas utile sur le Pi : Jev est appelé depuis ton
PC. Si le port 8000 est déjà pris sur le Pi, ajoute `VALIDATION_PORT=8010`
(et utilise ce port à l'étape 4).

## 3. Comptes et démarrage

Compte de Ludo, avec une phrase de passe à lui dicter (affichée une fois) :

```bash
docker compose run --rm serveur compte ludo --generer
```

Ton compte, pour l'administration (`/admin`). Il ne peut pas juger de
cas : seul le compte de Ludo valide, pour que l'analyse ne porte que sur
ses réponses.

```bash
docker compose run --rm serveur compte alexis
```

Construction de l'image (quelques minutes la première fois) et démarrage.
Le serveur redémarre ensuite tout seul avec le Pi :

```bash
docker compose up -d --build serveur
```

Vérification, sur le Pi :

```bash
curl http://127.0.0.1:8000/sante
```

La réponse doit être `ok`.

## 4. Ouvrir l'accès avec Tailscale Funnel

Funnel n'accepte que quelques ports publics (443, 8443 et 10000). Si le RAG
commercial utilise déjà le port 443 sur ce Pi, prends le **8443**. Ça
n'affecte pas le RAG :

```bash
sudo tailscale funnel --bg --https=8443 http://127.0.0.1:8000
```

`--bg` garde l'accès ouvert en arrière-plan, y compris après un
redémarrage du Pi. Vérifie, et note l'adresse affichée :

```bash
tailscale funnel status
```

L'adresse est de la forme `https://<nom-du-pi>.<ton-tailnet>.ts.net:8443`.

N'utilise pas de chemin (`--set-path /validation`) : la page attend d'être
à la racine de l'adresse.

## 5. Vérifier depuis un téléphone

Fais-le **en 4G, wifi coupé**, pour passer par internet comme Ludo :

1. Ouvre l'adresse : la page de connexion s'affiche, avec un cadenas
   (certificat HTTPS valide).
2. Connecte-toi avec ton compte : tu arrives sur l'administration. Pour
   voir la page de validation comme Ludo, connecte-toi avec son compte
   (dans une fenêtre de navigation privée), sans garder de réponse : une
   réponse donnée compte dans son lot.
3. Sur le Pi, regarde le journal :

   ```bash
   docker compose logs --tail 20 serveur
   ```

   La ligne `connexion : compte « alexis », adresse …` doit montrer
   l'adresse publique de ton téléphone. Si elle indique `adresse inconnue`,
   Funnel ne transmet pas l'adresse du visiteur dans `X-Forwarded-For` :
   tout fonctionne quand même, seul le blocage par adresse est inactif
   (le blocage par compte reste actif).
4. Teste le micro (commentaire vocal) avec le compte de Ludo : il ne
   fonctionne qu'en HTTPS, donc seulement via cette adresse.

## 6. Envoyer un lot (depuis le PC)

Sur le PC, dans le dossier du projet :

```powershell
python controle_scan_jev.py --lot --export ./export
```

Ouvre ensuite `https://<nom-du-pi>.<ton-tailnet>.ts.net:8443/admin`,
connecte-toi avec ton compte (déclaré dans `VALIDATION_ADMINS`) et
dépose `export\lot.zip` (le nombre de cas est libre). Le lot est en ligne aussitôt ;
Ludo le voit en rechargeant sa page. L'analyse de ses réponses se lance
d'elle-même quand il a fini, et le verdict s'affiche dans `/admin`.

L'ancien envoi par SSH (`scripts\envoyer_lot.ps1`) reste possible tant
qu'aucun lot n'a été envoyé depuis `/admin` : ce lot est repris comme
lot n° 1.

## 7. Sauvegardes

Les réponses et les commentaires vocaux sont dans `~/dentalAi/donnees/` sur
le Pi. Une carte SD peut se corrompre : sauvegarde.

**Sauvegarde quotidienne sur le Pi** (garde les 14 dernières, dans
`donnees/sauvegardes/`). Ouvre la table cron :

```bash
crontab -e
```

et ajoute la ligne :

```
17 3 * * * cd ~/dentalAi && docker compose run --rm -T serveur sauvegarder >/dev/null 2>&1
```

**Copie sur ton PC** (à lancer régulièrement, et avant toute analyse) :

```powershell
.\scripts\recuperer_donnees.ps1 -Pi alexis@raspberrypi -Dossier ~/dentalAi
```

L'archive arrive dans `.\sauvegardes\` : `validation.db` (réponses),
`audio/` (commentaires vocaux) et `comptes.json`.

## 8. Mettre à jour

Sur le Pi :

```bash
cd ~/dentalAi
```

```bash
git pull
```

```bash
docker compose up -d --build serveur
```

La base existante est mise à jour automatiquement au démarrage ; les
réponses sont conservées.

## 9. Couper l'accès

Fermer l'accès internet (le serveur continue de tourner sur le Pi) :

```bash
sudo tailscale funnel --https=8443 off
```

Arrêter le serveur :

```bash
docker compose stop serveur
```

## Dépannage

| Symptôme | Piste |
|---|---|
| Erreur 502 sur l'adresse publique | Le serveur ne tourne pas : `docker compose ps`, puis `docker compose logs serveur`. |
| La connexion boucle sur la page de connexion | `VALIDATION_COOKIE_SECURE` doit valoir 1 (ou être absent) derrière Funnel. |
| « Trop de tentatives » | Attendre 15 min (compte) ou 1 h (adresse). Les essais sont dans le journal. |
| Le micro ne s'active pas | La page doit être ouverte en HTTPS (adresse Funnel) et le micro autorisé dans les réglages du navigateur. |
| `permission denied` sur `donnees/` | `UID`/`GID` de `.env` ne correspondent pas à ton utilisateur (`id -u`, `id -g`). |
| Le nouveau lot n'apparaît pas | Recharger la page ; l'historique de `/admin` doit le montrer comme lot actif. |
| `/admin` répond « Réservé à l'administration » | Le compte n'est pas dans `VALIDATION_ADMINS` (`.env`), puis `docker compose up -d serveur`. |
| Envoi du lot refusé | Le message indique la raison ; déposer `export/lot.zip` tel que produit par `--export`. |
