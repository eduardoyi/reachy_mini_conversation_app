#!/usr/bin/env bash
# Start the local Whisper STT server (for hybrid ambient context) if it is not already
# running, then the conversation app. Whisper is stopped on exit only if this script
# started it. Arguments are passed to the app (default: --media-backend local).
#
#   scripts/start-reachy.sh
#   WHISPER_MODEL=openai/whisper-large-v3-turbo scripts/start-reachy.sh --media-backend local
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
# Multilingual by default; use an ".en" model for an English-only household.
WHISPER_MODEL="${WHISPER_MODEL:-openai/whisper-small}"
# More accurate model for what is said to Reachy right after his name (Reachy's own server only); set
# LOCAL_STT_REQUEST_MODEL to the same name in .env. Empty disables it.
WHISPER_REQUEST_MODEL="${WHISPER_REQUEST_MODEL-openai/whisper-large-v3-turbo}"
WHISPER_PORT="${WHISPER_PORT:-8766}"
WHISPER_URL="http://127.0.0.1:${WHISPER_PORT}/v1/models"
# Appended to, so a restart keeps the earlier timings.
WHISPER_LOG="${WHISPER_LOG:-${TMPDIR:-/tmp}/reachy-whisper.log}"
WHISPER_READY_TIMEOUT_S="${WHISPER_READY_TIMEOUT_S:-180}"
# Reachy's own Whisper server (scripts/whisper_server.py) bounds the work per clip so background
# chatter cannot jam it; it runs with the Python of the `transformers` uv tool. Set
# WHISPER_SERVER=transformers to use plain `transformers serve` instead.
WHISPER_SERVER="${WHISPER_SERVER:-reachy}"
WHISPER_PYTHON="${WHISPER_PYTHON:-$(uv tool dir 2>/dev/null)/transformers/bin/python}"

# One key from .env, without sourcing the file (it holds secrets).
env_file_value() {
  [[ -f "$REPO_DIR/.env" ]] || return 0
  sed -n "s/^$1=//p" "$REPO_DIR/.env" | tail -1 | cut -d'#' -f1 | tr -d "\"' "
}
# Speech engine of Reachy's server: whisper, or qwen (Qwen3-ASR on MLX in place of both Whisper models,
# answering to their names; needs `uv pip install --python "$WHISPER_PYTHON" mlx-qwen3-asr==0.4.4`, and
# Whisper loads if Qwen cannot). Read from .env when not set here.
LOCAL_STT_ENGINE="${LOCAL_STT_ENGINE:-$(env_file_value LOCAL_STT_ENGINE)}"
LOCAL_STT_ENGINE="${LOCAL_STT_ENGINE:-whisper}"
# The trained name ear the speech server loads (Qwen only) when WAKE_NAME_EAR is log or on.
WAKE_NAME_EAR="${WAKE_NAME_EAR:-$(env_file_value WAKE_NAME_EAR)}"
NAME_EAR_MODEL="${NAME_EAR_MODEL:-${XDG_DATA_HOME:-$HOME/.local/share}/reachy_mini_conversation_app/wake-models/name-ear.npz}"
# The camera's factory image is dark and flat: it keeps 60 fps, so it never exposes longer than
# 1/60 s, and turns up the gain instead (lamp-lit room 2026-11-02: median 66 of 255). Exposure
# priority 1 lets it drop frames to expose longer (same room: median 144), so no brightness lift
# is needed: +12 only greyed the blacks. Higher gamma brightens mid-tones; sharpness gets a nudge.
# Autofocus parks the lens at 590-650, too far for anything in the room; fixed at 860 (higher is
# nearer) the toy shelf at ~3 m was 3x sharper, the far wall 1.5x and an armchair at ~1 m 1.7x
# (2026-11-02 sweep). REACHY_CAMERA_FOCUS=auto turns autofocus back on.
# Ranges: exposure priority 0..1, focus 0..1023 or auto, brightness -64..64, gamma 80..160,
# contrast 0..95, sharpness 0..7. Set one empty to leave it alone, or REACHY_CAMERA_TUNING=0 to
# leave the camera unchanged.
REACHY_CAMERA_TUNING="${REACHY_CAMERA_TUNING:-1}"
REACHY_CAMERA_EXPOSURE_PRIORITY="${REACHY_CAMERA_EXPOSURE_PRIORITY-1}"
REACHY_CAMERA_FOCUS="${REACHY_CAMERA_FOCUS-860}"
REACHY_CAMERA_BRIGHTNESS="${REACHY_CAMERA_BRIGHTNESS-0}"
REACHY_CAMERA_GAMMA="${REACHY_CAMERA_GAMMA-130}"
REACHY_CAMERA_CONTRAST="${REACHY_CAMERA_CONTRAST-1}"
REACHY_CAMERA_SHARPNESS="${REACHY_CAMERA_SHARPNESS-3}"
UVC_CTL_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/reachy-mini-conversation-app"

