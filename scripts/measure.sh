#!/usr/bin/env bash
# Ressursmåling for belastningstest (Sprint 0, ticket 0.4 -> 0.9).
# Kjøres på target (Pi 3 / Pi 4) fra repo-roten:
#   ./scripts/measure.sh [intervall_sek=60] [utmappe=measurements/<host>-<tid>]
# Stopp med Ctrl-C. Skriver tre filer:
#   system.csv      – system: minne, swap/zram, CPU, iowait, disk, SD-skriving, temp, OOM, responstid
#   containers.csv  – per container: CPU%, minne, grense, restarts
#   events.log      – docker-hendelser (oom, die, restart, start)
set -uo pipefail

INTERVAL="${1:-60}"
OUT="${2:-measurements/$(hostname)-$(date +%Y%m%d-%H%M)}"
REPO_DIR="$(cd "$(dirname "$0")/.." && pwd)"
HA_DB="$REPO_DIR/config/home-assistant_v2.db"
GW_URL="http://localhost:8000/health"
HA_URL="http://localhost:8123/manifest.json"   # uautentisert, går gjennom HA sin event loop

mkdir -p "$OUT"
SYS="$OUT/system.csv"
CON="$OUT/containers.csv"
EVT="$OUT/events.log"

# Hvilken blokkenhet ligger rot på? (mmcblk0 på minnekort, sda på USB/SSD, nvme0n1 på NVMe)
ROOT_SRC="$(findmnt -no SOURCE /)"
ROOT_DEV="$(lsblk -no PKNAME "$ROOT_SRC" 2>/dev/null | head -1)"
ROOT_DEV="${ROOT_DEV:-$(basename "$ROOT_SRC")}"

{
  echo "# host=$(hostname) arch=$(uname -m) kernel=$(uname -r)"
  echo "# model=$(tr -d '\0' < /proc/device-tree/model 2>/dev/null || echo ukjent)"
  echo "# ram_mb=$(awk '/MemTotal/ {printf "%.0f", $2/1024}' /proc/meminfo) root_dev=$ROOT_DEV interval=${INTERVAL}s"
  echo "# start=$(date -Iseconds)"
  docker image ls --format '# image {{.Repository}}:{{.Tag}} {{.ID}} {{.Size}}' 2>/dev/null
} > "$OUT/meta.txt"

echo "ts,mem_total_mb,mem_avail_mb,mem_used_mb,swap_used_mb,zram_orig_mb,zram_compr_mb,load1,cpu_user_pct,cpu_sys_pct,cpu_iowait_pct,cpu_idle_pct,disk_used_pct,disk_avail_mb,disk_read_mb,disk_write_mb,ha_db_mb,temp_c,throttled,oom_kills,gw_health_ms,ha_http_ms" > "$SYS"
echo "ts,container,cpu_pct,mem_mb,mem_limit_mb,restarts" > "$CON"

# Docker-hendelser i bakgrunnen
docker events --format '{{.Time}} {{.Type}} {{.Action}} {{.Actor.Attributes.name}}' \
  --filter 'type=container' --filter 'event=oom' --filter 'event=die' \
  --filter 'event=restart' --filter 'event=start' >> "$EVT" 2>&1 &
EVT_PID=$!
trap 'kill $EVT_PID 2>/dev/null; echo; echo "Stoppet. Data i $OUT"; exit 0' INT TERM

cpu_snapshot() { awk '/^cpu / {print $2+$3, $4+$7+$8, $6, $5, $2+$3+$4+$5+$6+$7+$8+$9}' /proc/stat; }
disk_snapshot() { awk -v d="$ROOT_DEV" '$3==d {print $6, $10}' /proc/diskstats; }  # sektorer lest/skrevet
to_mb() { # "123.4MiB" / "1.2GiB" / "500kB" -> MB
  awk -v v="$1" 'BEGIN{n=v+0; u=v; gsub(/[0-9.]/,"",u);
    if(u=="GiB"||u=="GB")n*=1024; else if(u=="KiB"||u=="kB")n/=1024; else if(u=="B")n/=1048576;
    printf "%.1f", n}'
}
http_ms() {
  local t; t="$(curl -s -o /dev/null -w '%{http_code} %{time_total}' --max-time 10 "$1" 2>/dev/null)"
  if [[ "${t%% *}" == "200" ]]; then awk -v s="${t#* }" 'BEGIN{printf "%.0f", s*1000}'; else echo -1; fi
}

