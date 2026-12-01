"use strict";

// Administration : envoi d'un lot (archive export/lot.zip) avec progression.
// Le corps de la requête est l'archive elle-même (pas de formulaire
// multipart) : elle est écrite sur le disque du serveur au fil de l'envoi.

(function () {
  const form = document.getElementById("envoi");
  if (!form) return;
  const $ = (id) => document.getElementById(id);
  const message = $("envoi-message");
  const barre = $("progression");
  const bouton = $("envoyer");

  function afficher(texte, erreur = false) {
    message.textContent = texte;
    message.className = erreur ? "erreur" : "";
  }

  form.addEventListener("submit", (e) => {
    e.preventDefault();
    const fichier = $("archive").files[0];
    if (!fichier) return afficher("Choisis l'archive lot.zip.", true);
    if (!/\.zip$/i.test(fichier.name)) return afficher("L'archive doit être un fichier .zip.", true);
    const remplacer = $("remplacer");
    if (form.dataset.entame === "1" && !(remplacer && remplacer.checked)) {
      return afficher("Un lot est en cours : coche la case pour l'abandonner.", true);
    }
    const params = new URLSearchParams({
      palier: $("palier").value,
      remplacer: remplacer && remplacer.checked ? "1" : "0",
    });

    const xhr = new XMLHttpRequest();
    xhr.open("POST", `/admin/lots?${params}`);
    xhr.setRequestHeader("Content-Type", "application/zip");
    xhr.upload.addEventListener("progress", (ev) => {
      if (!ev.lengthComputable) return;
      const pc = Math.round((100 * ev.loaded) / ev.total);
      barre.value = pc;
      afficher(pc < 100 ? `Envoi : ${pc} %` : "Vérification de l'archive…");
    });
    xhr.addEventListener("load", () => {
      bouton.disabled = false;
      barre.hidden = true;
      let r = {};
      try { r = JSON.parse(xhr.responseText); } catch (_) { /* réponse non JSON */ }
      if (xhr.status === 200) {
        const avert = (r.avertissements || []).length
          ? ` Attention : ${r.avertissements.join(" ; ")}.` : "";
        afficher(`Lot n° ${r.numero} en ligne : ${r.nb_cas} cas.${avert}`);
        setTimeout(() => location.reload(), avert ? 4000 : 1500);
      } else if (xhr.status === 401) {
        location.href = "/connexion?suite=/admin";
      } else {
        afficher(`Lot refusé : ${r.erreur || `erreur ${xhr.status}`}.`, true);
      }
    });
    xhr.addEventListener("error", () => {
      bouton.disabled = false;
      barre.hidden = true;
      afficher("Envoi interrompu (réseau). Aucun lot n'a été créé : recommence.", true);
    });

    bouton.disabled = true;
    barre.value = 0;
    barre.hidden = false;
    afficher("Envoi : 0 %");
    xhr.send(fichier);
  });
})();
