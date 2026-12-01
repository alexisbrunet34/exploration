"use strict";

// ============================================================
// Boîte d'envoi : toutes les écritures (réponses, motifs, annulations,
// commentaires vocaux) passent par une file conservée sur le téléphone
// (IndexedDB). Elles sont envoyées dans l'ordre dès que le réseau le
// permet, et survivent à une coupure ou à un rechargement de la page.
// Chaque écriture porte un identifiant créé ici : un renvoi après une
// coupure n'est enregistré qu'une fois par le serveur.
// ============================================================

const Boite = (() => {
  const BASE = "validation-scans";
  const MAGASIN = "envoi";

  let db = null;          // null : IndexedDB indisponible, file en mémoire
  let ops = [];           // copie en mémoire, dans l'ordre d'envoi
  let compteurLocal = 0;
  let compte = null;      // seules les écritures de ce compte sont envoyées
  let enCours = false;
  let enVol = null;       // écriture en cours d'envoi : ne peut plus être retirée
  let minuterie = null;
  let delai = 0;
  let surEchec = () => {};
  let surDeconnexion = () => {};
  const abonnes = new Set();

  // --- stockage ---------------------------------------------------------

  const req = (r) => new Promise((ok, ko) => {
    r.onsuccess = () => ok(r.result);
    r.onerror = () => ko(r.error);
  });

  async function ouvrirBase() {
    if (!window.indexedDB) return null;
    try {
      const ouverture = indexedDB.open(BASE, 1);
      ouverture.onupgradeneeded = () =>
        ouverture.result.createObjectStore(MAGASIN, { keyPath: "seq", autoIncrement: true });
      return await req(ouverture);
    } catch (e) {
      return null;   // navigation privée, stockage bloqué…
    }
  }

  const magasin = (mode) => db.transaction(MAGASIN, mode).objectStore(MAGASIN);

  async function enregistrer(op) {
    if (db) {
      try {
        op.seq = await req(magasin("readwrite").add(op));
        return;
      } catch (e) { /* stockage plein : on garde la file en mémoire */ }
    }
    op.seq = `m${++compteurLocal}`;
  }

  async function effacer(op) {
    if (db && typeof op.seq === "number") {
      try { await req(magasin("readwrite").delete(op.seq)); } catch (e) { /* ignoré */ }
    }
  }

  // --- état ---------------------------------------------------------------

  const miens = () => ops.filter((o) => o.compte === compte);

  // Nombre de réponses concernées (une réponse peut avoir plusieurs
  // écritures en attente : décision, motifs, audio)
  const reponsesConcernees = () => new Set(miens().map((o) => o.ref || o.aid)).size;

  function notifier() {
    const n = reponsesConcernees();
    abonnes.forEach((f) => f(n));
  }

  // --- envoi ----------------------------------------------------------------

  async function executer(op) {
    const json = (methode, url, corps) => fetch(url, {
      method: methode,
      credentials: "same-origin",
      headers: corps ? { "Content-Type": "application/json" } : {},
      body: corps ? JSON.stringify(corps) : undefined,
    });
    const ref = encodeURIComponent(op.ref || "");
    let r;
    try {
      if (op.type === "creer") r = await json("POST", "/api/reponses", op.corps);
      else if (op.type === "completer") r = await json("PATCH", `/api/reponses/${ref}`, op.corps);
      else if (op.type === "annuler") r = await json("DELETE", `/api/reponses/${ref}`);
      else if (op.type === "suppr_audio") r = await json("DELETE", `/api/audios/${encodeURIComponent(op.aid)}`);
      else if (op.type === "audio") {
        r = await fetch(
          `/api/reponses/${ref}/audio?duree_ms=${Math.round(op.duree || 0)}` +
          `&client_id=${encodeURIComponent(op.aid)}`,
          { method: "POST", credentials: "same-origin",
            headers: { "Content-Type": op.blob.type || "audio/webm" }, body: op.blob },
        );
      } else return "abandon";
    } catch (e) {
      return "reessayer";       // pas de réseau
    }
    if (r.ok) return "ok";
    if (r.status === 401) return "connexion";
    if (r.status === 429 || r.status >= 500) return "reessayer";
    // 404 sur une modification : la réponse a été annulée entre-temps
    if (r.status === 404 && op.type !== "creer") return "abandon";
    return "echec";
  }

  async function retirer(op) {
    ops = ops.filter((o) => o !== op);
    await effacer(op);
  }

  async function vider() {
    if (enCours || !compte) return;
    enCours = true;
    clearTimeout(minuterie);
    try {
      for (;;) {
        const op = miens()[0];
        if (!op) { delai = 0; break; }
        enVol = op;
        const resultat = await executer(op);
        enVol = null;
        if (resultat === "reessayer") {
          // Nouvel essai de plus en plus espacé, et dès le retour du réseau
          delai = Math.min(Math.max(2000, delai * 2), 30000);
          minuterie = setTimeout(vider, delai);
          break;
        }
        if (resultat === "connexion") {
          surDeconnexion();
          break;
        }
        await retirer(op);
        if (resultat === "echec") surEchec(op);
        delai = 0;
        notifier();
      }
    } finally {
      enCours = false;
      notifier();
    }
  }

  window.addEventListener("online", () => vider());
  document.addEventListener("visibilitychange", () => { if (!document.hidden) vider(); });

  // --- interface --------------------------------------------------------------

  return {
    async demarrer(compteCourant, { echec, deconnexion } = {}) {
      compte = compteCourant;
      if (echec) surEchec = echec;
      if (deconnexion) surDeconnexion = deconnexion;
      db = await ouvrirBase();
      if (db) {
        try { ops = await req(magasin("readonly").getAll()); } catch (e) { ops = []; }
      }
      notifier();
      vider();
    },

    /** Écritures en attente de ce compte (copie). */
    enAttente() { return miens().slice(); },

    nombre() { return miens().length; },

    persistante() { return db !== null; },

    async ajouter(op) {
      op.compte = compte;
      op.cree = Date.now();
      await enregistrer(op);
      ops.push(op);
      notifier();
      vider();
    },

    /**
     * Retire les écritures pas encore envoyées qui vérifient `filtre` et
     * les renvoie. Une écriture en cours d'envoi n'est pas retirée.
     */
    async retirer(filtre) {
      const cibles = miens().filter((o) => o !== enVol && filtre(o));
      for (const op of cibles) await retirer(op);
      notifier();
      return cibles;
    },

    /** Nombre de réponses dont une écriture n'est pas encore envoyée. */
    reponsesEnAttente() { return reponsesConcernees(); },

    abonner(f) { abonnes.add(f); f(reponsesConcernees()); },

    vider,
  };
})();

/** Identifiant unique créé sur le téléphone. */
function nouvelId() {
  if (window.crypto && crypto.randomUUID) return crypto.randomUUID();
  const octets = new Uint8Array(16);
  crypto.getRandomValues(octets);
  return [...octets].map((o) => o.toString(16).padStart(2, "0")).join("");
}