read -r PU PS PW PI PT <<< "$(cpu_snapshot)"
read -r PR PWR <<< "$(disk_snapshot)"

echo "Måler hvert ${INTERVAL}s -> $OUT  (rot-disk: $ROOT_DEV). Ctrl-C for å stoppe."

while true; do
  sleep "$INTERVAL"
  TS="$(date -Iseconds)"

  # Minne / swap / zram
  read -r MT MA ST SF <<< "$(awk '/MemTotal/{t=$2}/MemAvailable/{a=$2}/SwapTotal/{st=$2}/SwapFree/{sf=$2}END{print t,a,st,sf}' /proc/meminfo)"
  MEM_T=$((MT/1024)); MEM_A=$((MA/1024)); MEM_U=$((MEM_T-MEM_A)); SWAP_U=$(((ST-SF)/1024))
  ZO=0; ZC=0
  if [[ -r /sys/block/zram0/mm_stat ]]; then
    read -r ZO ZC _ < /sys/block/zram0/mm_stat; ZO=$((ZO/1048576)); ZC=$((ZC/1048576))
  fi

  # CPU (delta siden forrige måling)
  read -r CU CS CW CI CT <<< "$(cpu_snapshot)"
  DT=$((CT-PT)); ((DT<=0)) && DT=1
  CPU="$(awk -v u=$((CU-PU)) -v s=$((CS-PS)) -v w=$((CW-PW)) -v i=$((CI-PI)) -v t=$DT \
        'BEGIN{printf "%.1f,%.1f,%.1f,%.1f", u*100/t, s*100/t, w*100/t, i*100/t}')"
  PU=$CU; PS=$CS; PW=$CW; PI=$CI; PT=$CT
  LOAD="$(cut -d' ' -f1 /proc/loadavg)"

  # Disk: plass + lest/skrevet siden forrige måling (minnekort-slitasje)
  read -r DPCT DAV <<< "$(df -Pm / | awk 'NR==2 {gsub("%","",$5); print $5, $4}')"
  read -r CR CWR <<< "$(disk_snapshot)"
  DR="$(awk -v a="${CR:-0}" -v b="${PR:-0}" 'BEGIN{printf "%.1f",(a-b)*512/1048576}')"
  DW="$(awk -v a="${CWR:-0}" -v b="${PWR:-0}" 'BEGIN{printf "%.1f",(a-b)*512/1048576}')"
  PR=$CR; PWR=$CWR

  DB=0; [[ -f "$HA_DB" ]] && DB="$(du -m "$HA_DB" | cut -f1)"
  TEMP="$(awk '{printf "%.1f", $1/1000}' /sys/class/thermal/thermal_zone0/temp 2>/dev/null || echo "")"
  THR="$(vcgencmd get_throttled 2>/dev/null | cut -d= -f2)"
  OOM="$(awk '/^oom_kill /{print $2}' /proc/vmstat)"

  GW_MS="$(http_ms "$GW_URL")"
  HA_MS="$(http_ms "$HA_URL")"

  echo "$TS,$MEM_T,$MEM_A,$MEM_U,$SWAP_U,$ZO,$ZC,$LOAD,$CPU,$DPCT,$DAV,$DR,$DW,$DB,$TEMP,${THR:-},${OOM:-},$GW_MS,$HA_MS" >> "$SYS"

  # Per container
  docker stats --no-stream --format '{{.Name}}|{{.CPUPerc}}|{{.MemUsage}}' 2>/dev/null |
  while IFS='|' read -r NAME CPUP MEMU; do
    USED="$(to_mb "${MEMU%% / *}")"; LIM="$(to_mb "${MEMU##* / }")"
    RS="$(docker inspect -f '{{.RestartCount}}' "$NAME" 2>/dev/null || echo "")"
    echo "$TS,$NAME,${CPUP%\%},$USED,$LIM,$RS" >> "$CON"
  done

  printf '\r%s  mem %s/%s MB  swap %s MB  iowait %s%%  gw %s ms  ha %s ms   ' \
    "$(date +%H:%M:%S)" "$MEM_U" "$MEM_T" "$SWAP_U" "$(cut -d, -f3 <<< "$CPU")" "$GW_MS" "$HA_MS"
done
