"use strict";

// ============================================================
// Page de validation : un cas par carte, une décision par geste.
//   droite : conforme      gauche : non conforme
//   haut   : impossible à juger sur ces images
// ============================================================

const $ = (id) => document.getElementById(id);

const etat = {
  compte: null,
  lot: null,
  cas: [],            // cas du lot, dans l'ordre de présentation
  reponses: {},       // cas_id -> { ref, decision } (ref : id serveur ou client)
  decisions: {},
  motifs: {},
  courant: null,      // cas affiché et mesures associées
  prioritaire: null,  // cas à remontrer en premier (après une annulation)
  derniere: null,     // dernière réponse, pour l'annulation
  occupe: false,
  enAttente: null,    // cas non conforme / impossible encore affiché pendant la saisie des motifs
};

const TAMPONS = {
  conforme: ".tampon-conforme",
  non_conforme: ".tampon-non-conforme",
  impossible: ".tampon-impossible",
};

// ------------------------------------------------------------
// Échanges avec le serveur
// ------------------------------------------------------------

async function api(methode, url, corps) {
  const options = { method: methode, credentials: "same-origin", headers: {} };
  if (corps !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(corps);
  }
  const r = await fetch(url, options);
  if (r.status === 401) {
    location.href = "/connexion?suite=/";
    throw new Error("déconnecté");
  }
  if (!r.ok) throw new Error(`Erreur ${r.status}`);
  return r.json();
}

// Le numéro du lot est dans l'adresse : pas de confusion, dans le cache du
// navigateur, avec un cas du même nom d'un lot précédent
const urlLot = (fichier, cas) => {
  const lot = etat.lot && etat.lot.numero ? `${etat.lot.numero}/` : "";
  return `/lot/${lot}cas/${encodeURIComponent(cas.id)}/${fichier}`;
};

// ------------------------------------------------------------
// Démarrage
// ------------------------------------------------------------

async function demarrer() {
  let data;
  try {
    data = await api("GET", "/api/validation");
  } catch (e) {
    afficherMessage("Connexion impossible", "Vérifie ton réseau puis recharge la page.");
    return;
  }
  const reponses = {};
  for (const [cas, r] of Object.entries(data.reponses || {})) {
    reponses[cas] = { ref: String(r.id), decision: r.decision };
  }
  Object.assign(etat, {
    compte: data.compte,
    lot: data.lot,
    cas: (data.lot && data.lot.cas) || [],
    reponses,
    decisions: data.decisions,
    motifs: data.motifs,
  });
  $("bandeau-test").hidden = !data.test;

  await Boite.demarrer(etat.compte, {
    echec: echecEnvoi,
    deconnexion: () => { location.href = "/connexion?suite=/"; },
  });
  // Écritures pas encore envoyées (coupure, page rechargée) : déjà
  // comptées comme faites, si elles portent sur ce lot
  const numero = etat.lot && etat.lot.numero;
  for (const op of Boite.enAttente()) {
    if (op.type === "creer" && (op.corps.lot || numero) === numero) {
      etat.reponses[op.corps.cas_id] = { ref: op.ref, decision: op.corps.decision };
    } else if (op.type === "annuler") {
      for (const [cas, r] of Object.entries(etat.reponses)) {
        if (r.ref === op.ref) delete etat.reponses[cas];
      }
    }
  }
  Boite.abonner(majEnvoi);
  window.addEventListener("online", () => majEnvoi(Boite.reponsesEnAttente()));
  window.addEventListener("offline", () => majEnvoi(Boite.reponsesEnAttente()));
  window.addEventListener("beforeunload", (e) => {
    // Sans stockage local, la file disparaîtrait avec la page
    if (!Boite.persistante() && Boite.nombre()) e.preventDefault();
  });

  installerGestes();
  installerBoutons();
  afficherSuivant();
  if (!lireStockage("aide-vue")) {
    ouvrirAide();
  } else {
    // Reprise d'un lot entamé : là où il s'était arrêté
    const total = etat.cas.length;
    const faits = etat.cas.filter((c) => etat.reponses[c.id]).length;
    if (faits > 0 && faits < total) afficherToast(`Reprise au cas ${faits + 1} sur ${total}`);
  }
}

function prochainCas() {
  const libre = (c) => !etat.reponses[c.id];
  if (etat.prioritaire) {
    const p = etat.cas.find((c) => c.id === etat.prioritaire && libre(c));
    etat.prioritaire = null;
    if (p) return p;
  }
  return etat.cas.find(libre) || null;
}

