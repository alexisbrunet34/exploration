"""
Base SQLite du serveur (DONNEES/validation.db) : sessions de connexion,
tentatives de connexion échouées et réponses de validation.
"""

import hashlib
import json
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

-- Une ligne par décision. Une réponse annulée reste en base (annulee_le
-- renseigné) : on garde l'historique, seule la dernière réponse non
-- annulée d'un compte sur un cas compte.
CREATE TABLE IF NOT EXISTS reponses (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    compte        TEXT NOT NULL,
    cas_id        TEXT NOT NULL,
    lot_date      TEXT,
    decision      TEXT NOT NULL,
    motifs        TEXT NOT NULL DEFAULT '[]',
    commentaire   TEXT NOT NULL DEFAULT '',
    duree_ms      INTEGER,
    vues_vues     TEXT NOT NULL DEFAULT '[]',
    zooms         INTEGER NOT NULL DEFAULT 0,
    vues_3d       INTEGER NOT NULL DEFAULT 0,
    geste         TEXT,
    cree_le       REAL NOT NULL,
    modifiee_le   REAL,
    annulee_le    REAL
);
CREATE INDEX IF NOT EXISTS reponses_compte ON reponses (compte, cas_id);

-- Commentaires vocaux : fichier dans DONNEES/audio/<compte>/
CREATE TABLE IF NOT EXISTS audios (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    reponse_id  INTEGER NOT NULL REFERENCES reponses (id),
    compte      TEXT NOT NULL,
    fichier     TEXT NOT NULL,
    type        TEXT NOT NULL,
    taille      INTEGER NOT NULL,
    duree_ms    INTEGER,
    cree_le     REAL NOT NULL,
    supprime_le REAL
);
CREATE INDEX IF NOT EXISTS audios_reponse ON audios (reponse_id);
"""


# Colonnes apparues après la première version : ajoutées automatiquement
# à une base existante
COLONNES_AJOUTEES = {
    "reponses": {
        "vues_3d": "INTEGER NOT NULL DEFAULT 0",
        # Identifiant créé par le téléphone : une réponse renvoyée après une
        # coupure réseau n'est enregistrée qu'une fois
        "client_id": "TEXT",
        # Moment de la décision sur le téléphone (ms), même envoyée plus tard
        "horodatage_client": "REAL",
        # Empreinte du scan jugé (lot.json) : la réponse ne vaut que pour lui
        "cas_empreinte": "TEXT",
    },
    "audios": {
        "client_id": "TEXT",
    },
}

INDEX_AJOUTES = (
    "CREATE UNIQUE INDEX IF NOT EXISTS reponses_client "
    "ON reponses (compte, client_id)",
    "CREATE UNIQUE INDEX IF NOT EXISTS audios_client "
    "ON audios (compte, client_id)",
)


def _hash(jeton: str) -> str:
    # Seule l'empreinte du jeton est stockée : une copie de la base ne
    # permet pas de se faire passer pour un utilisateur connecté
    return hashlib.sha256(jeton.encode("ascii")).hexdigest()


class Base:
    def __init__(self, chemin: str):
        self.chemin = chemin
        with self._connexion() as c:
            c.executescript(SCHEMA)
            # Colonnes ajoutées après la création des tables
            for table, ajouts in COLONNES_AJOUTEES.items():
                colonnes = {r[1] for r in c.execute(f"PRAGMA table_info({table})")}
                for nom, definition in ajouts.items():
                    if nom not in colonnes:
                        c.execute(f"ALTER TABLE {table} ADD COLUMN {nom} {definition}")
            for index in INDEX_AJOUTES:
                c.execute(index)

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

    # --- réponses de validation ---------------------------------------------

    def _id_client(self, c, table: str, compte: str, client_id):
        if not client_id:
            return None
        row = c.execute(
            f"SELECT id FROM {table} WHERE compte = ? AND client_id = ?",
            (compte, client_id),
        ).fetchone()
        return row[0] if row else None

    def ajouter_reponse(self, compte: str, cas_id: str, lot_date, decision: str,
                        duree_ms, vues_vues: list, zooms: int, geste,
                        vues_3d: int = 0, client_id=None,
                        horodatage_client=None, cas_empreinte=None) -> int:
        with self._connexion() as c:
            # Déjà reçue (renvoi après une coupure) : rien ne change
            existant = self._id_client(c, "reponses", compte, client_id)
            if existant is not None:
                return existant
            # Une nouvelle réponse remplace la précédente sur le même cas
            c.execute(
                "UPDATE reponses SET annulee_le = ? WHERE compte = ? "
                "AND cas_id = ? AND annulee_le IS NULL",
                (time.time(), compte, cas_id),
            )
            cur = c.execute(
                "INSERT INTO reponses (compte, cas_id, lot_date, decision, "
                "duree_ms, vues_vues, zooms, vues_3d, geste, cree_le, "
                "client_id, horodatage_client, cas_empreinte) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (compte, cas_id, lot_date, decision, duree_ms,
                 json.dumps(vues_vues), zooms, vues_3d, geste, time.time(),
                 client_id, horodatage_client, cas_empreinte),
            )
        return cur.lastrowid

    def resoudre(self, table: str, compte: str, ref: str):
        """Identifiant serveur d'après un numéro ou un identifiant client."""
        if ref.isdigit():
            return int(ref)
        with self._connexion() as c:
            return self._id_client(c, table, compte, ref)

    def completer_reponse(self, compte: str, rid: int, motifs: list,
                          commentaire: str) -> bool:
        with self._connexion() as c:
            cur = c.execute(
                "UPDATE reponses SET motifs = ?, commentaire = ?, "
                "modifiee_le = ? WHERE id = ? AND compte = ? "
                "AND annulee_le IS NULL",
                (json.dumps(motifs, ensure_ascii=False), commentaire,
                 time.time(), rid, compte),
            )
        return cur.rowcount == 1

    def annuler_reponse(self, compte: str, rid: int) -> bool:
        with self._connexion() as c:
            cur = c.execute(
                "UPDATE reponses SET annulee_le = ? WHERE id = ? "
                "AND compte = ? AND annulee_le IS NULL",
                (time.time(), rid, compte),
            )
        return cur.rowcount == 1

    def reponses_valides(self, compte: str) -> list:
        with self._connexion() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM reponses WHERE compte = ? "
                "AND annulee_le IS NULL ORDER BY cree_le",
                (compte,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["motifs"] = json.loads(d["motifs"])
            d["vues_vues"] = json.loads(d["vues_vues"])
            out.append(d)
        return out

    def reponse_active(self, compte: str, rid: int) -> bool:
        with self._connexion() as c:
            row = c.execute(
                "SELECT 1 FROM reponses WHERE id = ? AND compte = ? "
                "AND annulee_le IS NULL",
                (rid, compte),
            ).fetchone()
        return row is not None

    # --- commentaires vocaux -------------------------------------------------

    def audio_existant(self, compte: str, client_id):
        with self._connexion() as c:
            return self._id_client(c, "audios", compte, client_id)

    def ajouter_audio(self, compte: str, rid: int, fichier: str, type_: str,
                      taille: int, duree_ms, client_id=None) -> int:
        with self._connexion() as c:
            cur = c.execute(
                "INSERT INTO audios (reponse_id, compte, fichier, type, taille, "
                "duree_ms, cree_le, client_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (rid, compte, fichier, type_, taille, duree_ms, time.time(),
                 client_id),
            )
        return cur.lastrowid

    def supprimer_audio(self, compte: str, aid: int) -> bool:
        """Marque l'audio supprimé ; le fichier reste (historique)."""
        with self._connexion() as c:
            cur = c.execute(
                "UPDATE audios SET supprime_le = ? WHERE id = ? AND compte = ? "
                "AND supprime_le IS NULL",
                (time.time(), aid, compte),
            )
        return cur.rowcount == 1

    def audios_du_compte(self, compte: str) -> list:
        with self._connexion() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(
                "SELECT * FROM audios WHERE compte = ? ORDER BY id", (compte,)
            ).fetchall()
        return [dict(r) for r in rows]
