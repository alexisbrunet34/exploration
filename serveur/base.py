"""
Base SQLite du serveur (DONNEES/validation.db) : sessions de connexion,
tentatives de connexion échouées, lots de cas et réponses de validation.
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

-- Lots de cas envoyés depuis l'administration, un par session de
-- validation (taille libre). Le lot de plus grand numéro
-- est le lot actif, celui que le prothésiste voit.
CREATE TABLE IF NOT EXISTS lots (
    numero      INTEGER PRIMARY KEY,
    palier      INTEGER,            -- inutilisé (taille libre : nb_cas)
    nb_cas      INTEGER NOT NULL,
    site        TEXT NOT NULL,      -- dossier servi (lot.json, cas/)
    prive       TEXT,               -- décisions du script, jamais servies
    statut      TEXT NOT NULL,      -- en_cours, termine, abandonne
    cree_le     REAL NOT NULL,
    termine_le  REAL,
    analyse_le  REAL,
    resultat    TEXT,               -- indicateurs et verdict (JSON)
    meta        TEXT NOT NULL DEFAULT '{}'
);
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
        # Lot auquel la réponse appartient (NULL : avant les lots)
        "lot": "INTEGER",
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
    "CREATE INDEX IF NOT EXISTS reponses_lot ON reponses (lot, compte, cas_id)",
)

STATUTS_LOT = ("en_cours", "termine", "abandonne")
_TOUS = object()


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
                        horodatage_client=None, cas_empreinte=None,
                        lot=None) -> int:
        with self._connexion() as c:
            # Déjà reçue (renvoi après une coupure) : rien ne change
            existant = self._id_client(c, "reponses", compte, client_id)
            if existant is not None:
                return existant
            # Une nouvelle réponse remplace la précédente sur le même cas,
            # dans le même lot
            c.execute(
                "UPDATE reponses SET annulee_le = ? WHERE compte = ? "
                "AND cas_id = ? AND lot IS ? AND annulee_le IS NULL",
                (time.time(), compte, cas_id, lot),
            )
            cur = c.execute(
                "INSERT INTO reponses (compte, cas_id, lot_date, decision, "
                "duree_ms, vues_vues, zooms, vues_3d, geste, cree_le, "
                "client_id, horodatage_client, cas_empreinte, lot) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (compte, cas_id, lot_date, decision, duree_ms,
                 json.dumps(vues_vues), zooms, vues_3d, geste, time.time(),
                 client_id, horodatage_client, cas_empreinte, lot),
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

    def reponses_valides(self, compte: str, lot=_TOUS) -> list:
        """Réponses non annulées du compte (d'un seul lot si lot est donné)."""
        sql, params = "SELECT * FROM reponses WHERE compte = ? AND annulee_le IS NULL", [compte]
        if lot is not _TOUS:
            sql += " AND lot IS ?"
            params.append(lot)
        with self._connexion() as c:
            c.row_factory = sqlite3.Row
            rows = c.execute(sql + " ORDER BY cree_le, id", params).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["motifs"] = json.loads(d["motifs"])
            d["vues_vues"] = json.loads(d["vues_vues"])
            out.append(d)
        return out

    def lot_de_reponse(self, compte: str, rid: int):
        with self._connexion() as c:
            row = c.execute("SELECT lot FROM reponses WHERE id = ? AND compte = ?",
                            (rid, compte)).fetchone()
        return row[0] if row else None

    def derniere_modification(self, compte: str, lot: int):
        """Moment du dernier changement des réponses du compte dans le lot."""
        with self._connexion() as c:
            row = c.execute(
                "SELECT MAX(MAX(cree_le, COALESCE(modifiee_le, 0), "
                "COALESCE(annulee_le, 0))) FROM reponses WHERE compte = ? AND lot = ?",
                (compte, lot),
            ).fetchone()
        return row[0]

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

    # --- lots -----------------------------------------------------------------

    @staticmethod
    def _lot(row):
        if row is None:
            return None
        d = dict(row)
        d["resultat"] = json.loads(d["resultat"]) if d["resultat"] else None
        d["meta"] = json.loads(d["meta"] or "{}")
        return d

    def prochain_numero_lot(self) -> int:
        with self._connexion() as c:
            return (c.execute("SELECT MAX(numero) FROM lots").fetchone()[0] or 0) + 1

    def creer_lot(self, numero: int, palier, nb_cas: int, site: str, prive,
                  meta: dict | None = None) -> int:
        """
        Ajoute un lot, qui devient le lot actif. Le lot actif précédent,
        s'il n'était pas terminé, est marqué abandonné.
        """
        with self._connexion() as c:
            c.execute("UPDATE lots SET statut = 'abandonne' WHERE statut = 'en_cours'")
            c.execute(
                "INSERT INTO lots (numero, palier, nb_cas, site, prive, statut, "
                "cree_le, meta) VALUES (?, ?, ?, ?, ?, 'en_cours', ?, ?)",
                (numero, palier, nb_cas, site, prive, time.time(),
                 json.dumps(meta or {}, ensure_ascii=False)),
            )
        return numero

    def lot(self, numero: int):
        with self._connexion() as c:
            c.row_factory = sqlite3.Row
            return self._lot(c.execute("SELECT * FROM lots WHERE numero = ?",
                                       (numero,)).fetchone())

    def lot_actif(self):
        with self._connexion() as c:
            c.row_factory = sqlite3.Row
            return self._lot(c.execute(
                "SELECT * FROM lots ORDER BY numero DESC LIMIT 1").fetchone())

    def lots(self) -> list:
        with self._connexion() as c:
            c.row_factory = sqlite3.Row
            return [self._lot(r) for r in
                    c.execute("SELECT * FROM lots ORDER BY numero DESC")]

    def maj_lot(self, numero: int, **champs):
        if not champs:
            return
        if "resultat" in champs and champs["resultat"] is not None:
            champs["resultat"] = json.dumps(champs["resultat"], ensure_ascii=False)
        if "statut" in champs and champs["statut"] not in STATUTS_LOT:
            raise ValueError(champs["statut"])
        colonnes = ", ".join(f"{k} = ?" for k in champs)
        with self._connexion() as c:
            c.execute(f"UPDATE lots SET {colonnes} WHERE numero = ?",
                      (*champs.values(), numero))

    def rattacher_reponses_sans_lot(self, numero: int) -> int:
        """Migration : les réponses d'avant les lots vont au lot donné."""
        with self._connexion() as c:
            return c.execute("UPDATE reponses SET lot = ? WHERE lot IS NULL",
                             (numero,)).rowcount
