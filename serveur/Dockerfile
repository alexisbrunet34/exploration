# Serveur de la page de validation (léger : pas de rendu 3D ici)
FROM python:3.13-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOME=/tmp \
    VALIDATION_DONNEES=/donnees \
    VALIDATION_LOT=/lot

WORKDIR /app
COPY serveur/requirements.txt serveur/requirements-dev.txt serveur/
RUN pip install -r serveur/requirements.txt
COPY serveur serveur
# Analyse de l'accord, lancée par le serveur à la fin d'un lot
COPY analyse_accord.py ./

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/sante')"
ENTRYPOINT ["python", "-m", "serveur"]
CMD ["demarrer"]

# Image de test : docker compose --profile dev run --rm tests-serveur
FROM base AS dev
RUN pip install -r serveur/requirements-dev.txt
ENTRYPOINT ["python", "-m", "pytest", "-q", "-p", "no:cacheprovider"]
CMD ["serveur/tests"]
