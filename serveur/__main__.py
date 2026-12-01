"""
Commandes du serveur de validation.

    python -m serveur demarrer                    lance le serveur
    python -m serveur compte NOM                  crée le compte ou change
                                                  son mot de passe
    python -m serveur compte NOM --generer        idem, avec une phrase de
                                                  passe générée
    python -m serveur compte NOM --supprimer      supprime le compte
    python -m serveur comptes                     liste les comptes
    python -m serveur sauvegarder [--garder N]    archive la base et les
                                                  audios dans
                                                  DONNEES/sauvegardes/
"""

import argparse
import getpass
import logging
import os
import sqlite3
import sys
import tarfile
import tempfile
from datetime import datetime

from .app import Config
from .base import Base
from .comptes import Comptes, generer_phrase


def _demander_mot_de_passe() -> str:
    for _ in range(3):
        mdp = getpass.getpass("Mot de passe : ")
        if getpass.getpass("Confirme le mot de passe : ") == mdp:
            return mdp
        print("Les deux saisies sont différentes, recommence.")
    raise SystemExit("Abandon.")


def commande_compte(args, config: Config):
    os.makedirs(config.donnees, exist_ok=True)
    comptes = Comptes(config.chemin_comptes)
    base = Base(config.chemin_base)
    nom = args.nom.strip().lower()

    if args.supprimer:
        if not comptes.supprimer(nom):
            raise SystemExit(f"Le compte « {nom} » n'existe pas.")
        n = base.supprimer_sessions_du_compte(nom)
        print(f"Compte « {nom} » supprimé ({n} session(s) fermée(s)).")
        return

    existait = nom in comptes.lire()
    if args.generer:
        mdp = generer_phrase()
    else:
        mdp = _demander_mot_de_passe()
    try:
        comptes.definir(nom, mdp)
    except ValueError as exc:
        raise SystemExit(str(exc))

    if existait:
        # Les appareils connectés avec l'ancien mot de passe sont déconnectés
        n = base.supprimer_sessions_du_compte(nom)
        print(f"Mot de passe de « {nom} » changé ({n} session(s) fermée(s)).")
    else:
        print(f"Compte « {nom} » créé.")
    if args.generer:
        print("\nPhrase de passe (affichée une seule fois, note-la) :\n")
        print(f"    {mdp}\n")


def commande_sauvegarder(args, config: Config):
    """
    Archive cohérente de la base (copie SQLite faite par SQLite lui-même,
    même serveur en marche) et des commentaires vocaux. Garde les N
    dernières archives.
    """
    dossier = os.path.join(config.donnees, "sauvegardes")
    os.makedirs(dossier, exist_ok=True)
    nom = f"validation-{datetime.now():%Y%m%d-%H%M%S}.tar.gz"
    chemin = os.path.join(dossier, nom)

    with tempfile.TemporaryDirectory() as tmp:
        copie = os.path.join(tmp, "validation.db")
        if os.path.exists(config.chemin_base):
            source = sqlite3.connect(config.chemin_base)
            cible = sqlite3.connect(copie)
            with cible:
                source.backup(cible)
            source.close()
            cible.close()
        with tarfile.open(chemin + ".part", "w:gz") as tar:
            if os.path.exists(copie):
                tar.add(copie, arcname="validation.db")
            audio = os.path.join(config.donnees, "audio")
            if os.path.isdir(audio):
                tar.add(audio, arcname="audio")
            if os.path.exists(config.chemin_comptes):
                tar.add(config.chemin_comptes, arcname="comptes.json")
    os.replace(chemin + ".part", chemin)

    archives = sorted(f for f in os.listdir(dossier)
                      if f.startswith("validation-") and f.endswith(".tar.gz"))
    for ancienne in archives[:-args.garder] if args.garder > 0 else []:
        os.remove(os.path.join(dossier, ancienne))
    # Dernière ligne : nom de l'archive, lu par le script de récupération
    print(nom)


def commande_demarrer(args, config: Config):
    import uvicorn

    from .app import create_app

    app = create_app(config)
    if not app.state.comptes.lire():
        print("Attention : aucun compte n'est défini. Crée-en un avec "
              "« python -m serveur compte NOM ».", file=sys.stderr)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s : %(message)s")
    uvicorn.run(app, host=args.hote, port=args.port, proxy_headers=False,
                server_header=False, log_level="info")


def main(argv=None):
    p = argparse.ArgumentParser(prog="serveur",
                                description="Serveur de la page de validation")
    sub = p.add_subparsers(dest="commande", required=True)

    d = sub.add_parser("demarrer", help="lance le serveur")
    d.add_argument("--hote", default="0.0.0.0")
    d.add_argument("--port", type=int, default=8000)

    c = sub.add_parser("compte", help="crée un compte ou change son mot de passe")
    c.add_argument("nom")
    g = c.add_mutually_exclusive_group()
    g.add_argument("--generer", action="store_true",
                   help="génère une phrase de passe facile à dicter")
    g.add_argument("--supprimer", action="store_true",
                   help="supprime le compte et ferme ses sessions")

    sub.add_parser("comptes", help="liste les comptes")

    s = sub.add_parser("sauvegarder",
                       help="archive la base et les audios (DONNEES/sauvegardes)")
    s.add_argument("--garder", type=int, default=14,
                   help="nombre d'archives conservées (défaut : 14)")

    args = p.parse_args(argv)
    config = Config.depuis_env()

    if args.commande == "demarrer":
        commande_demarrer(args, config)
    elif args.commande == "compte":
        commande_compte(args, config)
    elif args.commande == "sauvegarder":
        commande_sauvegarder(args, config)
    elif args.commande == "comptes":
        noms = sorted(Comptes(config.chemin_comptes).lire())
        print("\n".join(noms) if noms else "Aucun compte.")


if __name__ == "__main__":
    main()