if [[ $# -eq 0 ]]; then
  set -- --media-backend local
fi

tune_camera() {
  [[ "$(uname -s)" == "Darwin" && "$REACHY_CAMERA_TUNING" != "0" ]] || return 0
  local src="$REPO_DIR/scripts/uvc-ctl.c" bin="$UVC_CTL_DIR/uvc-ctl"
  if [[ ! -x "$bin" || "$src" -nt "$bin" ]]; then
    mkdir -p "$UVC_CTL_DIR"
    if ! clang -O2 -o "$bin" "$src" -framework IOKit -framework CoreFoundation 2>/dev/null; then
      echo "Could not build $src (needs Xcode Command Line Tools); camera unchanged" >&2
      return 0
    fi
  fi
  # Reachy Mini camera 38fb:1002: name:unit:selector[:bytes], camera terminal 1 and processing unit 2.
  local control name unit selector value applied=()
  # Autofocus goes off before the lens is placed.
  for control in exposure_priority:1:3:1 autofocus:1:8:1 focus:1:6 brightness:2:2 contrast:2:3 sharpness:2:8 gamma:2:9; do
    name="${control%%:*}"
    unit="${control#*:}"
    selector="${unit#*:}"
    unit="${unit%%:*}"
    case "$name" in
      exposure_priority) value="$REACHY_CAMERA_EXPOSURE_PRIORITY" ;;
      autofocus) [[ "$REACHY_CAMERA_FOCUS" == auto ]] && value=1 || value="${REACHY_CAMERA_FOCUS:+0}" ;;
      focus) [[ "$REACHY_CAMERA_FOCUS" == auto ]] && value="" || value="$REACHY_CAMERA_FOCUS" ;;
      brightness) value="$REACHY_CAMERA_BRIGHTNESS" ;;
      contrast) value="$REACHY_CAMERA_CONTRAST" ;;
      sharpness) value="$REACHY_CAMERA_SHARPNESS" ;;
      gamma) value="$REACHY_CAMERA_GAMMA" ;;
    esac
    [[ -n "$value" ]] || continue
    if ! "$bin" 0x38fb 0x1002 "$unit" "$selector" set "$value"; then
      echo "Could not set camera $name; is the robot connected?" >&2
      return 0
    fi
    applied+=("$name=$value")
  done
  echo "Camera tuned: ${applied[*]}"
}
tune_camera

# Reachy's WhatsApp server (GOWA, `whatsapp rest`), for photos to the family group. It keeps running when
# the app stops, so a restart does not relink WhatsApp. Its data directory is owner-only (session keys,
# chat text), and its log is rewritten each start because GOWA prints its settings, password included.
WHATSAPP_SERVER_BIN="${WHATSAPP_SERVER_BIN:-$(env_file_value WHATSAPP_SERVER_BIN)}"
WHATSAPP_SERVER_DIR="${WHATSAPP_SERVER_DIR:-$(env_file_value WHATSAPP_SERVER_DIR)}"
WHATSAPP_SERVER_DIR="${WHATSAPP_SERVER_DIR:-$HOME/.local/share/reachy-whatsapp}"
WHATSAPP_API_URL="${WHATSAPP_API_URL:-$(env_file_value WHATSAPP_API_URL)}"
WHATSAPP_LOG="${TMPDIR:-/tmp}/reachy-whatsapp.log"

