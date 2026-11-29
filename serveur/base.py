"""
Base SQLite du serveur (DONNEES/validation.db) : sessions de connexion et
tentatives de connexion échouées. Les réponses du prothésiste y seront
ajoutées avec la page de validation.
"""

import hashlib
import secrets
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    jeton_hash TEXT PRIMARY KEY,
    compte     TEXT NOT NULL,
    cree_le    REAL NOT NULL,
    expire_le  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS sessions_compte ON sessions (compte);

CREATE TABLE IF NOT EXISTS echecs_connexion (
    cle        TEXT NOT NULL,
    horodatage REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS echecs_cle ON echecs_connexion (cle, horodatage);
"""


def _hash(jeton: str) -> str:
    # Seule l'empreinte du jeton est stockée : une copie de la base ne
    # permet pas de se faire passer pour un utilisateur connecté
    return hashlib.sha256(jeton.encode("ascii")).hexdigest()


class Base:
    def __init__(self, chemin: str):
        self.chemin = chemin
        with self._connexion() as c:
            c.executescript(SCHEMA)

    def _connexion(self):
        c = sqlite3.connect(self.chemin, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    # --- sessions ---------------------------------------------------------

    def creer_session(self, compte: str, duree_s: float) -> str:
        jeton = secrets.token_urlsafe(32)
        now = time.time()
        with self._connexion() as c:
            c.execute(
                "INSERT INTO sessions VALUES (?, ?, ?, ?)",
                (_hash(jeton), compte, now, now + duree_s),
            )
            c.execute("DELETE FROM sessions WHERE expire_le < ?", (now,))
        return jeton

    def compte_de_session(self, jeton: str):
        if not jeton:
            return None
        with self._connexion() as c:
            row = c.execute(
                "SELECT compte FROM sessions WHERE jeton_hash = ? "
                "AND expire_le > ?",
                (_hash(jeton), time.time()),
            ).fetchone()
        return row[0] if row else None

    def supprimer_session(self, jeton: str):
        with self._connexion() as c:
            c.execute("DELETE FROM sessions WHERE jeton_hash = ?",
                      (_hash(jeton),))

    def supprimer_sessions_du_compte(self, compte: str) -> int:
        with self._connexion() as c:
            cur = c.execute("DELETE FROM sessions WHERE compte = ?", (compte,))
        return cur.rowcount

    # --- échecs de connexion ----------------------------------------------

    def noter_echec(self, *cles: str):
        now = time.time()
        with self._connexion() as c:
            c.executemany(
                "INSERT INTO echecs_connexion VALUES (?, ?)",
                [(k, now) for k in cles],
            )
            # On ne garde qu'un jour d'historique
            c.execute("DELETE FROM echecs_connexion WHERE horodatage < ?",
                      (now - 86400,))

    def echecs_recents(self, cle: str, fenetre_s: float):
        """(nombre d'échecs dans la fenêtre, horodatage du plus ancien)."""
        with self._connexion() as c:
            n, premier = c.execute(
                "SELECT COUNT(*), MIN(horodatage) FROM echecs_connexion "
                "WHERE cle = ? AND horodatage > ?",
                (cle, time.time() - fenetre_s),
            ).fetchone()
        return n, premier

    def effacer_echecs(self, cle: str):
        with self._connexion() as c:
            c.execute("DELETE FROM echecs_connexion WHERE cle = ?", (cle,))
