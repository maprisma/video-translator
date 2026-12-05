#!/usr/bin/env bash
set -euo pipefail
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
for dependency in ffmpeg pactl; do
  command -v "$dependency" >/dev/null || { echo "Missing $dependency. Install ffmpeg and libpulse (pulseaudio-utils) first." >&2; exit 1; }
done
command -v uv >/dev/null || { echo 'uv is needed to create an isolated Python 3.12 runtime. Install the uv package first.' >&2; exit 1; }

# runtime_check.py install, on the system Python, is the only runtime installer (guided setup
# from the menu or settings window and `video-trans setup` run this script too). Under one
# exclusive lock (~/.local/share/video-trans/.setup.lock; a second setup stops with "already
# running") it reads requirements.lock once into a private read-only snapshot, and unless the
# runtime's receipt matches that snapshot deletes the receipt and the runtime, builds it again
# with uv in a minimal allowlisted environment (no inherited UV_*, PIP_*, PYTHON*, VIRTUAL_ENV
# or CONDA_* variables; CPython 3.12.14, uv-managed and SHA256-checked, downloaded again into
# ~/.local/share/video-trans/python on every rebuild; `uv pip sync --require-hashes --only-binary
# :all: --reinstall SNAPSHOT`) and writes the receipt (setup policy + the snapshot's SHA256). It never runs the runtime's Python.
/usr/bin/python3 -I "$source_dir/runtime_check.py" install

bash "$source_dir/install-shortcuts.sh"
echo 'Maprisma Video Translator runtime ready. Whisper downloads the selected speech model on first Start.'
