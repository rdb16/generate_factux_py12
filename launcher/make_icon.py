"""Génère l'icône « FX » (fond bleu) du lanceur Bureau.

Usage : uv run python launcher/make_icon.py <sortie.png>
Produit un PNG 1024x1024 ; l'application de l'icône au fichier .command
est faite par launcher/install.sh.
"""

from __future__ import annotations

import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

BASE = Path(__file__).resolve().parent.parent
FONT_PATH = BASE / "resources" / "fonts" / "LiberationSans-Bold.ttf"

BLEU = (37, 99, 235, 255)        # #2563EB
BLEU_FONCE = (30, 64, 175, 255)  # léger liseré
BLANC = (255, 255, 255, 255)
TEXTE = "FX"


def dessiner(size: int) -> Image.Image:
    """Carré arrondi bleu + texte blanc centré, rendu à la taille voulue."""
    # Supersampling x4 pour des bords nets.
    s = size * 4
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    marge = int(s * 0.085)
    rayon = int(s * 0.225)
    box = [marge, marge, s - marge, s - marge]
    d.rounded_rectangle(box, radius=rayon, fill=BLEU,
                        outline=BLEU_FONCE, width=max(1, int(s * 0.006)))

    # Texte centré, taille ajustée à la largeur disponible.
    largeur_dispo = (s - 2 * marge) * 0.78
    taille = int(s * 0.42)
    font = ImageFont.truetype(str(FONT_PATH), taille)
    while True:
        bb = d.textbbox((0, 0), TEXTE, font=font)
        w, h = bb[2] - bb[0], bb[3] - bb[1]
        if w <= largeur_dispo or taille <= 8:
            break
        taille -= 2
        font = ImageFont.truetype(str(FONT_PATH), taille)
    cx = (s - w) / 2 - bb[0]
    cy = (s - h) / 2 - bb[1]
    d.text((cx, cy), TEXTE, font=font, fill=BLANC)

    return img.resize((size, size), Image.LANCZOS)


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit("Usage : make_icon.py <sortie.png>")
    sortie = Path(sys.argv[1])
    dessiner(1024).save(sortie)
    print("PNG :", sortie)


if __name__ == "__main__":
    main()
