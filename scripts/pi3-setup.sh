#!/usr/bin/env bash
# Klargjør en Raspberry Pi 3 (minnekort) for Simplify-stacken.
# Kjøres PÅ Pi-en fra repo-roten:  sudo ./scripts/pi3-setup.sh
# Idempotent: trygt å kjøre flere ganger.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="${SUDO_USER:-$(whoami)}"

say() { printf '\n==> %s\n' "$*"; }

if [[ $EUID -ne 0 ]]; then
  echo "Kjør med sudo: sudo $0" >&2
  exit 1
fi

say "Sjekker arkitektur"
ARCH="$(uname -m)"
if [[ "$ARCH" != "aarch64" ]]; then
  echo "FEIL: arkitektur er $ARCH. HA krever 64-bit – installer Raspberry Pi OS Lite (64-bit)." >&2
  exit 1
fi
echo "OK: $ARCH, $(awk '/MemTotal/ {printf "%.0f MB RAM", $2/1024}' /proc/meminfo)"

say "Sjekker Docker"
if ! command -v docker >/dev/null 2>&1; then
  cat >&2 <<'EOF'
Docker er ikke installert. Installer med Dockers offisielle script og kjør dette scriptet igjen:
  curl -fsSL https://get.docker.com -o get-docker.sh
  sudo sh get-docker.sh
EOF
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "FEIL: 'docker compose' (v2-plugin) mangler. Installer docker-compose-plugin." >&2
  exit 1
fi
usermod -aG docker "$RUN_USER" || true
docker --version

say "Pakker: curl, sqlite3"
apt-get update -qq
apt-get install -y -qq curl sqlite3 >/dev/null

say "zram (komprimert swap i RAM) i stedet for swap på minnekort"
if /usr/sbin/swapon --show=NAME --noheadings | grep -q zram; then
  # Raspberry Pi OS trixie+ har zram via rpi-swap/systemd-zram-generator – ikke rør det.
  echo "zram-swap er allerede aktiv (rpi-swap / zram-generator) – beholdes"
else
  apt-get install -y -qq zram-tools >/dev/null
  cat > /etc/default/zramswap <<'EOF'
ALGO=zstd
PERCENT=50
PRIORITY=100
EOF
  systemctl restart zramswap || true
fi
# Slå av swapfil på minnekortet (dphys-swapfile på eldre images, rpi-swap på nyere)
if systemctl list-unit-files | grep -q '^dphys-swapfile'; then
  dphys-swapfile swapoff || true
  systemctl disable --now dphys-swapfile || true
fi
swapon --show || true

say "Minne-cgroups (kreves for minnegrenser og per-container minnemåling i docker stats)"
CMDLINE=/boot/firmware/cmdline.txt
[[ -f "$CMDLINE" ]] || CMDLINE=/boot/cmdline.txt
if grep -q "cgroup_memory=1" "$CMDLINE"; then
  echo "Allerede aktivert i $CMDLINE"
else
  sed -i "1 s/\$/ cgroup_enable=memory cgroup_memory=1/" "$CMDLINE"
  echo "Lagt til i $CMDLINE – KREVER OMSTART (sudo reboot) før stacken startes"
fi

say "journald i RAM (sparer minnekortet)"
mkdir -p /etc/systemd/journald.conf.d
cat > /etc/systemd/journald.conf.d/volatile.conf <<'EOF'
[Journal]
Storage=volatile
RuntimeMaxUse=32M
EOF
systemctl restart systemd-journald

say "Docker loggrotasjon (daemon.json)"
DAEMON=/etc/docker/daemon.json
if [[ -f "$DAEMON" ]] && ! grep -q '"log-opts"' "$DAEMON"; then
  echo "ADVARSEL: $DAEMON finnes allerede uten log-opts – ikke overskrevet. Sjekk manuelt." >&2
elif [[ ! -f "$DAEMON" ]]; then
  cat > "$DAEMON" <<'EOF'
{ "log-driver": "json-file", "log-opts": { "max-size": "10m", "max-file": "2" } }
EOF
  systemctl restart docker
fi

say "Repo-filer: config/, .env"
cd "$REPO_DIR"
mkdir -p config config/mosquitto/data config/mosquitto/log api-gateway/data
touch config/automations.yaml
if [[ ! -f config/configuration.yaml ]]; then
  cp scripts/pi3/ha-configuration.yaml config/configuration.yaml
  echo "Kopierte HA-konfig for Pi 3 til config/configuration.yaml"
else
  echo "config/configuration.yaml finnes – ikke overskrevet"
fi
if [[ ! -f config/mosquitto/mosquitto.conf ]]; then
  cat > config/mosquitto/mosquitto.conf <<'EOF'
listener 1883 127.0.0.1
allow_anonymous true
persistence true
persistence_location /mosquitto/data/
log_dest stdout
EOF
  echo "Laget minimal mosquitto.conf (kun localhost)"
fi
if [[ ! -f .env ]]; then
  cp .env.example .env
  echo "ADVARSEL: .env kopiert fra .env.example – fyll inn hemmeligheter før oppstart!" >&2
fi
chown -R "$RUN_USER":"$RUN_USER" config api-gateway/data .env

say "Ferdig. Neste steg:"
cat <<EOF
  1. Logg ut og inn igjen (docker-gruppe), sjekk .env
  2. docker compose -f docker-compose.yml -f docker-compose.pi3.yml up -d --build
  3. ./scripts/measure.sh          (kjør i tmux/screen, eller med nohup)
EOF
