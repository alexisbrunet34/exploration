"""
Comptes de la page de validation.

Les comptes sont dans DONNEES/comptes.json, sous la forme
{"nom": "empreinte du mot de passe"}. Le mot de passe n'est jamais stocké :
seule son empreinte scrypt (avec un sel aléatoire) l'est. Le fichier est
relu à chaque connexion : un changement prend effet sans redémarrage.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile

# Coût de scrypt : ~16 Mo de mémoire par calcul, quelques dizaines de
# millisecondes sur un PC, un peu plus sur un Raspberry Pi
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_LEN = 32

NOM_VALIDE = re.compile(r"^[a-z0-9_-]{1,32}$")
LONGUEUR_MIN = 10


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hacher(mot_de_passe: str) -> str:
    sel = secrets.token_bytes(16)
    h = hashlib.scrypt(mot_de_passe.encode("utf-8"), salt=sel, n=SCRYPT_N,
                       r=SCRYPT_R, p=SCRYPT_P, dklen=SCRYPT_LEN)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(sel)}${_b64(h)}"


def verifier(mot_de_passe: str, empreinte: str) -> bool:
    try:
        algo, n, r, p, sel, attendu = empreinte.split("$")
        if algo != "scrypt":
            return False
        sel, attendu = base64.b64decode(sel), base64.b64decode(attendu)
        h = hashlib.scrypt(mot_de_passe.encode("utf-8"), salt=sel, n=int(n),
                           r=int(r), p=int(p), dklen=len(attendu))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(h, attendu)


# Empreinte de référence : vérifiée quand le compte n'existe pas, pour que
# la réponse prenne le même temps et ne révèle pas les noms de compte
_EMPREINTE_FACTICE = hacher(secrets.token_hex(16))


class Comptes:
    def __init__(self, chemin: str):
        self.chemin = chemin

    def lire(self) -> dict:
        try:
            with open(self.chemin, encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        return data if isinstance(data, dict) else {}

    def _ecrire(self, data: dict):
        dossier = os.path.dirname(os.path.abspath(self.chemin))
        os.makedirs(dossier, exist_ok=True)
        # Écriture atomique : le serveur ne lit jamais un fichier à moitié écrit
        fd, tmp = tempfile.mkstemp(dir=dossier, prefix=".comptes-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.chemin)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise

    def definir(self, nom: str, mot_de_passe: str):
        if not NOM_VALIDE.match(nom):
            raise ValueError(
                "Nom de compte invalide : lettres minuscules, chiffres, - et _ "
                "uniquement (32 caractères au plus)."
            )
        if len(mot_de_passe) < LONGUEUR_MIN:
            raise ValueError(
                f"Mot de passe trop court ({LONGUEUR_MIN} caractères minimum)."
            )
        data = self.lire()
        data[nom] = hacher(mot_de_passe)
        self._ecrire(data)

    def supprimer(self, nom: str) -> bool:
        data = self.lire()
        if nom not in data:
            return False
        del data[nom]
        self._ecrire(data)
        return True

    def authentifier(self, nom: str, mot_de_passe: str) -> bool:
        empreinte = self.lire().get(nom)
        if empreinte is None:
            verifier(mot_de_passe, _EMPREINTE_FACTICE)
            return False
        return verifier(mot_de_passe, empreinte)


def generer_phrase(nb_mots: int = 5) -> str:
    """Phrase de passe facile à dicter, ex. 'tortue-violette-escalier-midi-sel'."""
    chemin = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mots.txt")
    with open(chemin, encoding="utf-8") as f:
        mots = sorted({m.strip() for m in f if m.strip()})
    return "-".join(secrets.choice(mots) for _ in range(nb_mots))
