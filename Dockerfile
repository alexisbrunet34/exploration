# Image du contrôle de scan : Python + rendu 3D hors écran (OSMesa)
# bookworm : fournit libosmesa6 (rendu hors écran sans carte graphique)
FROM python:3.13-slim-bookworm

# Bibliothèques nécessaires à VTK (pyvista) pour rendre sans écran
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        libosmesa6 libgl1 libxrender1 libgomp1 \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp

WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
COPY serveur/requirements.txt serveur/requirements.txt
RUN pip install -r requirements-dev.txt

COPY controle_scan_jev.py analyse_accord.py ./
# Le paquet serveur sert aux tests de l'analyse (archive de sauvegarde)
COPY serveur ./serveur
COPY tests ./tests

# Dossier de travail : les chemins par défaut du script (./cas_patient,
# ./renders_test) y pointent ; docker compose y monte les dossiers du PC
WORKDIR /travail
ENTRYPOINT ["python", "/app/controle_scan_jev.py"]
CMD ["--lot"]
