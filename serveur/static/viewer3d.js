// ============================================================
// Viewer 3D d'un cas : fichiers Draco exportés par le script, dans leur
// repère commun. Un doigt pour tourner, deux pour zoomer et déplacer.
// Chargé seulement à la première ouverture de la 3D.
// ============================================================

import {
  AmbientLight,
  Box3,
  Color,
  DirectionalLight,
  DoubleSide,
  HemisphereLight,
  Mesh,
  MeshPhongMaterial,
  PerspectiveCamera,
  Scene,
  SRGBColorSpace,
  Vector3,
  WebGLRenderer,
  OrbitControls,
  DRACOLoader,
} from "./vendor/three/three-viewer.min.js";

const $ = (id) => document.getElementById(id);

const ETATS_CALQUE = ["visible", "transparent", "masque"];

// Là où deux fichiers se superposent (scanbody repris sur l'arcade), le
// plus prioritaire est dessiné devant, sans moiré
const PRIORITE = { scanbody: 3, preop: 2, travail: 1, antagoniste: 0 };

// État des fichiers à l'ouverture : le pré-opératoire recouvre l'arcade,
// il ne s'affiche qu'à la demande
const ETAT_INITIAL = { preop: "masque" };
const LIBELLES_ETAT = { visible: "visible", transparent: "transparent", masque: "masqué" };

let ctx = null;          // moteur 3D, créé une seule fois
let ouvert = false;
let aRendre = true;
let casCharge = null;    // { id, meshes } du dernier cas chargé
let rappels = {};
let presetCourant = "occlusale";

// ------------------------------------------------------------
// Moteur
// ------------------------------------------------------------

