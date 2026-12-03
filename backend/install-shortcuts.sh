#!/usr/bin/env bash
# The video-trans command and desktop actions, for keyboard shortcuts (Settings → Keyboard →
# Custom Shortcuts can run e.g. "video-trans toggle").
# Files without the managed marker belong to someone else and are left alone.
set -euo pipefail
source_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
marker='# Managed by ubruckhaus.video-trans'
bin_dir="$HOME/.local/bin"
apps_dir="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
launcher="$bin_dir/video-trans"
desktop="$apps_dir/video-trans.desktop"
mkdir -p "$bin_dir" "$apps_dir"
# Each file is written to a fresh exclusive temporary name next to it, then renamed into place.
temporary=''
trap 'if [[ -n "$temporary" ]]; then rm -f -- "$temporary"; fi' EXIT
if [[ ! -e "$launcher" && ! -L "$launcher" ]] || { [[ -f "$launcher" && ! -L "$launcher" ]] && grep -qxF "$marker" "$launcher"; }; then
  temporary="$(mktemp "$bin_dir/.video-trans.XXXXXX")"
  printf '#!/usr/bin/env bash\n%s\nexec bash %q "$@"\n' "$marker" "$source_dir/bridge.sh" > "$temporary"
  chmod 755 "$temporary"
  mv -f -- "$temporary" "$launcher"
  temporary=''
else
  echo "Kept existing $launcher (not managed by Maprisma Video Translator); desktop actions need the video-trans command."
fi
if [[ ! -e "$desktop" && ! -L "$desktop" ]] || { [[ -f "$desktop" && ! -L "$desktop" ]] && grep -qxF 'X-Video-Trans-Managed=true' "$desktop"; }; then
  temporary="$(mktemp "$apps_dir/.video-trans.desktop.XXXXXX")"
  python3 "$source_dir/desktop-exec.py" "$source_dir/video-trans.desktop" "$launcher" > "$temporary"
  chmod 644 "$temporary"
  mv -f -- "$temporary" "$desktop"
  temporary=''
else
  echo "Kept existing $desktop (not managed by Maprisma Video Translator)."
fi