function majProgression() {
  const total = etat.cas.length;
  const faits = etat.cas.filter((c) => etat.reponses[c.id]).length;
  $("compteur").textContent = total ? `${faits} / ${total} cas` : "";
  $("jauge-remplie").style.width = total ? `${(100 * faits) / total}%` : "0";
}

// ------------------------------------------------------------
// Affichage d'un cas
// ------------------------------------------------------------

function afficherSuivant(depuis) {
  majProgression();
  const cas = prochainCas();
  if (!etat.cas.length) {
    afficherMessage("Aucun cas à valider",
      "Il n'y a pas encore de cas sur le serveur. Reviens plus tard.");
    return;
  }
  if (!cas) {
    afficherFin();
    return;
  }
  afficherCas(cas, depuis);
  prechargerSuivant(cas);
}

function afficherCas(cas, depuis) {
  $("message").hidden = true;
  $("fantome").hidden = false;
  $("actions").hidden = false;
  const carte = $("carte");
  carte.hidden = false;
  carte.className = "carte";
  carte.style.transform = depuis || "";
  carte.style.opacity = "";
  document.querySelectorAll(".tampon").forEach((t) => (t.style.opacity = 0));

  etat.courant = {
    cas,
    vue: 0,
    vuesVues: new Set(),
    zooms: 0,
    vues3d: 0,
    cumul: 0,
    debut: document.hidden ? null : performance.now(),
  };

  $("btn-3d").hidden = !(cas.modeles && cas.modeles.length);
  const index = etat.cas.indexOf(cas) + 1;
  $("cas-nom").textContent = `Cas ${index}`;
  $("cas-nom").title = cas.id;

  const vignettes = $("vignettes");
  vignettes.replaceChildren();
  cas.vues.forEach((vue, i) => {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "vignette";
    b.setAttribute("role", "tab");
    b.setAttribute("aria-label", vue.description);
    const img = document.createElement("img");
    img.src = urlLot(vue.fichier, cas);
    img.alt = "";
    img.loading = "lazy";
    b.append(img);
    b.addEventListener("click", () => choisirVue(i));
    vignettes.append(b);
  });
  choisirVue(0);

  if (depuis) {
    // Retour animé (annulation) depuis le bord de l'écran
    void carte.offsetWidth;  // applique la position de départ avant l'animation
    carte.classList.add("retour");
    carte.style.transform = "";
  } else {
    carte.classList.add("entree");
  }
}

function choisirVue(i) {
  const c = etat.courant;
  const vue = c.cas.vues[i];
  if (!vue) return;
  c.vue = i;
  c.vuesVues.add(vue.nom);
  $("vue").src = urlLot(vue.fichier, c.cas);
  $("vue").alt = vue.description;
  $("vue-description").textContent = vue.description;
  [...$("vignettes").children].forEach((b, k) =>
    b.setAttribute("aria-selected", String(k === i)));
  const active = $("vignettes").children[i];
  if (active) active.scrollIntoView({ block: "nearest", inline: "nearest" });
}

const CAS_PRECHARGES = 3;   // pour continuer quelques cas sans réseau

function prechargerSuivant(courant) {
  etat.cas
    .filter((c) => c !== courant && !etat.reponses[c.id])
    .slice(0, CAS_PRECHARGES)
    .forEach((cas) => cas.vues.forEach((v) => { new Image().src = urlLot(v.fichier, cas); }));
}

// Temps passé sur le cas, sans compter les moments où l'appli est en fond
document.addEventListener("visibilitychange", () => {
  const c = etat.courant;
  if (!c) return;
  if (document.hidden) {
    if (c.debut !== null) c.cumul += performance.now() - c.debut;
    c.debut = null;
  } else if (c.debut === null) {
    c.debut = performance.now();
  }
});

function dureeCourante() {
  const c = etat.courant;
  return Math.round(c.cumul + (c.debut !== null ? performance.now() - c.debut : 0));
}

// ------------------------------------------------------------
// Décision
// ------------------------------------------------------------

function sortieVers(decision, dx = 0, dy = 0) {
  const w = window.innerWidth, h = window.innerHeight;
  if (decision === "conforme") return `translate(${w * 1.5}px, ${dy}px) rotate(30deg)`;
  if (decision === "non_conforme") return `translate(${-w * 1.5}px, ${dy}px) rotate(-30deg)`;
  return `translate(${dx}px, ${-h * 1.2}px)`;
}

