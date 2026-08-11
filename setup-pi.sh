#!/usr/bin/env bash
# Kjøres PÅ Raspberry Pi-en (over SSH), ikke på utviklingsmaskinen.
# Bootstrapper Docker + starter HA Core-containeren. Tickets 0.1-0.2.
set -euo pipefail

echo "==> Installerer Docker"
if ! command -v docker &> /dev/null; then
  curl -fsSL https://get.docker.com -o get-docker.sh
  sudo sh get-docker.sh
  sudo usermod -aG docker "$USER"
  echo "Docker installert. Du må logge ut/inn (eller kjøre 'newgrp docker') før neste steg."
fi

echo "==> Installerer docker compose-plugin om nødvendig"
sudo apt-get update -y
sudo apt-get install -y docker-compose-plugin

echo "==> Oppretter config-mappe"
mkdir -p ./config

echo "==> Starter Home Assistant Core-container"
docker compose up -d

echo "==> Ferdig. HA blir tilgjengelig på http://$(hostname -I | awk '{print $1}'):8123 om ca 30-60 sekunder."
echo "    Sjekk status med: docker compose logs -f homeassistant"
