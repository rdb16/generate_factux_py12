#!/bin/bash
# Installe le lanceur « Generate FacturX » sur le Bureau, avec son icône.
#
# Usage : ./launcher/install.sh
#
# Le chemin du projet est écrit d'après l'emplacement réel de ce dépôt :
# relancer ce script si le dépôt est déplacé.

set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CIBLE="${HOME}/Desktop/Generate FacturX.command"

export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH}"

cat > "$CIBLE" <<EOF
#!/bin/bash
# Lanceur Bureau de Generate-FacturX (généré par launcher/install.sh).
# Délègue tout à start_server.sh (démarrage Flask + ouverture du navigateur).
exec "${PROJ}/start_server.sh"
EOF
chmod +x "$CIBLE"
echo "✅ Lanceur installé : ${CIBLE}"

# start_server.sh doit être exécutable, sinon le lanceur échoue en silence.
chmod +x "${PROJ}/start_server.sh"

# Icône « FX » : PNG généré dans un dossier temporaire puis posé sur le
# .command via AppKit (NSWorkspace), sans dépendance Python supplémentaire.
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
cd "$PROJ"
uv run python launcher/make_icon.py "${TMP}/icon.png"

ok="$(osascript -l JavaScript - "${TMP}/icon.png" "$CIBLE" <<'JXA'
ObjC.import('AppKit');
function run(argv) {
  const image = $.NSImage.alloc.initWithContentsOfFile(argv[0]);
  return $.NSWorkspace.sharedWorkspace.setIconForFileOptions(image, argv[1], 0);
}
JXA
)"
if [ "$ok" = "true" ]; then
  echo "✅ Icône appliquée"
else
  echo "⚠️ Icône non appliquée (le lanceur fonctionne quand même)"
fi
