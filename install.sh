#!/usr/bin/env bash
set -euo pipefail

# CivicMesh SDR Distributable Bootstrap Installer
# Supports AlmaLinux / RHEL / Rocky / Fedora (dnf) and Debian / Ubuntu (apt).

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_MODEL="${CIVICMESH_MODEL:-small.en}"
SKIP_SYS_PKGS="${SKIP_SYS_PKGS:-0}"

echo "============================================================"
echo "  CivicMesh SDR Installer"
echo "  Install root: ${APP_DIR}"
echo "  Default Whisper model: ${DEFAULT_MODEL}"
echo "============================================================"

if [[ "${SKIP_SYS_PKGS}" != "1" ]]; then
  if command -v dnf >/dev/null 2>&1; then
    echo "[1/6] Installing system packages via dnf..."
    dnf install -y epel-release || true
    dnf install -y \
      python3 python3-pip python3-devel \
      SoapySDR python3-SoapySDR rtl-sdr \
      ffmpeg nodejs npm gcc gcc-c++ make cmake git \
      libsndfile-devel ncurses-devel pulseaudio-libs-devel || true
  elif command -v apt-get >/dev/null 2>&1; then
    echo "[1/6] Installing system packages via apt-get..."
    apt-get update
    apt-get install -y \
      python3 python3-venv python3-pip python3-soapysdr \
      soapysdr-tools soapysdr-module-rtlsdr soapysdr-module-hackrf \
      ffmpeg nodejs npm build-essential cmake git \
      libsndfile1-dev libncurses-dev libpulse-dev || true
  else
    echo "[1/6] Unknown package manager; ensure Python3, SoapySDR, ffmpeg, and Node.js >= 18 are installed."
  fi
else
  echo "[1/6] Skipping system package installation (SKIP_SYS_PKGS=1)."
fi

echo "[2/6] Ensuring directory structure..."
mkdir -p "${APP_DIR}/data/queue" "${APP_DIR}/data/recordings" "${APP_DIR}/models" "${APP_DIR}/logs"

echo "[3/6] Creating Python virtual environment (--system-site-packages)..."
if [[ ! -d "${APP_DIR}/engine/venv" ]]; then
  python3 -m venv --system-site-packages "${APP_DIR}/engine/venv"
fi
"${APP_DIR}/engine/venv/bin/pip" install --upgrade pip
"${APP_DIR}/engine/venv/bin/pip" install -r "${APP_DIR}/engine/requirements.txt"

echo "[4/6] Verifying SoapySDR bindings inside venv..."
"${APP_DIR}/engine/venv/bin/python" -c "import SoapySDR, numpy, scipy, soundfile, websockets, faster_whisper; print('Python stack OK; SoapySDR devices:', len(SoapySDR.Device.enumerate()))"

echo "[5/6] Installing Node.js control plane dependencies & PM2..."
npm install --prefix "${APP_DIR}" --omit=dev
if ! command -v pm2 >/dev/null 2>&1; then
  npm install -g pm2
fi

echo "[6/6] Downloading default faster-whisper model (${DEFAULT_MODEL})..."
"${APP_DIR}/engine/venv/bin/python" "${APP_DIR}/engine/stt_worker.py" --download-model "${DEFAULT_MODEL}"

if ! command -v multimon-ng >/dev/null 2>&1; then
  echo "  Note: multimon-ng not found (optional: needed for POCSAG/FLEX, APRS, EAS, CW/DTMF decoding)."
fi
if ! command -v dsd-fme >/dev/null 2>&1; then
  echo "  Note: dsd-fme not found (optional: build lwvmobile/mbelib + lwvmobile/dsd-fme for DMR/P25/NXDN/YSF/D-STAR digital voice)."
fi

echo ""
echo "============================================================"
echo "  CivicMesh SDR installation complete!"
echo ""
echo "  Start under PM2:"
echo "    cd ${APP_DIR}"
echo "    pm2 start ecosystem.config.js"
echo "    pm2 save"
echo "    pm2 startup"
echo ""
echo "  Web UI: http://$(hostname -I 2>/dev/null | awk '{print $1}' || echo localhost):3000"
echo "============================================================"