async function decider(decision, geste, dx = 0, dy = 0) {
  if (etat.occupe || etat.enAttente || !etat.courant) return;
  etat.occupe = true;
  const c = etat.courant;
  const carte = $("carte");
  const ref = nouvelId();

  // Gardée sur le téléphone puis envoyée, avec ou sans réseau
  const enregistrement = Boite.ajouter({
    type: "creer",
    ref,
    corps: {
      cas_id: c.cas.id,
      lot: etat.lot && etat.lot.numero,
      client_id: ref,
      horodatage_client: Date.now(),
      decision,
      duree_ms: dureeCourante(),
      vues_vues: [...c.vuesVues],
      zooms: c.zooms,
      vues_3d: c.vues3d,
      geste,
    },
  });

  const tampon = carte.querySelector(TAMPONS[decision]);
  if (tampon) tampon.style.opacity = 1;

  if (decision === "conforme") {
    await Promise.all([enregistrement, faireSortirCarte(decision, dx, dy)]);
    etat.reponses[c.cas.id] = { ref, decision };
    etat.derniere = { ref, cas: c.cas, decision, dx, dy };
    etat.occupe = false;
    afficherSuivant();
    afficherToast("Conforme enregistré", { annuler: true, remarque: true });
    return;
  }

  // Non conforme / impossible : le cas reste affiché, tamponné, pendant la
  // saisie des motifs. Il ne part qu'une fois la feuille validée.
  carte.classList.remove("entree");
  carte.classList.add("retour");
  carte.style.transform = "";
  await enregistrement;
  etat.reponses[c.cas.id] = { ref, decision };
  etat.derniere = { ref, cas: c.cas, decision, dx, dy };
  etat.enAttente = { cas: c.cas, decision, dx, dy };
  etat.occupe = false;
  majProgression();
  ouvrirFeuille(decision);
}

function faireSortirCarte(decision, dx = 0, dy = 0) {
  const carte = $("carte");
  carte.classList.remove("retour", "entree");
  carte.classList.add("sortie");
  carte.style.transform = sortieVers(decision, dx, dy);
  carte.style.opacity = "0";
  return new Promise((ok) => setTimeout(ok, 280));
}

// Annulation alors que le cas est encore à l'écran : il reprend sa place
function remettreCarte() {
  const carte = $("carte");
  carte.classList.remove("sortie", "entree");
  carte.classList.add("retour");
  carte.style.transform = "";
  carte.style.opacity = "";
  document.querySelectorAll(".tampon").forEach((t) => (t.style.opacity = 0));
}

async function annulerDerniere() {
  const d = etat.derniere;
  if (!d || etat.occupe) return;
  etat.occupe = true;
  fermerToast();
  abandonnerMicro();
  fermerFeuille();
  // Pas encore envoyée : il suffit de la retirer de la boîte. Sinon, on
  // envoie l'annulation (elle-même mise en file si besoin).
  const retirees = await Boite.retirer((op) => op.ref === d.ref);
  if (!retirees.some((op) => op.type === "creer")) {
    await Boite.ajouter({ type: "annuler", ref: d.ref });
  }
  delete etat.reponses[d.cas.id];
  etat.derniere = null;
  etat.occupe = false;
  if (etat.enAttente && etat.enAttente.cas === d.cas) {
    etat.enAttente = null;
    majProgression();
    remettreCarte();
    return;
  }
  etat.prioritaire = d.cas.id;
  afficherSuivant(sortieVers(d.decision, d.dx, d.dy));
}

// ------------------------------------------------------------
// Gestes sur la carte
// ------------------------------------------------------------

