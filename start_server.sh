#!/bin/bash
# Lanceur du serveur Generate-FacturX (Flask).
# Démarre app.py, ouvre le navigateur, et laisse le serveur tourner dans
# cette fenêtre (Ctrl-C, fermeture de la fenêtre ou bouton d'arrêt du
# dashboard = arrêt du serveur).

set -euo pipefail

PROJ="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT=5000
# 127.0.0.1 et non localhost : sur macOS, le récepteur AirPlay écoute aussi
# sur *:5000 et répond à la place de Flask si localhost résout en ::1.
URL="http://127.0.0.1:${PORT}"

# Finder ne charge pas le PATH du shell : on garantit l'accès à uv (Homebrew).
export PATH="/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:${PATH}"

cd "$PROJ"

# Vrai si c'est bien Flask (Werkzeug) qui répond, et pas AirPlay (AirTunes).
flask_repond() {
  curl -sI --max-time 1 "$URL/" 2>/dev/null | grep -qi '^server: werkzeug'
}

pause_avant_fermeture() {
  echo
  read -r -p "Appuyez sur Entrée pour fermer cette fenêtre…" _ || true
}

if ! command -v uv >/dev/null 2>&1; then
  echo "❌ uv introuvable (attendu dans /opt/homebrew/bin)."
  pause_avant_fermeture
  exit 1
fi

# Déjà lancé ? On ouvre simplement le navigateur.
if flask_repond; then
  echo "✅ Serveur déjà actif sur ${URL}"
  [ "${OPEN_BROWSER:-1}" = "1" ] && open "$URL"
  echo "(Cette fenêtre peut être fermée.)"
  exit 0
fi

# Ouvre le navigateur dès que le serveur répond (tâche de fond).
if [ "${OPEN_BROWSER:-1}" = "1" ]; then
  (
    for _ in $(seq 1 60); do
      if flask_repond; then open "$URL"; break; fi
      sleep 0.5
    done
  ) &
fi

echo "──────────────────────────────────────────────"
echo "  Generate-FacturX — serveur en cours de démarrage"
echo "  ${URL}"
echo "  Laissez cette fenêtre ouverte tant que vous utilisez l'outil."
echo "  Pour arrêter : Ctrl-C, ou fermez la fenêtre."
echo "──────────────────────────────────────────────"

# Pas d'exec : en cas d'échec au démarrage (config invalide, base
# injoignable…), on garde la fenêtre ouverte pour lire l'erreur.
code=0
uv run python app.py || code=$?
# 130 = Ctrl-C : arrêt volontaire, rien à signaler.
if [ "$code" -ne 0 ] && [ "$code" -ne 130 ]; then
  echo "❌ Le serveur s'est arrêté avec le code ${code}."
  pause_avant_fermeture
fi
exit "$code"