start_whatsapp() {
  [[ -n "$WHATSAPP_SERVER_BIN" && -n "$WHATSAPP_API_URL" ]] || return 0
  WHATSAPP_SERVER_BIN="${WHATSAPP_SERVER_BIN/#\~/$HOME}"
  WHATSAPP_SERVER_DIR="${WHATSAPP_SERVER_DIR/#\~/$HOME}"
  local health="${WHATSAPP_API_URL%/}/health" waited=0
  if curl -fsS -m 2 "$health" >/dev/null 2>&1; then
    echo "WhatsApp server already running; reusing it"
    return 0
  fi
  if [[ ! -x "$WHATSAPP_SERVER_BIN" ]]; then
    echo "WhatsApp server $WHATSAPP_SERVER_BIN not found; photos will not be sent" >&2
    return 0
  fi
  echo "Starting the WhatsApp server; log: $WHATSAPP_LOG"
  rm -f "$WHATSAPP_LOG"
  (
    umask 077
    chmod 700 "$WHATSAPP_SERVER_DIR" 2>/dev/null || echo "Could not make $WHATSAPP_SERVER_DIR private" >&2
    cd "$WHATSAPP_SERVER_DIR" && nohup "$WHATSAPP_SERVER_BIN" rest >"$WHATSAPP_LOG" 2>&1 &
  ) || echo "Could not start the WhatsApp server in $WHATSAPP_SERVER_DIR" >&2
  until curl -fsS -m 2 "$health" >/dev/null 2>&1; do
    if (( waited >= 10 )); then
      echo "WhatsApp server not answering after 10s; see $WHATSAPP_LOG" >&2
      return 0
    fi
    sleep 1
    waited=$((waited + 1))
  done
  echo "WhatsApp server ready after ${waited}s"
}
start_whatsapp

whisper_pid=""
cleanup() {
  if [[ -n "$whisper_pid" ]] && kill -0 "$whisper_pid" 2>/dev/null; then
    echo "Stopping Whisper (pid $whisper_pid)"
    kill "$whisper_pid" 2>/dev/null || true
    wait "$whisper_pid" 2>/dev/null || true
  fi
}
trap cleanup EXIT

if curl -fsS -m 2 "$WHISPER_URL" >/dev/null 2>&1; then
  echo "Whisper already running on port $WHISPER_PORT; reusing it"
elif ! command -v transformers >/dev/null 2>&1; then
  echo "Whisper not running and the 'transformers' CLI is not installed; starting without local STT context" >&2
  echo "Install it with: uv tool install --python 3.12 'transformers[serving]' --with librosa --with python-multipart" >&2
else
  if [[ "$WHISPER_SERVER" != "transformers" && -x "$WHISPER_PYTHON" ]]; then
    echo "Starting local speech ($LOCAL_STT_ENGINE, for $WHISPER_MODEL) on port $WHISPER_PORT; log: $WHISPER_LOG"
    request_args=()
    [[ -n "$WHISPER_REQUEST_MODEL" ]] && request_args=(--request-model "$WHISPER_REQUEST_MODEL")
    [[ "$WAKE_NAME_EAR" == "log" || "$WAKE_NAME_EAR" == "on" ]] && request_args+=(--name-ear "$NAME_EAR_MODEL")
    "$WHISPER_PYTHON" "$REPO_DIR/scripts/whisper_server.py" --host 127.0.0.1 --port "$WHISPER_PORT" \
      --engine "$LOCAL_STT_ENGINE" "${request_args[@]}" "$WHISPER_MODEL" >>"$WHISPER_LOG" 2>&1 &
  else
    echo "Starting Whisper ($WHISPER_MODEL) on port $WHISPER_PORT; log: $WHISPER_LOG"
    transformers serve --host 127.0.0.1 --port "$WHISPER_PORT" "$WHISPER_MODEL" >>"$WHISPER_LOG" 2>&1 &
  fi
  whisper_pid=$!
  waited=0
  until curl -fsS -m 2 "$WHISPER_URL" >/dev/null 2>&1; do
    if ! kill -0 "$whisper_pid" 2>/dev/null; then
      echo "Whisper exited during startup; see $WHISPER_LOG" >&2
      exit 1
    fi
    if (( waited >= WHISPER_READY_TIMEOUT_S )); then
      echo "Whisper not ready after ${WHISPER_READY_TIMEOUT_S}s; see $WHISPER_LOG" >&2
      exit 1
    fi
    sleep 1
    waited=$((waited + 1))
  done
  echo "Whisper ready after ${waited}s"
fi

cd "$REPO_DIR"
.venv/bin/reachy-mini-conversation-app "$@"