function installerGestes() {
  const carte = $("carte");
  let depart = null;

  const directionDe = (dx, dy) =>
    -dy > Math.abs(dx) && -dy > 10 ? "impossible" : dx >= 0 ? "conforme" : "non_conforme";

  const avancement = (dir, dx, dy) => {
    const r = carte.getBoundingClientRect();
    return dir === "impossible" ? -dy / (r.height * 0.22) : Math.abs(dx) / (r.width * 0.3);
  };

  carte.addEventListener("pointerdown", (e) => {
    if (etat.occupe || !$("feuille").hidden || e.button > 0) return;
    if (e.target.closest(".vignettes, .btn-zoom, .btn-3d")) return;
    depart = {
      x: e.clientX, y: e.clientY, t: performance.now(), id: e.pointerId,
      // Mémorisé ici : avec la capture du pointeur, le relâchement est
      // attribué à la carte entière
      surImage: Boolean(e.target.closest(".image-zone")),
    };
    carte.setPointerCapture(e.pointerId);
    carte.classList.remove("retour", "entree");
  });

  carte.addEventListener("pointermove", (e) => {
    if (!depart || e.pointerId !== depart.id) return;
    const dx = e.clientX - depart.x, dy = e.clientY - depart.y;
    carte.style.transform = `translate(${dx}px, ${dy}px) rotate(${dx / 22}deg)`;
    const dir = directionDe(dx, dy);
    const a = Math.max(0, Math.min(1, avancement(dir, dx, dy)));
    for (const [d, sel] of Object.entries(TAMPONS)) {
      carte.querySelector(sel).style.opacity = d === dir ? a : 0;
    }
  });

  const fin = (e, annule) => {
    if (!depart || e.pointerId !== depart.id) return;
    const dx = e.clientX - depart.x, dy = e.clientY - depart.y;
    const duree = performance.now() - depart.t;
    const surImage = depart.surImage;
    depart = null;
    const distance = Math.hypot(dx, dy);

    if (!annule && distance < 8 && duree < 350 && surImage) {
      carte.style.transform = "";
      ouvrirZoom();
      return;
    }
    const dir = directionDe(dx, dy);
    const a = avancement(dir, dx, dy);
    const vitesse = distance / Math.max(duree, 1);
    if (!annule && (a >= 1 || (vitesse > 0.6 && a > 0.35))) {
      decider(dir, "swipe", dx, dy);
    } else {
      carte.classList.add("retour");
      carte.style.transform = "";
      document.querySelectorAll(".tampon").forEach((t) => (t.style.opacity = 0));
    }
  };
  carte.addEventListener("pointerup", (e) => fin(e, false));
  carte.addEventListener("pointercancel", (e) => fin(e, true));
}

function installerBoutons() {
  document.querySelectorAll(".action").forEach((b) =>
    b.addEventListener("click", () => decider(b.dataset.decision, "bouton")));
  $("btn-zoom").addEventListener("click", ouvrirZoom);
  $("btn-3d").addEventListener("click", ouvrir3D);
  $("btn-aide").addEventListener("click", ouvrirAide);
  $("aide-ok").addEventListener("click", fermerAide);
  $("toast-annuler").addEventListener("click", annulerDerniere);
  $("toast-remarque").addEventListener("click", () => {
    fermerToast();
    ouvrirFeuille("conforme");
  });
  $("feuille-ok").addEventListener("click", () => enregistrerFeuille(true));
  $("feuille-passer").addEventListener("click", () => enregistrerFeuille(false));
  $("feuille-fond").addEventListener("click", () => enregistrerFeuille(false));
  $("feuille-annuler").addEventListener("click", annulerDerniere);
  $("zoom-fermer").addEventListener("click", fermerZoom);
  $("micro").addEventListener("click", basculerMicro);
  $("micro-suppr").addEventListener("click", supprimerAudio);

  // Clavier (ordinateur)
  document.addEventListener("keydown", (e) => {
    if (e.target.matches("textarea, input")) return;
    if (e.key === "Escape") {
      if (!$("v3d").hidden) module3D && module3D.fermer3D();
      else if (!$("zoom").hidden) fermerZoom();
      else if (!$("feuille").hidden) enregistrerFeuille(false);
      else if (!$("aide").hidden) fermerAide();
      return;
    }
    if (!$("zoom").hidden || !$("feuille").hidden || !$("aide").hidden
        || !$("v3d").hidden) return;
    const touches = { ArrowRight: "conforme", ArrowLeft: "non_conforme", ArrowUp: "impossible" };
    if (touches[e.key]) {
      e.preventDefault();
      decider(touches[e.key], "bouton");
    }
  });
}

// ------------------------------------------------------------
// Feuille des motifs
// ------------------------------------------------------------