function creerMoteur() {
  const canvas = $("v3d-canvas");
  const renderer = new WebGLRenderer({ canvas, antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.outputColorSpace = SRGBColorSpace;

  const scene = new Scene();
  const sombre = window.matchMedia("(prefers-color-scheme: dark)").matches;
  scene.background = new Color(sombre ? "#1b1f26" : "#e9ecf1");

  const camera = new PerspectiveCamera(35, 1, 0.5, 3000);
  scene.add(camera);

  // Lumière portée par la caméra : l'éclairage suit le regard
  scene.add(new HemisphereLight(0xffffff, 0x8a8f99, 0.9));
  scene.add(new AmbientLight(0xffffff, 0.15));
  const lampe = new DirectionalLight(0xffffff, 2.2);
  camera.add(lampe);
  camera.add(lampe.target);
  lampe.target.position.set(0, 0, -1);

  const loader = new DRACOLoader();
  loader.setDecoderPath("/static/vendor/three/draco/");

  ctx = { renderer, scene, camera, lampe, loader, controls: null, lumiere: "face" };
  regleLumiere("face");

  window.addEventListener("resize", () => { if (ouvert) redimensionner(); });
}

function redimensionner() {
  const canvas = $("v3d-canvas");
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (!w || !h) return;
  ctx.renderer.setSize(w, h, false);
  ctx.camera.aspect = w / h;
  ctx.camera.updateProjectionMatrix();
  aRendre = true;
}

function boucle() {
  if (!ouvert) return;
  const bouge = ctx.controls ? ctx.controls.update() : false;
  if (bouge || aRendre) {
    ctx.renderer.render(ctx.scene, ctx.camera);
    aRendre = false;
  }
  requestAnimationFrame(boucle);
}

// ------------------------------------------------------------
// Chargement d'un cas
// ------------------------------------------------------------

async function chargerCas(cas, urlLot) {
  if (casCharge && casCharge.id === cas.id) return casCharge.meshes;

  // Libère le cas précédent (mémoire du téléphone)
  if (casCharge) {
    for (const m of casCharge.meshes) {
      ctx.scene.remove(m);
      m.geometry.dispose();
      m.material.dispose();
    }
    casCharge = null;
  }

  const meshes = await Promise.all(cas.modeles.map(async (modele) => {
    const geometrie = await ctx.loader.loadAsync(urlLot(modele.fichier, cas));
    geometrie.computeVertexNormals();
    const decalage = -(PRIORITE[modele.role] || 0);
    const materiau = new MeshPhongMaterial({
      color: new Color(modele.couleur),
      side: DoubleSide,        // recto et verso de même couleur
      shininess: 35,
      specular: 0x2a2a2a,
      polygonOffset: decalage !== 0,
      polygonOffsetFactor: decalage,
      polygonOffsetUnits: decalage,
    });
    const mesh = new Mesh(geometrie, materiau);
    mesh.userData = { modele, etat: "visible" };
    return mesh;
  }));
  meshes.forEach((m) => ctx.scene.add(m));
  casCharge = { id: cas.id, meshes };
  return meshes;
}

// ------------------------------------------------------------
// Vues prédéfinies
// ------------------------------------------------------------

const vec = (a) => new Vector3(a[0], a[1], a[2]);

function distancePourVoir(taille) {
  const cam = ctx.camera;
  const vfov = (cam.fov * Math.PI) / 180;
  const hfov = 2 * Math.atan(Math.tan(vfov / 2) * cam.aspect);
  return (taille / 2 / Math.tan(Math.min(vfov, hfov) / 2)) * 1.15;
}

function placerCamera(cible, direction, haut, distance) {
  const cam = ctx.camera;
  if (ctx.controls) ctx.controls.dispose();
  cam.up.copy(haut).normalize();
  cam.position.copy(cible).addScaledVector(direction.clone().normalize(), distance);
  cam.lookAt(cible);
  // Les contrôles se créent après le réglage de « haut » : ils tournent
  // autour de cet axe
  const c = new OrbitControls(cam, ctx.renderer.domElement);
  c.target.copy(cible);
  c.enableDamping = true;
  c.dampingFactor = 0.12;
  c.rotateSpeed = 0.9;
  c.screenSpacePanning = true;
  c.minDistance = 2;
  c.maxDistance = distance * 5;
  c.addEventListener("change", () => { aRendre = true; });
  c.update();
  ctx.controls = c;
  aRendre = true;
}

function vuePredefinie(nom, cas) {
  const r = cas.repere;
  const occ = vec(r.occlusal), lng = vec(r.longitudinal), trans = vec(r.transversal);
  // Comme les vues 2D : l'antagoniste cache les faces occlusales en vue
  // occlusale et sur le site, il sert aux vues latérales (occlusion)
  const antagoniste = casCharge.meshes.find((m) => m.userData.modele.role === "antagoniste");
  if (antagoniste) {
    changerEtat(antagoniste, nom === "cote_a" || nom === "cote_b" ? "visible" : "masque");
  }
  const visibles = casCharge.meshes.filter((m) => m.userData.etat !== "masque");
  const boite = new Box3();
  (visibles.length ? visibles : casCharge.meshes).forEach((m) => boite.expandByObject(m));
  const centre = boite.getCenter(new Vector3());
  const taille = boite.getSize(new Vector3()).length();
  // Vues latérales : l'arcade du haut en haut de l'écran
  const hautLateral = cas.arcade_de_travail === "mandibule" ? occ : occ.clone().negate();

  presetCourant = nom;
  if (nom === "occlusale") {
    placerCamera(centre, occ, lng, distancePourVoir(taille * 0.8));
  } else if (nom === "cote_a") {
    placerCamera(centre, trans, hautLateral, distancePourVoir(taille * 0.8));
  } else if (nom === "cote_b") {
    placerCamera(centre, trans.clone().negate(), hautLateral, distancePourVoir(taille * 0.8));
  } else if (nom === "site" && cas.site_implantaire) {
    const s = cas.site_implantaire;
    const oblique = occ.clone().add(trans).addScaledVector(lng, 0.5);
    placerCamera(vec(s.centre), oblique, occ, distancePourVoir(s.rayon_mm * 2.4));
  }
  majBoutonsVues();
}

function majBoutonsVues() {
  document.querySelectorAll("#v3d-vues [data-vue]").forEach((b) =>
    b.setAttribute("aria-pressed", String(b.dataset.vue === presetCourant)));
}

// ------------------------------------------------------------
// Calques et lumière
// ------------------------------------------------------------

function appliquerEtat(mesh) {
  const etat = mesh.userData.etat;
  mesh.visible = etat !== "masque";
  mesh.material.transparent = etat === "transparent";
  mesh.material.opacity = etat === "transparent" ? 0.35 : 1;
  mesh.material.depthWrite = etat !== "transparent";
  mesh.renderOrder = etat === "transparent" ? 1 : 0;
  mesh.material.needsUpdate = true;
  aRendre = true;
}

function changerEtat(mesh, etat) {
  mesh.userData.etat = etat;
  appliquerEtat(mesh);
  if (mesh.userData.majPuce) mesh.userData.majPuce();
}

function construireCalques(meshes) {
  const zone = $("v3d-calques");
  zone.replaceChildren();
  for (const mesh of meshes) {
    const { modele } = mesh.userData;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "calque";
    const pastille = document.createElement("span");
    pastille.className = "pastille";
    pastille.style.background = modele.couleur;
    const texte = document.createElement("span");
    texte.textContent = modele.libelle;
    b.append(pastille, texte);
    const maj = () => {
      b.dataset.etat = mesh.userData.etat;
      b.title = `${modele.libelle} : ${LIBELLES_ETAT[mesh.userData.etat]}`;
      b.setAttribute("aria-label", b.title);
    };
    b.addEventListener("click", () => {
      const i = ETATS_CALQUE.indexOf(mesh.userData.etat);
      changerEtat(mesh, ETATS_CALQUE[(i + 1) % ETATS_CALQUE.length]);
    });
    mesh.userData.majPuce = maj;
    maj();
    zone.append(b);
  }
}

function regleLumiere(mode) {
  ctx.lumiere = mode;
  // Rasante : lumière venant du côté, qui creuse les petits défauts
  if (mode === "rasante") ctx.lampe.position.set(1, 0.35, 0.2);
  else ctx.lampe.position.set(0.15, 0.25, 1);
  const b = $("v3d-lumiere");
  if (b) {
    b.setAttribute("aria-pressed", String(mode === "rasante"));
    b.querySelector("span").textContent = mode === "rasante" ? "Lumière rasante" : "Lumière de face";
  }
  aRendre = true;
}

// ------------------------------------------------------------
// Ouverture / fermeture
// ------------------------------------------------------------

let installe = false;

function installer() {
  if (installe) return;
  installe = true;
  $("v3d-fermer").addEventListener("click", fermer3D);
  document.querySelectorAll("#v3d-vues [data-vue]").forEach((b) =>
    b.addEventListener("click", () => rappels.cas && vuePredefinie(b.dataset.vue, rappels.cas)));
  $("v3d-lumiere").addEventListener("click", () =>
    regleLumiere(ctx.lumiere === "face" ? "rasante" : "face"));
  document.querySelectorAll("#v3d [data-decision]").forEach((b) =>
    b.addEventListener("click", () => {
      const decision = b.dataset.decision;
      fermer3D();
      if (rappels.onDecision) rappels.onDecision(decision);
    }));
}

function message(texte) {
  const m = $("v3d-chargement");
  m.textContent = texte;
  m.hidden = !texte;
}

export async function ouvrir3D(cas, { urlLot, titre, onDecision }) {
  installer();
  rappels = { cas, onDecision };
  $("v3d-titre").textContent = titre;
  $("v3d-site").hidden = !cas.site_implantaire;
  $("v3d").hidden = false;
  ouvert = true;
  message("Chargement de la 3D…");

  try {
    if (!ctx) creerMoteur();
  } catch (e) {
    message("La 3D n'est pas disponible sur cet appareil.");
    return;
  }
  redimensionner();
  requestAnimationFrame(boucle);

  let meshes;
  try {
    meshes = await chargerCas(cas, urlLot);
  } catch (e) {
    message("Impossible de charger la 3D. Vérifie ta connexion.");
    return;
  }
  if (!ouvert || rappels.cas !== cas) return;  // fermé ou changé entre-temps
  // Chaque ouverture repart de l'état par défaut
  meshes.forEach((m) => {
    m.userData.etat = ETAT_INITIAL[m.userData.modele.role] || "visible";
    appliquerEtat(m);
  });
  construireCalques(meshes);
  vuePredefinie("occlusale", cas);
  message("");
}

export function fermer3D() {
  ouvert = false;
  $("v3d").hidden = true;
}

export function est3DOuvert() {
  return ouvert;
}
