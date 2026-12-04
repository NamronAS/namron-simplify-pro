FROM python:3.12-slim

WORKDIR /app

# iproute2 (`ip`) og network-manager (`nmcli`) - brukt av app/network.py for å lese
# Ethernet-/WiFi-status og skanne/koble til WiFi-nett på vertens nettverksnavnerom
# (containeren kjører med `network_mode: host`, se docker-compose.yml). Uten disse degraderer
# /systems/{id}/network-endepunktene stille til "unknown"/tomme resultater i stedet for å feile.
RUN apt-get update && apt-get install -y --no-install-recommends \
    iproute2 \
    network-manager \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# 8000 = HTTP, 8443 = lokal HTTPS (selvsignert, pinnet via claim-QR) - se app/serve.py.
EXPOSE 8000 8443
CMD ["python", "-m", "app.serve"]