function ouvrirFeuille(decision) {
  const d = etat.derniere;
  if (!d) return;
  const titres = {
    conforme: ["Conforme : une remarque ?", "Facultatif."],
    non_conforme: ["Non conforme : pourquoi ?", "Choisis un ou plusieurs motifs."],
    impossible: ["Impossible à juger : pourquoi ?", "Choisis un ou plusieurs motifs."],
  };
  $("feuille-titre").textContent = titres[decision][0];
  $("feuille-sous-titre").textContent = titres[decision][1];

  const zone = $("motifs");
  zone.replaceChildren();
  for (const m of etat.motifs[decision] || []) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = "motif";
    b.dataset.id = m.id;
    b.textContent = m.libelle;
    b.setAttribute("aria-pressed", "false");
    b.addEventListener("click", () =>
      b.setAttribute("aria-pressed", String(b.getAttribute("aria-pressed") !== "true")));
    zone.append(b);
  }
  zone.hidden = !zone.children.length;
  $("commentaire").value = "";
  reinitDictaphone(d.ref);
  $("feuille-fond").hidden = false;
  $("feuille").hidden = false;
}

function fermerFeuille() {
  $("feuille").hidden = true;
  $("feuille-fond").hidden = true;
}

async function enregistrerFeuille(avecMotifs) {
  const d = etat.derniere;
  if ($("feuille").hidden || !d) return;
  // Un enregistrement en cours est arrêté et envoyé avant de fermer
  if (dicta.enregistre()) {
    $("feuille-ok").disabled = $("feuille-passer").disabled = true;
    await arreterMicro();
    $("feuille-ok").disabled = $("feuille-passer").disabled = false;
  }
  const motifs = [...document.querySelectorAll(".motif[aria-pressed='true']")]
    .map((b) => b.dataset.id);
  const commentaire = $("commentaire").value.trim();
  const attente = etat.enAttente;
  fermerFeuille();
  if (attente) etat.occupe = true;
  const completer = avecMotifs && (motifs.length || commentaire)
    ? Boite.ajouter({ type: "completer", ref: d.ref, corps: { motifs, commentaire } })
    : Promise.resolve();
  if (attente) {
    // Le cas suivant n'arrive qu'une fois les motifs pris en compte
    try {
      await completer;
    } finally {
      await faireSortirCarte(attente.decision, attente.dx, attente.dy);
      etat.enAttente = null;
      etat.occupe = false;
      afficherSuivant();
    }
  } else {
    await completer;
  }
  const libelle = etat.decisions[d.decision] || "Réponse";
  afficherToast(`${libelle} enregistré`, { annuler: true });
}

// ------------------------------------------------------------
// Dictaphone : un commentaire vocal par réponse, envoyé dès l'arrêt
// ------------------------------------------------------------

const DUREE_MAX_AUDIO_MS = 3 * 60 * 1000;

const dicta = {
  rid: null,          // réponse à laquelle l'audio est rattaché (ref)
  recorder: null,
  flux: null,
  morceaux: [],
  debut: 0,
  minuterie: null,
  abandon: false,
  fini: null,         // promesse : arrêt + envoi terminés
  blob: null,
  duree: 0,
  audioId: null,
  url: null,
  enregistre() { return Boolean(this.recorder && this.recorder.state === "recording"); },
};

const dictaphoneDisponible = () =>
  Boolean(navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder);

function typeAudio() {
  // Chrome / Android : WebM Opus ; Safari / iPhone : MP4 (AAC)
  for (const t of ["audio/webm;codecs=opus", "audio/mp4", "audio/webm", "audio/ogg;codecs=opus"]) {
    if (MediaRecorder.isTypeSupported(t)) return t;
  }
  return "";
}

