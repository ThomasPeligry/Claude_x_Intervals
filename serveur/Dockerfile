# Connecteur plan-intervals en mode distant. Construit depuis la racine du dépôt :
#   docker compose -f serveur/docker-compose.yml up -d --build
FROM python:3.13-slim

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home coach

WORKDIR /app
COPY desktop/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY desktop/Xml_to_Strava.py desktop/connecteur_intervals.py desktop/oauth_mot_de_passe.py ./

ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 TZ=Europe/Paris \
    PLAN_DIR="/data/plans entrainement" CONNECTEUR_ETAT=/data/oauth.json

USER coach
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/sante', timeout=4)"
CMD ["python", "connecteur_intervals.py"]
