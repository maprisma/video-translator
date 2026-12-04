#!/usr/bin/env bash
set -euo pipefail
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
runtime_dir="${XDG_DATA_HOME:-$HOME/.local/share}/video-trans/runtime"
lock="$source_dir/requirements.lock"
# The runtime's receipt (lock hash, interpreter version, folder) is checked and written by
# runtime_check.py on the system Python; setup never runs an unverified runtime's Python.
receipt=(/usr/bin/python3 -I "$source_dir/runtime_check.py")
# Exact interpreter, uv-managed only (--managed-python): uv installs this CPython build
# only after checking it against the SHA256 it ships for that download.
python_version="$("${receipt[@]}" python-version)"
for dependency in ffmpeg pactl; do
  command -v "$dependency" >/dev/null || { echo "Missing $dependency. Install ffmpeg and libpulse (pulseaudio-utils) first." >&2; exit 1; }
done
command -v uv >/dev/null || { echo 'uv is needed to create an isolated Python 3.12 runtime. Install the uv package first.' >&2; exit 1; }

if ! "${receipt[@]}" check; then
  # A runtime without a receipt for this lock (missing, old, partly built) is made again,
  # never upgraded in place; the receipt is written only after the hashed install succeeded.
  rm -rf -- "$runtime_dir"
  uv venv --managed-python --python "$python_version" --no-config "$runtime_dir"
  # Exactly the lock's files (sha256 checked), wheels only, nothing else installed.
  uv pip sync --python "$runtime_dir/bin/python" --no-config --require-hashes --only-binary :all: --reinstall "$lock"
  "${receipt[@]}" write-receipt
fi

bash "$source_dir/install-shortcuts.sh"
echo 'Maprisma Video Translator runtime ready. Whisper downloads the selected speech model on first Start.'