const formatDuree = (ms) => {
  const s = Math.round(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

function etatMicro(texte, erreur = false) {
  $("micro-etat").textContent = texte;
  $("micro-etat").classList.toggle("erreur", erreur);
}

function majBoutonMicro() {
  const actif = dicta.enregistre();
  $("micro").setAttribute("aria-pressed", String(actif));
  $("micro-libelle").textContent = actif ? "Arrêter"
    : dicta.audioId ? "Réenregistrer" : "Commentaire vocal";
}

function reinitDictaphone(rid) {
  abandonnerMicro();
  if (dicta.url) URL.revokeObjectURL(dicta.url);
  Object.assign(dicta, { rid, blob: null, duree: 0, audioId: null, url: null });
  $("dictaphone").hidden = !dictaphoneDisponible();
  $("micro-lecture").hidden = true;
  $("micro-lecture").removeAttribute("src");
  $("micro-suppr").hidden = true;
  etatMicro("");
  majBoutonMicro();
}

async function basculerMicro() {
  if (dicta.enregistre()) await arreterMicro();
  else await demarrerMicro();
}

async function demarrerMicro() {
  if (dicta.audioId) await supprimerAudio();   // réenregistrer remplace
  let flux;
  try {
    flux = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    etatMicro("Micro inaccessible : autorise-le dans les réglages du navigateur.", true);
    return;
  }
  const type = typeAudio();
  const recorder = new MediaRecorder(flux, type ? { mimeType: type } : undefined);
  Object.assign(dicta, { recorder, flux, morceaux: [], abandon: false, debut: performance.now() });
  recorder.addEventListener("dataavailable", (e) => { if (e.data.size) dicta.morceaux.push(e.data); });
  dicta.fini = new Promise((ok) => {
    // L'arrêt peut aussi venir du navigateur (écran verrouillé, appel…)
    recorder.addEventListener("stop", async () => {
      clearInterval(dicta.minuterie);
      flux.getTracks().forEach((t) => t.stop());
      dicta.duree = performance.now() - dicta.debut;
      const blob = new Blob(dicta.morceaux, { type: recorder.mimeType || type || "audio/webm" });
      dicta.recorder = null;
      majBoutonMicro();
      if (!dicta.abandon && blob.size) {
        dicta.blob = blob;
        dicta.url = URL.createObjectURL(blob);
        $("micro-lecture").src = dicta.url;
        $("micro-lecture").hidden = false;
        await envoyerAudio();
      }
      ok();
    }, { once: true });
  });
  recorder.start(1000);
  majBoutonMicro();
  etatMicro("● 0:00");
  dicta.minuterie = setInterval(() => {
    const ms = performance.now() - dicta.debut;
    etatMicro(`● ${formatDuree(ms)}`);
    if (ms >= DUREE_MAX_AUDIO_MS) arreterMicro();
  }, 250);
}

async function arreterMicro() {
  if (dicta.enregistre()) dicta.recorder.stop();
  if (dicta.fini) await dicta.fini;
}

function abandonnerMicro() {
  if (dicta.enregistre()) {
    dicta.abandon = true;
    dicta.recorder.stop();
  }
}

async function envoyerAudio() {
  if (!dicta.blob || !dicta.rid) return;
  const aid = nouvelId();
  await Boite.ajouter({
    type: "audio", ref: dicta.rid, aid, blob: dicta.blob, duree: dicta.duree,
  });
  dicta.audioId = aid;
  etatMicro(`Enregistré (${formatDuree(dicta.duree)})`);
  $("micro-suppr").hidden = false;
  majBoutonMicro();
}

async function supprimerAudio() {
  const aid = dicta.audioId;
  dicta.audioId = null;
  if (aid) {
    // Pas encore envoyé : retiré de la boîte ; sinon suppression envoyée
    const retires = await Boite.retirer((op) => op.type === "audio" && op.aid === aid);
    if (!retires.length) await Boite.ajouter({ type: "suppr_audio", aid });
  }
  if (dicta.url) URL.revokeObjectURL(dicta.url);
  Object.assign(dicta, { blob: null, url: null, duree: 0 });
  $("micro-lecture").hidden = true;
  $("micro-lecture").removeAttribute("src");
  $("micro-suppr").hidden = true;
  etatMicro("");
  majBoutonMicro();
}

// ------------------------------------------------------------
// Envois en attente
// ------------------------------------------------------------

function majEnvoi(n) {
  const e = $("envoi");
  const horsLigne = navigator.onLine === false;
  e.hidden = !n && !horsLigne;
  e.classList.toggle("hors-ligne", horsLigne);
  const attente = n === 1 ? "1 réponse en attente d'envoi" : `${n} réponses en attente d'envoi`;
  // Pastille courte dans la barre, phrase complète dans l'infobulle
  e.textContent = horsLigne ? (n ? `Hors ligne · ${n} en attente` : "Hors ligne")
    : `⟳ ${n} en attente`;
  e.title = horsLigne ? `Hors ligne. ${n ? attente : ""}` : attente;
  const fin = $("fin-envoi");
  if (fin) {
    fin.textContent = n
      ? `${attente} : garde la page ouverte, ou reviens plus tard avec du réseau.`
      : "Toutes tes réponses sont envoyées.";
  }
}

function echecEnvoi(op) {
  // Refus définitif du serveur (ex. cas retiré du lot entre-temps)
  if (op.type === "creer") {
    const cas = op.corps.cas_id;
    if (etat.reponses[cas] && etat.reponses[cas].ref === op.ref) delete etat.reponses[cas];
    majProgression();
  }
  afficherToast("Une réponse a été refusée par le serveur et n'est pas enregistrée.",
    { erreur: true });
}

// ------------------------------------------------------------
// Toast
// ------------------------------------------------------------

let minuterieToast = null;

function afficherToast(texte, { annuler = false, remarque = false, erreur = false } = {}) {
  clearTimeout(minuterieToast);
  const t = $("toast");
  $("toast-texte").textContent = texte;
  $("toast-annuler").hidden = !annuler;
  $("toast-remarque").hidden = !remarque;
  t.classList.toggle("erreur", erreur);
  t.hidden = false;
  minuterieToast = setTimeout(fermerToast, erreur ? 5000 : 6000);
}

function fermerToast() {
  clearTimeout(minuterieToast);
  $("toast").hidden = true;
}

// ------------------------------------------------------------
// Messages (fin, lot vide, erreur)
// ------------------------------------------------------------

function afficherMessage(titre, texte, contenu) {
  $("carte").hidden = true;
  $("fantome").hidden = true;
  $("actions").hidden = true;
  const m = $("message");
  m.replaceChildren();
  const h = document.createElement("h1");
  h.textContent = titre;
  const p = document.createElement("p");
  p.textContent = texte;
  m.append(h, p);
  if (contenu) m.append(contenu);
  m.hidden = false;
  etat.courant = null;
}

function afficherFin() {
  const n = { conforme: 0, non_conforme: 0, impossible: 0 };
  for (const r of Object.values(etat.reponses)) {
    if (r.decision in n) n[r.decision] += 1;
  }
  const bilan = document.createElement("div");
  bilan.className = "bilan";
  for (const [d, classe] of [["conforme", "conforme"], ["non_conforme", "non-conforme"],
    ["impossible", "impossible"]]) {
    const div = document.createElement("div");
    div.className = classe;
    const b = document.createElement("b");
    b.textContent = n[d];
    div.append(b, document.createTextNode(etat.decisions[d]));
    bilan.append(div);
  }
  const envoi = document.createElement("p");
  envoi.id = "fin-envoi";
  const zone = document.createElement("div");
  zone.className = "fin-zone";
  zone.append(bilan, envoi);
  afficherMessage("C'est terminé, merci !",
    `Tu as validé les ${etat.cas.length} cas.`, zone);
  majEnvoi(Boite.reponsesEnAttente());
}

// ------------------------------------------------------------
// Vue agrandie : pincer pour zoomer, glisser pour déplacer,
// double appui pour zoomer ou revenir
// ------------------------------------------------------------

const zoom = { s: 1, tx: 0, ty: 0, ajuste: 1, pointeurs: new Map(), geste: null, dernierAppui: 0 };

function ouvrirZoom() {
  const c = etat.courant;
  if (!c) return;
  c.zooms += 1;
  const vue = c.cas.vues[c.vue];
  const img = $("zoom-img");
  $("zoom-titre").textContent = vue.description;
  $("zoom").hidden = false;
  img.onload = ajusterZoom;
  img.src = urlLot(vue.fichier, c.cas);
  if (img.complete && img.naturalWidth) ajusterZoom();
}

function ajusterZoom() {
  const img = $("zoom-img");
  const W = window.innerWidth, H = window.innerHeight;
  zoom.ajuste = Math.min(W / img.naturalWidth, H / img.naturalHeight);
  zoom.s = zoom.ajuste;
  zoom.tx = (W - img.naturalWidth * zoom.s) / 2;
  zoom.ty = (H - img.naturalHeight * zoom.s) / 2;
  appliquerZoom();
}

function appliquerZoom() {
  $("zoom-img").style.transform = `translate(${zoom.tx}px, ${zoom.ty}px) scale(${zoom.s})`;
}

function zoomerAutour(px, py, nouvelle) {
  nouvelle = Math.max(zoom.ajuste, Math.min(zoom.ajuste * 8, nouvelle));
  zoom.tx = px - (px - zoom.tx) * (nouvelle / zoom.s);
  zoom.ty = py - (py - zoom.ty) * (nouvelle / zoom.s);
  zoom.s = nouvelle;
}

function fermerZoom() {
  $("zoom").hidden = true;
  zoom.pointeurs.clear();
}

(function installerZoom() {
  const z = $("zoom");
  const milieu = () => {
    const [a, b] = [...zoom.pointeurs.values()];
    return { x: (a.x + b.x) / 2, y: (a.y + b.y) / 2, d: Math.hypot(a.x - b.x, a.y - b.y) };
  };

  z.addEventListener("pointerdown", (e) => {
    if (e.target.closest(".zoom-barre")) return;
    z.setPointerCapture(e.pointerId);
    zoom.pointeurs.set(e.pointerId, { x: e.clientX, y: e.clientY });
    if (zoom.pointeurs.size === 2) {
      const m = milieu();
      zoom.geste = { ...m, s: zoom.s, tx: zoom.tx, ty: zoom.ty };
    } else if (zoom.pointeurs.size === 1) {
      const maintenant = performance.now();
      if (maintenant - zoom.dernierAppui < 300) {
        // Double appui
        if (zoom.s > zoom.ajuste * 1.05) ajusterZoom();
        else { zoomerAutour(e.clientX, e.clientY, zoom.ajuste * 2.5); appliquerZoom(); }
        zoom.dernierAppui = 0;
      } else {
        zoom.dernierAppui = maintenant;
      }
      zoom.geste = null;
    }
  });

  z.addEventListener("pointermove", (e) => {
    const p = zoom.pointeurs.get(e.pointerId);
    if (!p) return;
    const ancien = { ...p };
    p.x = e.clientX;
    p.y = e.clientY;
    if (zoom.pointeurs.size === 2 && zoom.geste) {
      const m = milieu();
      const g = zoom.geste;
      zoom.s = g.s; zoom.tx = g.tx; zoom.ty = g.ty;
      zoomerAutour(g.x, g.y, g.s * (m.d / g.d));
      zoom.tx += m.x - g.x;
      zoom.ty += m.y - g.y;
      appliquerZoom();
    } else if (zoom.pointeurs.size === 1 && zoom.s > zoom.ajuste * 1.01) {
      zoom.tx += p.x - ancien.x;
      zoom.ty += p.y - ancien.y;
      appliquerZoom();
    }
  });

  const relacher = (e) => {
    zoom.pointeurs.delete(e.pointerId);
    if (zoom.pointeurs.size < 2) zoom.geste = null;
    if (zoom.s <= zoom.ajuste * 1.01 && zoom.pointeurs.size === 0) ajusterZoom();
  };
  z.addEventListener("pointerup", relacher);
  z.addEventListener("pointercancel", relacher);

  // Molette (ordinateur)
  z.addEventListener("wheel", (e) => {
    e.preventDefault();
    zoomerAutour(e.clientX, e.clientY, zoom.s * (e.deltaY < 0 ? 1.15 : 1 / 1.15));
    appliquerZoom();
  }, { passive: false });

  window.addEventListener("resize", () => { if (!z.hidden) ajusterZoom(); });
})();

// ------------------------------------------------------------
// Vue 3D : module chargé à la première ouverture
// ------------------------------------------------------------

let module3D = null;

async function ouvrir3D() {
  const c = etat.courant;
  if (!c || etat.occupe) return;
  c.vues3d += 1;
  try {
    module3D = module3D || await import("/static/viewer3d.js");
  } catch (e) {
    afficherToast("Impossible de charger la 3D. Vérifie ta connexion.", { erreur: true });
    return;
  }
  // Le cas peut avoir changé pendant le chargement
  if (etat.courant !== c) return;
  module3D.ouvrir3D(c.cas, {
    urlLot,
    titre: `${$("cas-nom").textContent} · 3D`,
    onDecision: (decision) => decider(decision, "3d"),
  });
}

// ------------------------------------------------------------
// Aide
// ------------------------------------------------------------

function ouvrirAide() { $("aide").hidden = false; }

function fermerAide() {
  $("aide").hidden = true;
  ecrireStockage("aide-vue", "1");
}

// Mémoire locale : simple confort, la page fonctionne sans
function lireStockage(cle) {
  try { return localStorage.getItem(cle); } catch (e) { return null; }
}
function ecrireStockage(cle, valeur) {
  try { localStorage.setItem(cle, valeur); } catch (e) { /* ignoré */ }
}

demarrer();
