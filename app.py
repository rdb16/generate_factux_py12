"""
Application Flask pour générer des factures au format Factur-X.
"""

import json
import math
import os
import secrets
import sys
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_from_directory, abort
from pathlib import Path
import re

from utils.facturx_generator import generate_facturx_xml
from utils.pdf_generator import generate_invoice_pdf
from utils.invoice_calc import calculate_line_totals, calculate_invoice_totals
from utils.db import get_db_connection, db_cursor, db_connection
from utils.super_pdp import get_pdp_token, get_cached_pdp_token, send_facturx_to_pdp, update_invoice_sent_ok, update_invoice_sent_error, get_invoice_events, check_validation, update_pa_validation, list_incoming_invoices, download_invoice_file
from facturx import generate_from_binary


def _log_pa(message: str) -> None:
    """Écrit une ligne dans log/sent_invoices.log."""
    log_path = Path('log/sent_invoices.log')
    log_path.parent.mkdir(exist_ok=True)
    with open(log_path, 'a', encoding='utf-8') as f:
        f.write(message + '\n')


def load_config(config_path: str = 'resources/config/burgerQueen.conf') -> dict:
    """Charge la configuration depuis un fichier texte."""
    config = {}
    path = Path(config_path)

    if not path.exists():
        raise FileNotFoundError(f"Fichier de configuration introuvable: {config_path}")

    with open(path, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' in line:
                key, value = line.split('=', 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                # Conversion des booléens
                if value.lower() == 'true':
                    value = True
                elif value.lower() == 'false':
                    value = False
                config[key] = value

    return config




def validate_emitter_config(config: dict) -> list[str]:
    """Valide les champs obligatoires de l'émetteur."""
    errors = []

    # Validation SIRET (14 chiffres)
    siret = config.get('siret', '')
    if not siret:
        errors.append("SIRET de l'émetteur non renseigné dans la configuration")
    elif not re.match(r'^\d{14}$', siret):
        errors.append(f"SIRET de l'émetteur invalide: '{siret}' (doit contenir 14 chiffres)")

    # Validation SIREN (9 chiffres)
    siren = config.get('siren', '')
    if not siren:
        errors.append("SIREN de l'émetteur non renseigné dans la configuration")
    elif not re.match(r'^\d{9}$', siren):
        errors.append(f"SIREN de l'émetteur invalide: '{siren}' (doit contenir 9 chiffres)")

    # Validation cohérence SIREN/SIRET
    if siret and siren and not siret.startswith(siren):
        errors.append(f"Incohérence SIREN/SIRET: le SIRET '{siret}' devrait commencer par le SIREN '{siren}'")

    # Validation BIC (8 ou 11 caractères alphanumériques)
    bic = config.get('bic', '')
    if bic and not re.match(r'^[A-Z]{4}[A-Z]{2}[A-Z0-9]{2}([A-Z0-9]{3})?$', bic.upper()):
        errors.append(f"BIC invalide: '{bic}' (format attendu: 8 ou 11 caractères)")

    # Validation numéro TVA intracommunautaire (format FR + 11 caractères)
    num_tva = config.get('num_tva', '')
    if num_tva and not re.match(r'^[A-Z]{2}[A-Z0-9]{2,13}$', num_tva.upper()):
        errors.append(f"Numéro TVA invalide: '{num_tva}' (format attendu: code pays + identifiant)")

    # Validation nom obligatoire
    if not config.get('name', '').strip():
        errors.append("Nom de l'émetteur non renseigné dans la configuration")

    # Validation forme juridique obligatoire
    if not config.get('cie_legal_form', '').strip():
        errors.append("Forme juridique (cie_legal_form) non renseignée dans la configuration")

    # Validation IBAN obligatoire
    if not config.get('cie_IBAN', '').strip():
        errors.append("IBAN de l'émetteur (cie_IBAN) non renseigné dans la configuration")

    # Validation texte PMT obligatoire (BR-FR-05)
    if not config.get('pmt_text', '').strip():
        errors.append("Texte frais de recouvrement (pmt_text) non renseigné dans la configuration")

    # Validation texte PMD obligatoire (BR-FR-05)
    if not config.get('pmd_text', '').strip():
        errors.append("Texte pénalités de retard (pmd_text) non renseigné dans la configuration")

    # Validation identifiant Peppol émetteur (9 à 32 caractères : chiffres ou _)
    recipient_pepol = config.get('recipient_pepol', '')
    if not recipient_pepol:
        errors.append("Identifiant Peppol (recipient_pepol) non renseigné dans la configuration")
    elif not re.match(r'^[\d_]{9,32}$', recipient_pepol):
        errors.append(f"Identifiant Peppol invalide: '{recipient_pepol}' (doit contenir 9 à 32 caractères : chiffres ou _)")

    return errors


def get_logo_path(config: dict) -> str:
    """Retourne le chemin du logo, avec fallback sur underwork.jpeg."""
    logo = config.get('logo', '').strip()

    if not logo:
        # Logo par défaut
        return './resources/logos/underwork.jpeg'

    # Vérifier que le fichier existe
    logo_path = Path(logo)
    if not logo_path.exists():
        print(f"[WARNING] Logo introuvable: {logo}, utilisation du logo par défaut")
        return './resources/logos/underwork.jpeg'

    return logo


def load_env_file() -> dict:
    """Charge les variables d'environnement depuis .env ou .env.local."""
    env_vars = {}

    # Chercher .env.local en priorité, sinon .env
    env_file = None
    for filename in ['.env.local', '.env']:
        path = Path(filename)
        if path.exists():
            env_file = path
            break

    if env_file is None:
        return env_vars

    with open(env_file, 'r', encoding='utf-8') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' in line:
                key, value = line.split('=', 1)
                key = key.strip()
                value = value.strip().strip('"').strip("'")
                env_vars[key] = value
                os.environ[key] = value

    return env_vars


def check_database_connection() -> bool:
    """Vérifie la connexion à la base de données PostgreSQL (ouvre puis ferme)."""
    try:
        import psycopg2
    except ImportError:
        print("[ERROR] Le module psycopg2 n'est pas installé. Exécutez: uv add psycopg2-binary")
        return False

    db_host = os.environ.get('DB_URL', 'localhost')
    db_port = os.environ.get('DB_PORT', '5432')
    db_name = os.environ.get('DB_NAME', 'k_factur_x')

    try:
        conn = psycopg2.connect(
            host=db_host,
            port=db_port,
            dbname=db_name,
            user=os.environ.get('DB_USER', 'postgres'),
            password=os.environ.get('DB_PASS', ''),
        )
        print(f"[OK] Connexion à PostgreSQL établie ({db_host}:{db_port}/{db_name})")
        conn.close()
        print("[OK] Connexion PostgreSQL fermée (contrôle démarrage)")
        return True
    except psycopg2.Error as e:
        print(f"[ERROR] Impossible de se connecter à PostgreSQL: {e}")
        return False


def is_auto_numbering() -> bool:
    """Indique si la numérotation automatique est active."""
    return CONFIG.get('is_db_pg') is True and CONFIG.get('is_num_facturx_auto') is True


def get_next_invoice_number(conn, type_code: str = '380') -> str:
    """Calcule le prochain numéro de document, séquencé par mois et par type.

    Préfixe 'AVO' pour un avoir (type 381), 'FAC' sinon, afin de distinguer
    les avoirs. Le compteur repart à 0001 à chaque nouveau mois et pour chaque
    préfixe ; sinon il prend la plus grande séquence déjà utilisée dans le mois
    courant pour ce préfixe + 1.
    """
    now = datetime.now()
    base = 'AVO' if type_code == '381' else 'FAC'
    prefix = f"{base}-{now.year}-{now.month:02d}-"

    cursor = conn.cursor()
    cursor.execute(
        "SELECT invoice_num FROM sent_invoices WHERE invoice_num LIKE %s",
        (prefix + '%',),
    )
    rows = cursor.fetchall()
    cursor.close()

    max_seq = 0
    for (num,) in rows:
        tail = num.rsplit('-', 1)[-1]
        if tail.isdigit():
            max_seq = max(max_seq, int(tail))

    return f"{prefix}{max_seq + 1:04d}"


def insert_sent_invoice(conn, invoice_num: str, company_name: str, company_siret: str,
                        xml_content: str, pdf_path: str, invoice_date: str,
                        total_ttc=None, emitter_siret: str = None) -> None:
    """Insère la facture dans sent_invoices (dans la transaction en cours)."""
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO sent_invoices
           (invoice_num, company_name, company_siret, emitter_siret, xml_facture, pdf_path, invoice_date, total_ttc)
           VALUES (%s, %s, %s, %s, %s::xml, %s, %s, %s)""",
        (invoice_num, company_name, company_siret, emitter_siret, xml_content, pdf_path, invoice_date, total_ttc),
    )
    cursor.close()


def insert_incoming_invoice(conn, invoice_num: str, company_name: str, company_siret: str,
                            recipient_siret: str, xml_content: str, pdf_path: str,
                            invoice_date: str, total_ttc=None, pa_id: int = None) -> bool:
    """Insère une facture reçue dans incoming_invoices (dans la transaction en cours).

    Retourne True si la ligne a été insérée, False si elle existait déjà
    (même couple fournisseur/numéro, ou même pa_id SuperPDP).
    """
    cursor = conn.cursor()
    cursor.execute(
        """INSERT INTO incoming_invoices
           (invoice_num, company_name, company_siret, recipient_siret, pa_id, xml_facture, pdf_path, invoice_date, total_ttc)
           VALUES (%s, %s, %s, %s, %s, %s::xml, %s, %s, %s)
           ON CONFLICT DO NOTHING""",
        (invoice_num, company_name, company_siret, recipient_siret, pa_id, xml_content, pdf_path, invoice_date, total_ttc),
    )
    inserted = cursor.rowcount > 0
    cursor.close()
    return inserted


def ensure_storage_directories(config: dict) -> None:
    """Crée les répertoires de stockage s'ils n'existent pas."""
    xml_storage = config.get('xml_storage', './data/factures-xml')
    pdf_storage = config.get('pdf_storage', './data/factures-pdf')
    incoming_storage = config.get('incoming_storage', './data/incoming-invoices')

    for storage_path in [xml_storage, pdf_storage, incoming_storage]:
        path = Path(storage_path)
        if not path.exists():
            path.mkdir(parents=True, exist_ok=True)
            print(f"[OK] Répertoire créé: {storage_path}")


def validate_startup_config() -> None:
    """Valide la configuration au démarrage de l'application."""
    print("=" * 60)
    print("Validation de la configuration...")
    print("=" * 60)

    errors = []

    # 1. Valider les champs émetteur
    emitter_errors = validate_emitter_config(CONFIG)
    errors.extend(emitter_errors)

    # 2. Vérifier le fichier .env si PostgreSQL activé
    if CONFIG.get('is_db_pg') is True:
        env_file_exists = Path('.env').exists() or Path('.env.local').exists()
        if not env_file_exists:
            errors.append("is_db_pg=True mais aucun fichier .env ou .env.local trouvé")
        else:
            # Charger les variables d'environnement
            load_env_file()

            # 3. Vérifier la connexion à la base (ouvre puis ferme)
            if not check_database_connection():
                errors.append("Impossible d'établir la connexion à PostgreSQL")

    # 4. Créer les répertoires de stockage
    ensure_storage_directories(CONFIG)

    # Afficher les résultats
    if errors:
        print("\n[ERREURS DE CONFIGURATION]")
        for error in errors:
            print(f"  - {error}")
        print("\nL'application ne peut pas démarrer. Corrigez les erreurs ci-dessus.")
        sys.exit(1)
    else:
        print("\n[OK] Configuration validée avec succès")
        print(f"  - Émetteur: {CONFIG.get('name')}")
        print(f"  - SIRET: {CONFIG.get('siret')}")
        print(f"  - Logo: {LOGO_PATH}")
        print(f"  - PostgreSQL: {'Activé' if CONFIG.get('is_db_pg') else 'Désactivé'}")
        print(f"  - Super PDP (PA): {'Activé' if CONFIG.get('super_pdp_as_pa') else 'Désactivé'}")
        if is_auto_numbering():
            try:
                with db_cursor() as (conn, _cursor):
                    next_num = get_next_invoice_number(conn)
                print(f"  - Numérotation auto: Activée (prochain: {next_num})")
            except Exception as e:
                print(f"  - Numérotation auto: [ERREUR] {e}")
        elif CONFIG.get('is_num_facturx_auto') is True:
            print("  - Numérotation auto: Désactivée (requiert is_db_pg=True)")
        print(f"  - Stockage XML: {CONFIG.get('xml_storage', './data/factures-xml')}")
    print("=" * 60 + "\n")

    # Écrire le header de session dans le fichier de log PA
    _log_pa('')
    _log_pa('*' * 90)
    _log_pa(f"Session ouverte le {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} par : {os.getlogin()}, pour le facturier : {CONFIG.get('name', 'N/A')}")


def build_emitter(config: dict) -> dict:
    """Construit le dict émetteur (identité) depuis une config."""
    return {
        'name': config.get('name', ''),
        'address': config.get('address', ''),
        'postal_code': config.get('postal_code', ''),
        'city': config.get('city', ''),
        'country_code': config.get('country_code', 'FR'),
        'siren': config.get('siren', ''),
        'siret': config.get('siret', ''),
        'vat_number': config.get('num_tva', ''),
        'bic': config.get('bic', ''),
        # HTML/PDF uniquement
        'legal_form': config.get('cie_legal_form', ''),
        'iban': config.get('cie_IBAN', ''),
        # XML Factur-X (notes BR-FR-05)
        'pmt_text': config.get('pmt_text', ''),
        'pmd_text': config.get('pmd_text', ''),
        # Identifiant Peppol émetteur (endpoint URIUniversalCommunication)
        'recipient_pepol': config.get('recipient_pepol', ''),
        # Suffixe des identifiants OAuth SuperPDP (PDP_SENDER_ID_<SUFFIXE>)
        'pdp_env_suffix': config.get('pdp_env_suffix', ''),
    }


def discover_emitters(config_dir: str = 'resources/config',
                      base_id: str = 'burgerQueen') -> dict:
    """Découvre les émetteurs sélectionnables (1 fichier de config = 1 émetteur).

    Seule l'identité de l'émetteur est propre à chaque fichier ; les réglages
    globaux (DB, Super PDP, numérotation) proviennent de la config de base.
    """
    emitters = {}
    for path in sorted(Path(config_dir).glob('*')):
        if not path.is_file() or path.suffix not in ('.conf', '.txt'):
            continue
        try:
            cfg = load_config(str(path))
        except Exception as e:
            print(f"[WARNING] Config émetteur ignorée ({path.name}): {e}")
            continue
        # Ignorer les fichiers vides / sans identité (ex: tricatel.conf vide)
        if not cfg.get('name', '').strip():
            continue
        emitter_id = path.stem
        emitters[emitter_id] = {
            'id': emitter_id,
            'label': cfg.get('name'),
            'emitter': build_emitter(cfg),
            'logo_path': get_logo_path(cfg),
        }
    return emitters


# Charger la configuration de base (réglages globaux : DB, PDP, numérotation)
CONFIG = load_config()

# Définir le chemin du logo par défaut (avec fallback)
LOGO_PATH = get_logo_path(CONFIG)

# Découvrir les émetteurs sélectionnables (identité par fichier de config)
EMITTERS = discover_emitters()

# Émetteur par défaut : la config de base si présente, sinon le premier trouvé
DEFAULT_EMITTER_ID = 'burgerQueen' if 'burgerQueen' in EMITTERS else (
    next(iter(EMITTERS), None)
)

# Configuration de l'émetteur par défaut (compat. démarrage / logs)
EMITTER = build_emitter(CONFIG)


def current_pdp_suffix() -> str:
    """Suffixe des identifiants OAuth SuperPDP de l'émetteur courant.

    Déclaré par `pdp_env_suffix` dans la config de l'émetteur,
    sinon identifiant d'émetteur en majuscules.
    """
    emitter = current_emitter()
    return emitter.get('pdp_env_suffix') or current_emitter_id().upper()


def current_emitter_id() -> str:
    """Retourne l'id de l'émetteur sélectionné en session (ou le défaut)."""
    eid = session.get('emitter_id')
    if eid and eid in EMITTERS:
        return eid
    return DEFAULT_EMITTER_ID


def current_emitter() -> dict:
    """Retourne le dict identité de l'émetteur courant."""
    eid = current_emitter_id()
    if eid and eid in EMITTERS:
        return EMITTERS[eid]['emitter']
    return EMITTER


def current_emitter_siret() -> str:
    """SIRET du compte émetteur courant : les fiches clients lui sont rattachées."""
    return current_emitter()['siret']


def current_logo_path() -> str:
    """Retourne le chemin logo de l'émetteur courant."""
    eid = current_emitter_id()
    if eid and eid in EMITTERS:
        return EMITTERS[eid]['logo_path']
    return LOGO_PATH

app = Flask(__name__, template_folder='resources/templates', static_folder='resources', static_url_path='/static')
# Clé de session depuis .env.local (FLASK_SECRET_KEY) ; à défaut, clé
# aléatoire — les sessions ne survivent alors pas à un redémarrage.
load_env_file()
app.secret_key = os.environ.get('FLASK_SECRET_KEY') or secrets.token_hex(32)

# Pages de saisie d'une facture : le compte émetteur n'y change pas
INVOICE_ENTRY_ENDPOINTS = {'show_step1', 'show_step2', 'show_step3'}


@app.context_processor
def inject_nav():
    """Données de la barre latérale, communes à toutes les pages."""
    is_db_pg = CONFIG.get('is_db_pg') is True
    return {'nav': {
        'endpoint': request.endpoint,
        'is_db_pg': is_db_pg,
        'pa_enabled': is_db_pg and CONFIG.get('super_pdp_as_pa') is True,
        'emitters': [{'id': eid, 'label': d['label']} for eid, d in EMITTERS.items()],
        'current_emitter_id': current_emitter_id(),
        'can_switch_emitter': request.endpoint not in INVOICE_ENTRY_ENDPOINTS,
    }}

TYPE_LABELS = {
    '380': 'Facture',
    '381': 'Avoir',
    '384': 'Facture rectificative',
    '389': 'Facture d\'acompte',
}


def validate_step1(data: dict, auto_numbering: bool = False) -> list[dict]:
    """Valide les données du formulaire step1."""
    errors = []

    if not auto_numbering and not data.get('invoice_number', '').strip():
        errors.append({'field': 'invoice_number', 'message': 'Le numéro de facture est obligatoire'})

    if not data.get('issue_date'):
        errors.append({'field': 'issue_date', 'message': 'La date d\'émission est obligatoire'})

    if not data.get('recipient_name', '').strip():
        errors.append({'field': 'recipient_name', 'message': 'La raison sociale du client est obligatoire'})

    siret = data.get('recipient_siret', '').strip()
    if not siret:
        errors.append({'field': 'recipient_siret', 'message': 'Le SIRET du client est obligatoire'})
    elif not re.match(r'^\d{14}$', siret):
        errors.append({'field': 'recipient_siret', 'message': 'Le SIRET doit contenir exactement 14 chiffres'})

    if not data.get('recipient_country_code'):
        errors.append({'field': 'recipient_country_code', 'message': 'Le pays du client est obligatoire'})

    # Avoir (TypeCode 381) : référence à la facture d'origine obligatoire
    # (BT-25/BT-26, art. 272-1 et 242 nonies A annexe II du CGI, règle BR-FR-04)
    if data.get('type_code') == '381':
        if not data.get('preceding_invoice_number', '').strip():
            errors.append({
                'field': 'preceding_invoice_number',
                'message': "Le numéro de la facture d'origine est obligatoire pour un avoir"
            })
        if not data.get('preceding_invoice_date'):
            errors.append({
                'field': 'preceding_invoice_date',
                'message': "La date de la facture d'origine est obligatoire pour un avoir"
            })

    # BR-CO-25 : si montant dû > 0, BT-9 (date échéance) ou BT-20 (conditions paiement) requis
    if not data.get('due_date') and not data.get('payment_terms', '').strip():
        errors.append({
            'field': 'due_date',
            'message': "La date d'échéance ou les conditions de paiement doivent être renseignées (règle BR-CO-25)"
        })

    return errors


def validate_step2(lines: list[dict]) -> list[dict]:
    """Valide les lignes de facture."""
    errors = []

    if not lines:
        errors.append({'field': 'lines', 'message': 'La facture doit contenir au moins une ligne'})
        return errors

    for i, line in enumerate(lines):
        if not line.get('description', '').strip():
            errors.append({
                'field': f'lines[{i}][description]',
                'message': f'Ligne {i+1} : la description est obligatoire'
            })

        try:
            qty = Decimal(str(line.get('quantity', 0)))
            if qty <= 0:
                errors.append({
                    'field': f'lines[{i}][quantity]',
                    'message': f'Ligne {i+1} : la quantité doit être supérieure à 0'
                })
        except (ValueError, TypeError):
            errors.append({
                'field': f'lines[{i}][quantity]',
                'message': f'Ligne {i+1} : quantité invalide'
            })

        try:
            price = Decimal(str(line.get('unit_price_ht', 0)))
            if price <= 0:
                errors.append({
                    'field': f'lines[{i}][unit_price_ht]',
                    'message': f'Ligne {i+1} : le prix unitaire doit être supérieur à 0'
                })
        except (ValueError, TypeError):
            errors.append({
                'field': f'lines[{i}][unit_price_ht]',
                'message': f'Ligne {i+1} : prix unitaire invalide'
            })

        # Validation catégorie TVA pour taux 0%
        try:
            vat_rate = Decimal(str(line.get('vat_rate', 20)))
        except (ValueError, TypeError):
            vat_rate = Decimal('20')

        if vat_rate == 0:
            vat_cat = line.get('vat_category', '').strip()
            if not vat_cat:
                errors.append({
                    'field': f'lines[{i}][vat_category]',
                    'message': f'Ligne {i+1} : la catégorie TVA est obligatoire quand le taux est à 0%'
                })
            elif vat_cat in ('E', 'AE', 'G', 'K', 'O'):
                exemption_code = line.get('vat_exemption_code', '').strip()
                exemption_reason = line.get('vat_exemption_reason', '').strip()
                if not exemption_code and not exemption_reason:
                    errors.append({
                        'field': f'lines[{i}][vat_exemption_code]',
                        'message': f'Ligne {i+1} : un code VATEX ou un motif d\'exonération est requis pour la catégorie {vat_cat}'
                    })

    return errors


def parse_lines_from_form(form_data) -> list[dict]:
    """Parse les lignes de facture depuis les données du formulaire."""
    lines = []
    line_indices = set()

    for key in form_data.keys():
        if key.startswith('lines[') and '][' in key:
            idx = int(key.split('[')[1].split(']')[0])
            line_indices.add(idx)

    for idx in sorted(line_indices):
        line = {
            'description': form_data.get(f'lines[{idx}][description]', ''),
            'detailed_description': form_data.get(f'lines[{idx}][detailed_description]', ''),
            'quantity': form_data.get(f'lines[{idx}][quantity]', ''),
            'unit_price_ht': form_data.get(f'lines[{idx}][unit_price_ht]', ''),
            'vat_rate': form_data.get(f'lines[{idx}][vat_rate]', '20'),
            'discount_value': form_data.get(f'lines[{idx}][discount_value]', ''),
            'discount_type': form_data.get(f'lines[{idx}][discount_type]', 'percent'),
            'vat_category': form_data.get(f'lines[{idx}][vat_category]', ''),
            'vat_exemption_code': form_data.get(f'lines[{idx}][vat_exemption_code]', ''),
            'vat_exemption_reason': form_data.get(f'lines[{idx}][vat_exemption_reason]', ''),
        }
        lines.append(line)

    return lines


def format_date_display(date_str: str) -> str:
    """Formate une date pour l'affichage."""
    if not date_str:
        return ''
    try:
        date_obj = datetime.strptime(date_str, '%Y-%m-%d')
        return date_obj.strftime('%d/%m/%Y')
    except ValueError:
        return date_str


def get_logo_url() -> str:
    """Retourne l'URL du logo (émetteur courant) pour les templates."""
    logo = current_logo_path()
    # Flask static_folder='resources', donc les URLs doivent commencer par /static/
    if logo.startswith('./resources/'):
        return '/static/' + logo[len('./resources/'):]
    elif logo.startswith('resources/'):
        return '/static/' + logo[len('resources/'):]
    return logo


@app.route('/')
def index():
    """Redirige vers le dashboard si PostgreSQL activé, sinon vers step1."""
    if CONFIG.get('is_db_pg') is True:
        return redirect(url_for('dashboard'))
    return redirect(url_for('show_step1'))


@app.route('/dashboard')
def dashboard():
    """Affiche le tableau de bord facturation (requiert is_db_pg=True)."""
    if CONFIG.get('is_db_pg') is not True:
        return redirect(url_for('show_step1'))

    db_host = os.environ.get('DB_URL', 'localhost')
    db_name = os.environ.get('DB_NAME', 'k_factur_x')

    # Token OAuth2 SuperPDP (jamais stocké en session : le cookie Flask
    # est lisible côté client et limité à 4 Ko)
    pdp_token_error = None
    pdp_token_validity = None

    if CONFIG.get('super_pdp_as_pa') is True:
        try:
            token_response = get_pdp_token(current_pdp_suffix())
            expires_in = token_response.get('expires_in', 0)
            expiry_time = datetime.now() + timedelta(seconds=int(expires_in))
            pdp_token_validity = expiry_time.strftime("%H:%M:%S")
            # Loguer le token Bearer (tronqué) et sa validité
            token_short = token_response['access_token'][-6:]
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] TOKEN Bearer ...{token_short} — valide jusqu'à {pdp_token_validity}")
        except (EnvironmentError, RuntimeError) as e:
            pdp_token_error = str(e)
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] TOKEN ERROR — {e}")

    return render_template(
        'html/dashboard.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        db_host=db_host,
        db_name=db_name,
        super_pdp_as_pa=CONFIG.get('super_pdp_as_pa', False),
        pdp_token_validity=pdp_token_validity,
        pdp_token_error=pdp_token_error,
    )


@app.route('/api/emitter/select', methods=['POST'])
def select_emitter():
    """Enregistre l'émetteur sélectionné en session."""
    data = request.get_json(silent=True) or {}
    emitter_id = data.get('emitter_id', '')
    if emitter_id not in EMITTERS:
        return jsonify({'success': False, 'error': 'Émetteur inconnu'}), 400
    session['emitter_id'] = emitter_id
    print(f"[OK] Émetteur sélectionné : {EMITTERS[emitter_id]['label']} ({emitter_id})")
    return jsonify({'success': True, 'emitter_id': emitter_id,
                    'label': EMITTERS[emitter_id]['label']})


@app.route('/invoice/step1', methods=['GET'])
def show_step1():
    """Affiche le formulaire step1."""
    next_invoice_number = None
    client_count = 0

    auto_numbering = CONFIG.get('is_num_facturx_auto') is True
    is_db_pg = CONFIG.get('is_db_pg') is True

    if auto_numbering:
        try:
            with db_cursor() as (conn, cursor):
                next_invoice_number = get_next_invoice_number(conn)
                session['next_invoice_number'] = next_invoice_number
        except Exception as e:
            print(f"[WARNING] Impossible de calculer le prochain numéro: {e}")

    if is_db_pg:
        try:
            with db_cursor() as (_conn, cursor):
                cursor.execute("SELECT COUNT(*) FROM client_metadata WHERE emitter_siret = %s",
                               (current_emitter_siret(),))
                client_count = cursor.fetchone()[0]
        except Exception as e:
            print(f"[WARNING] Impossible de compter les clients: {e}")

    return render_template(
        'html/invoice_step1.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        next_invoice_number=next_invoice_number,
        auto_numbering=auto_numbering,
        is_db_pg=is_db_pg,
        client_count=client_count,
    )


@app.route('/invoice/step1', methods=['POST'])
def submit_step1():
    """Traite le formulaire step1 et stocke les données en session."""
    data = {
        'invoice_number': request.form.get('invoice_number', ''),
        'type_code': request.form.get('type_code', '380'),
        'currency_code': request.form.get('currency_code', 'EUR'),
        'issue_date': request.form.get('issue_date', ''),
        'due_date': request.form.get('due_date', ''),
        'preceding_invoice_number': request.form.get('preceding_invoice_number', ''),
        'preceding_invoice_date': request.form.get('preceding_invoice_date', ''),
        'buyer_reference': request.form.get('buyer_reference', ''),
        'purchase_order_reference': request.form.get('purchase_order_reference', ''),
        'payment_terms': request.form.get('payment_terms', ''),
        'recipient_name': request.form.get('recipient_name', ''),
        'recipient_legal_form': request.form.get('recipient_legal_form', ''),
        'recipient_siret': request.form.get('recipient_siret', ''),
        'recipient_pepol': request.form.get('recipient_pepol', ''),
        'recipient_vat_number': request.form.get('recipient_vat_number', ''),
        'recipient_address': request.form.get('recipient_address', ''),
        'recipient_postal_code': request.form.get('recipient_postal_code', ''),
        'recipient_city': request.form.get('recipient_city', ''),
        'recipient_country_code': request.form.get('recipient_country_code', 'FR'),
    }

    auto_num = is_auto_numbering()

    # Numérotation auto : le numéro (et son préfixe FAC/AVO) est calculé
    # côté serveur d'après le type, jamais pris du formulaire client.
    if auto_num:
        try:
            with db_cursor() as (conn, _cursor):
                data['invoice_number'] = get_next_invoice_number(conn, data.get('type_code', '380'))
        except Exception as e:
            return jsonify({'success': False, 'errors': [
                {'field': 'invoice_number', 'message': f'Erreur numérotation auto: {e}'}
            ]}), 500

    errors = validate_step1(data, auto_numbering=auto_num)

    if errors:
        return jsonify({'success': False, 'errors': errors}), 400

    # Insertion du nouveau client en base si demandé
    client_exists = False
    if CONFIG.get('is_db_pg') is True and request.form.get('save_new_client') == '1':
        try:
            with db_cursor(commit=True) as (_conn, cursor):
                cursor.execute(
                    """INSERT INTO client_metadata
                       (emitter_siret, recipient_name, cie_legal_form, recipient_siret,
                        recipient_pepol, recipient_vat_number, recipient_address,
                        recipient_postal_code, recipient_city, recipient_country_code)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (
                        current_emitter_siret(),
                        data['recipient_name'],
                        data['recipient_legal_form'],
                        data['recipient_siret'],
                        data.get('recipient_pepol') or data['recipient_siret'],
                        data['recipient_vat_number'],
                        data['recipient_address'],
                        data['recipient_postal_code'],
                        data['recipient_city'],
                        data['recipient_country_code'],
                    ),
                )
            print(f"[OK] Client {data['recipient_name']} (SIRET {data['recipient_siret']}) enregistré en base")
        except Exception as e:
            err_msg = str(e).lower()
            if 'unique' in err_msg or 'duplicate' in err_msg or 'recipient_siret' in err_msg:
                print(f"[INFO] Client SIRET {data['recipient_siret']} déjà en base, insertion ignorée")
                client_exists = True
            else:
                print(f"[WARNING] Échec de l'enregistrement du client: {e}")

    # Stocker en session
    session['invoice_data'] = data

    response = {'success': True}
    if client_exists:
        response['client_exists'] = True
    return jsonify(response)


@app.route('/api/clients/search')
def search_clients():
    """Recherche de clients par nom ou SIRET (requiert is_db_pg=True)."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'error': 'Base de données non activée'}), 404

    q = request.args.get('q', '').strip()
    if len(q) < 2:
        return jsonify({'results': []})

    try:
        with db_cursor() as (_conn, cursor):
            like_pattern = f'%{q}%'
            cursor.execute(
                """SELECT id, recipient_name, cie_legal_form, recipient_siret,
                          recipient_pepol, recipient_vat_number, recipient_address,
                          recipient_postal_code, recipient_city, recipient_country_code
                   FROM client_metadata
                   WHERE emitter_siret = %s
                     AND (recipient_name ILIKE %s OR recipient_siret ILIKE %s)
                   ORDER BY recipient_name
                   LIMIT 10""",
                (current_emitter_siret(), like_pattern, like_pattern),
            )
            columns = [desc[0] for desc in cursor.description]
            results = [dict(zip(columns, row)) for row in cursor.fetchall()]
            return jsonify({'results': results})
    except Exception as e:
        print(f"[ERROR] Recherche clients: {e}")
        return jsonify({'results': [], 'error': str(e)}), 500


# --- Gestion des fiches clients (table client_metadata) ---------------------

# Champs d'une fiche client et longueur maximale de leur colonne en base
CLIENT_FIELDS = {
    'recipient_name': 255,
    'cie_legal_form': 20,
    'recipient_siret': 14,
    'recipient_pepol': 32,
    'recipient_vat_number': 20,
    'recipient_address': 500,
    'recipient_postal_code': 10,
    'recipient_city': 100,
    'recipient_country_code': 2,
}

CLIENT_COUNTRIES = {
    'FR': 'France', 'BE': 'Belgique', 'CH': 'Suisse', 'DE': 'Allemagne',
    'ES': 'Espagne', 'IT': 'Italie', 'LU': 'Luxembourg', 'GB': 'Royaume-Uni',
}


def read_client_form(form) -> dict:
    """Extrait et nettoie les champs d'une fiche client depuis un formulaire."""
    data = {field: (form.get(field) or '').strip() for field in CLIENT_FIELDS}
    data['recipient_country_code'] = data['recipient_country_code'] or 'FR'
    return data


def validate_client(data: dict, creating: bool) -> list[dict]:
    """Valide une fiche client. Le SIRET n'est contrôlé qu'à la création :
    il ne se modifie pas (un autre SIRET est un autre établissement)."""
    errors = []

    if not data['recipient_name']:
        errors.append({'field': 'recipient_name', 'message': 'La raison sociale est obligatoire'})

    if creating and not re.match(r'^\d{14}$', data['recipient_siret']):
        errors.append({'field': 'recipient_siret', 'message': 'Le SIRET doit contenir exactement 14 chiffres'})

    pepol = data['recipient_pepol']
    if pepol and not re.match(r'^[\d_]{9,32}$', pepol):
        errors.append({'field': 'recipient_pepol',
                       'message': "L'identifiant Peppol doit contenir 9 à 32 caractères : chiffres ou _"})

    if data['recipient_country_code'] not in CLIENT_COUNTRIES:
        errors.append({'field': 'recipient_country_code', 'message': 'Pays non pris en charge'})

    for field, max_len in CLIENT_FIELDS.items():
        if field != 'recipient_siret' and len(data[field]) > max_len:
            errors.append({'field': field, 'message': f'{max_len} caractères maximum pour ce champ'})

    return errors


def find_client_conflicts(cursor, emitter_siret: str, siret: str, pepol: str,
                          exclude_id: int = 0) -> list[dict]:
    """Erreurs si un autre client du même compte porte déjà ce SIRET ou cet
    identifiant Peppol (un même client peut exister dans deux comptes)."""
    cursor.execute(
        """SELECT recipient_siret, recipient_pepol FROM client_metadata
           WHERE emitter_siret = %s
             AND (recipient_siret = %s OR recipient_pepol = %s) AND id <> %s""",
        (emitter_siret, siret, pepol, exclude_id),
    )
    errors = []
    for other_siret, other_pepol in cursor.fetchall():
        if other_siret == siret:
            errors.append({'field': 'recipient_siret', 'message': 'Un client avec ce SIRET existe déjà'})
        if other_pepol == pepol:
            errors.append({'field': 'recipient_pepol', 'message': 'Un client avec cet identifiant Peppol existe déjà'})
    return errors


def _db_error(action: str, e: Exception):
    """Réponse JSON pour une erreur base de données sur une fiche client."""
    print(f"[ERROR] {action} client: {e}")
    msg = str(e).lower()
    if 'unique' in msg or 'duplicate' in msg:
        return jsonify({'success': False, 'errors': [
            {'field': '_form', 'message': 'Un client avec ce SIRET ou cet identifiant Peppol existe déjà'}
        ]}), 409
    return jsonify({'success': False, 'errors': [
        {'field': '_form', 'message': f'Erreur base de données : {e}'}
    ]}), 500


@app.route('/clients')
def clients_list():
    """Liste des fiches clients du compte courant (requiert is_db_pg=True)."""
    if CONFIG.get('is_db_pg') is not True:
        return redirect(url_for('show_step1'))

    clients, db_error = [], None
    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                """SELECT id, recipient_name, cie_legal_form, recipient_siret,
                          recipient_postal_code, recipient_city, recipient_country_code,
                          updated_at
                   FROM client_metadata
                   WHERE emitter_siret = %s
                   ORDER BY recipient_name""",
                (current_emitter_siret(),),
            )
            columns = [desc[0] for desc in cursor.description]
            clients = [dict(zip(columns, row)) for row in cursor.fetchall()]
    except Exception as e:
        print(f"[ERROR] Liste clients: {e}")
        db_error = str(e)

    return render_template(
        'html/clients.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        clients=clients,
        db_error=db_error,
        notice=request.args.get('ok', ''),
    )


@app.route('/clients/new')
def client_new():
    """Formulaire de création d'une fiche client."""
    if CONFIG.get('is_db_pg') is not True:
        return redirect(url_for('show_step1'))
    return render_template(
        'html/client_form.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        client=None,
        countries=CLIENT_COUNTRIES,
    )


@app.route('/clients/<int:client_id>/edit')
def client_edit(client_id):
    """Formulaire de modification d'une fiche client."""
    if CONFIG.get('is_db_pg') is not True:
        return redirect(url_for('show_step1'))

    with db_cursor() as (_conn, cursor):
        cursor.execute(
            f"""SELECT id, {', '.join(CLIENT_FIELDS)} FROM client_metadata
                WHERE id = %s AND emitter_siret = %s""",
            (client_id, current_emitter_siret()),
        )
        row = cursor.fetchone()
        if row is None:
            abort(404)
        columns = [desc[0] for desc in cursor.description]
    client = {k: (v or '') for k, v in zip(columns, row)}

    return render_template(
        'html/client_form.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        client=client,
        countries=CLIENT_COUNTRIES,
    )


@app.route('/api/clients', methods=['POST'])
def api_client_create():
    """Crée une fiche client du compte courant. Peppol par défaut : le SIRET."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'success': False, 'error': 'Base de données non activée'}), 404

    data = read_client_form(request.form)
    errors = validate_client(data, creating=True)
    if errors:
        return jsonify({'success': False, 'errors': errors}), 400
    data['recipient_pepol'] = data['recipient_pepol'] or data['recipient_siret']
    emitter_siret = current_emitter_siret()

    try:
        with db_cursor(commit=True) as (_conn, cursor):
            conflicts = find_client_conflicts(cursor, emitter_siret,
                                              data['recipient_siret'], data['recipient_pepol'])
            if conflicts:
                return jsonify({'success': False, 'errors': conflicts}), 409
            cursor.execute(
                f"""INSERT INTO client_metadata (emitter_siret, {', '.join(CLIENT_FIELDS)})
                    VALUES ({', '.join(['%s'] * (len(CLIENT_FIELDS) + 1))})
                    RETURNING id""",
                (emitter_siret, *(data[field] for field in CLIENT_FIELDS)),
            )
            client_id = cursor.fetchone()[0]
    except Exception as e:
        return _db_error('Création', e)

    print(f"[OK] Client {data['recipient_name']} (SIRET {data['recipient_siret']}) créé")
    return jsonify({'success': True, 'id': client_id}), 201


@app.route('/api/clients/<int:client_id>', methods=['PUT'])
def api_client_update(client_id):
    """Met à jour une fiche client du compte courant, sauf son SIRET."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'success': False, 'error': 'Base de données non activée'}), 404

    data = read_client_form(request.form)
    errors = validate_client(data, creating=False)
    if errors:
        return jsonify({'success': False, 'errors': errors}), 400

    updated = [f for f in CLIENT_FIELDS if f != 'recipient_siret']
    emitter_siret = current_emitter_siret()
    try:
        with db_cursor(commit=True) as (_conn, cursor):
            cursor.execute(
                "SELECT recipient_siret FROM client_metadata WHERE id = %s AND emitter_siret = %s",
                (client_id, emitter_siret),
            )
            row = cursor.fetchone()
            if row is None:
                return jsonify({'success': False, 'errors': [
                    {'field': '_form', 'message': 'Client introuvable'}
                ]}), 404
            siret = row[0]
            data['recipient_pepol'] = data['recipient_pepol'] or siret
            conflicts = find_client_conflicts(cursor, emitter_siret, siret,
                                              data['recipient_pepol'], client_id)
            if conflicts:
                return jsonify({'success': False, 'errors': conflicts}), 409
            cursor.execute(
                f"""UPDATE client_metadata
                    SET {', '.join(f'{f} = %s' for f in updated)}, updated_at = now()
                    WHERE id = %s AND emitter_siret = %s""",
                (*(data[f] for f in updated), client_id, emitter_siret),
            )
    except Exception as e:
        return _db_error('Modification', e)

    print(f"[OK] Client {data['recipient_name']} (SIRET {siret}) mis à jour")
    return jsonify({'success': True, 'id': client_id})


@app.route('/api/clients/<int:client_id>', methods=['DELETE'])
def api_client_delete(client_id):
    """Supprime une fiche client du compte courant. Les factures émises gardent leur propre
    copie des coordonnées : elles ne sont pas touchées."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'success': False, 'error': 'Base de données non activée'}), 404

    try:
        with db_cursor(commit=True) as (_conn, cursor):
            cursor.execute(
                """DELETE FROM client_metadata WHERE id = %s AND emitter_siret = %s
                   RETURNING recipient_name, recipient_siret""",
                (client_id, current_emitter_siret()),
            )
            row = cursor.fetchone()
    except Exception as e:
        return _db_error('Suppression', e)

    if row is None:
        return jsonify({'success': False, 'errors': [
            {'field': '_form', 'message': 'Client introuvable'}
        ]}), 404
    print(f"[OK] Client {row[0]} (SIRET {row[1]}) supprimé")
    return jsonify({'success': True})


@app.route('/api/db/test-connection')
def test_db_connection():
    """Teste la connexion à la base de données PostgreSQL."""
    timestamp = datetime.now().strftime('%d/%m/%Y %H:%M:%S')
    try:
        conn = get_db_connection()
        conn.close()
        return jsonify({
            'connected': True,
            'host': os.environ.get('DB_URL', 'localhost'),
            'database': os.environ.get('DB_NAME', 'k_factur_x'),
            'timestamp': timestamp,
        })
    except Exception as e:
        print(f"[ERROR] Test connexion BDD: {e}")
        return jsonify({
            'connected': False,
            'host': os.environ.get('DB_URL', 'localhost'),
            'database': os.environ.get('DB_NAME', 'k_factur_x'),
            'timestamp': timestamp,
        })


@app.route('/api/dashboard/stats')
def dashboard_stats():
    """Retourne les KPI du dashboard (compteurs factures)."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'error': 'Base de données non activée'}), 404

    emitter_siret = current_emitter()['siret']

    stats = {'generated': 0, 'transferred': 0, 'received': 0, 'error': 0}
    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                "SELECT COUNT(*) FROM sent_invoices WHERE emitter_siret = %s",
                (emitter_siret,),
            )
            stats['generated'] = cursor.fetchone()[0]

            cursor.execute(
                "SELECT COUNT(*) FROM sent_invoices WHERE emitter_siret = %s AND sent_status = 'SENT-OK'",
                (emitter_siret,),
            )
            stats['transferred'] = cursor.fetchone()[0]

            cursor.execute(
                "SELECT COUNT(*) FROM sent_invoices WHERE emitter_siret = %s AND sent_status = 'SENT-ERROR'",
                (emitter_siret,),
            )
            stats['error'] = cursor.fetchone()[0]
    except Exception as e:
        print(f"[ERROR] Stats sent_invoices: {e}")

    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                "SELECT COUNT(*) FROM incoming_invoices WHERE recipient_siret = %s",
                (emitter_siret,),
            )
            stats['received'] = cursor.fetchone()[0]
    except Exception as e:
        print(f"[WARNING] Stats incoming_invoices: {e}")

    return jsonify(stats)


@app.route('/api/dashboard/invoices')
def dashboard_invoices():
    """Retourne la liste des factures pour le dashboard."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'error': 'Base de données non activée'}), 404

    tab = request.args.get('tab', 'sent')
    date_from = request.args.get('date_from', '')
    date_to = request.args.get('date_to', '')
    page = max(1, int(request.args.get('page', 1)))
    per_page = max(1, min(100, int(request.args.get('per_page', 5))))
    offset = (page - 1) * per_page

    has_dates = bool(date_from and date_to)
    emitter_siret = current_emitter()['siret']

    # Filtre émetteur (toujours présent) + filtre dates optionnel
    if tab == 'received':
        table, order_col = 'incoming_invoices', 'received_at'
        select_cols = 'invoice_num, company_name, invoice_date, total_ttc'
        where = 'recipient_siret = %s'
    else:
        table, order_col = 'sent_invoices', 'created_at'
        select_cols = 'invoice_num, company_name, invoice_date, total_ttc, sent_status, pa_validation'
        where = 'emitter_siret = %s'

    where_params = [emitter_siret]
    if has_dates:
        where += ' AND invoice_date >= %s AND invoice_date <= %s'
        where_params.extend([date_from, date_to])

    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {where}",
                tuple(where_params),
            )
            total = cursor.fetchone()[0]

            cursor.execute(
                f"""SELECT {select_cols}
                    FROM {table}
                    WHERE {where}
                    ORDER BY {order_col} DESC
                    LIMIT %s OFFSET %s""",
                tuple(where_params) + (per_page, offset),
            )

            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()

            invoices = []
            for row in rows:
                inv = dict(zip(columns, row))
                # Sérialiser les types non-JSON
                if inv.get('invoice_date'):
                    inv['invoice_date'] = str(inv['invoice_date'])
                if inv.get('total_ttc') is not None:
                    inv['total_ttc'] = float(inv['total_ttc'])
                if inv.get('sent_status') is not None:
                    inv['sent_status'] = str(inv['sent_status'])
                invoices.append(inv)

            total_pages = math.ceil(total / per_page) if total > 0 else 1
            return jsonify({
                'invoices': invoices,
                'total': total,
                'page': page,
                'per_page': per_page,
                'total_pages': total_pages,
            })
    except Exception as e:
        print(f"[ERROR] Dashboard invoices: {e}")
        return jsonify({'invoices': [], 'error': str(e)}), 500


@app.route('/api/dashboard/check-validations', methods=['POST'])
def check_validations():
    """Vérifie le statut de validation PDP pour les factures SENT-OK non vérifiées."""
    if CONFIG.get('is_db_pg') is not True or CONFIG.get('super_pdp_as_pa') is not True:
        return jsonify({'error': 'Fonctionnalité non activée'}), 403

    pdp_suffix = current_pdp_suffix()
    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                "SELECT invoice_num, pa_id FROM sent_invoices "
                "WHERE sent_status = 'SENT-OK' AND pa_id IS NOT NULL AND pa_validation IS NULL "
                "AND emitter_siret = %s",
                (current_emitter()['siret'],),
            )
            rows = cursor.fetchall()
    except Exception as e:
        print(f"[ERROR] check-validations SELECT: {e}")
        return jsonify({'error': str(e)}), 500

    checked = 0
    validated_count = 0
    not_validated_count = 0

    now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    if rows:
        _log_pa(f"[{now_ts}] CHECK-VALIDATIONS — {len(rows)} facture(s) à vérifier")

    for invoice_num, pa_id in rows:
        try:
            data = get_invoice_events(pa_id, pdp_suffix)
            events = data.get('events', [])
            validated = check_validation(events)
            update_pa_validation(invoice_num, validated)
            checked += 1
            if validated:
                validated_count += 1
            else:
                not_validated_count += 1
            status_label = 'VALIDÉE' if validated else 'NON VALIDÉE'
            last_event = events[-1] if events else {}
            last_status = last_event.get('status_code', '-')
            last_ts = last_event.get('created_at', '-')
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] CHECK  {invoice_num} (pa_id={pa_id}) — {status_label} | dernier événement: {last_status} ({last_ts})")
        except Exception as e:
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] CHECK  {invoice_num} (pa_id={pa_id}) — ERREUR: {e}")
            print(f"[WARNING] check-validations {invoice_num} (pa_id={pa_id}): {e}")

    return jsonify({
        'checked': checked,
        'validated': validated_count,
        'not_validated': not_validated_count,
    })


@app.route('/invoice/incoming-pdf/<invoice_num>')
def incoming_invoice_pdf(invoice_num):
    """Sert le PDF d'une facture reçue (depuis incoming_invoices)."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'error': 'Base de données non activée'}), 404

    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                "SELECT pdf_path FROM incoming_invoices "
                "WHERE invoice_num = %s AND recipient_siret = %s",
                (invoice_num, current_emitter()['siret']),
            )
            row = cursor.fetchone()
    except Exception as e:
        print(f"[ERROR] incoming-pdf {invoice_num}: {e}")
        return jsonify({'error': str(e)}), 500

    if not row:
        return jsonify({'error': 'Facture introuvable'}), 404

    pdf_path = Path(row[0]).resolve()
    if not pdf_path.exists():
        return jsonify({'error': f'Fichier PDF introuvable: {row[0]}'}), 404

    return send_from_directory(pdf_path.parent, pdf_path.name, mimetype='application/pdf')


def _legal_id_value(legal_id) -> str:
    """Extrait la valeur d'un legal_registration_identifier SuperPDP (objet ou chaîne)."""
    if isinstance(legal_id, dict):
        return str(legal_id.get('value', '') or '')
    return str(legal_id or '')


def _resolve_recipient_siret(buyer_legal_id: str) -> str:
    """Résout l'identifiant acheteur d'une facture reçue vers le SIRET d'un émetteur connu.

    Le XML Factur-X porte le SIREN de l'acheteur (schemeID 0002, 9 chiffres) ;
    le dashboard filtre par SIRET (14 chiffres). On rapproche donc l'identifiant
    du SIREN ou du SIRET des émetteurs configurés.
    """
    if not buyer_legal_id:
        return current_emitter()['siret']
    for entry in EMITTERS.values():
        emitter = entry['emitter']
        if buyer_legal_id in (emitter.get('siren'), emitter.get('siret')):
            return emitter['siret']
    return buyer_legal_id


@app.route('/api/dashboard/fetch-invoices', methods=['POST'])
def fetch_incoming_invoices():
    """Récupère les factures reçues depuis SuperPDP et les insère en base."""
    if CONFIG.get('is_db_pg') is not True or CONFIG.get('super_pdp_as_pa') is not True:
        return jsonify({'error': 'Fonctionnalité non activée'}), 403

    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute("SELECT pa_id FROM incoming_invoices WHERE pa_id IS NOT NULL")
            known_pa_ids = {row[0] for row in cursor.fetchall()}
    except Exception as e:
        print(f"[ERROR] fetch-invoices SELECT: {e}")
        return jsonify({'error': str(e)}), 500

    pdp_suffix = current_pdp_suffix()
    try:
        overviews = list_incoming_invoices(pdp_suffix)
    except Exception as e:
        print(f"[ERROR] fetch-invoices LIST: {e}")
        return jsonify({'error': str(e)}), 502

    now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _log_pa(f"[{now_ts}] FETCH-INVOICES ({current_emitter_id()}) — {len(overviews)} facture(s) reçue(s) chez SuperPDP")

    incoming_storage = Path(CONFIG.get('incoming_storage', './data/incoming-invoices'))
    incoming_storage.mkdir(parents=True, exist_ok=True)

    inserted = 0
    skipped = 0
    errors = 0

    for overview in overviews:
        pa_id = overview.get('id')
        if pa_id in known_pa_ids:
            skipped += 1
            continue

        try:
            detail = get_invoice_events(pa_id, pdp_suffix)
            en_invoice = detail.get('en_invoice') or {}
            number = en_invoice.get('number') or (overview.get('en_invoice') or {}).get('number', '')
            if not number:
                raise ValueError(f"Facture SuperPDP {pa_id} sans numéro")

            seller = en_invoice.get('seller') or {}
            buyer = en_invoice.get('buyer') or {}
            totals = en_invoice.get('totals') or {}

            company_name = seller.get('name', '')
            company_siret = _legal_id_value(seller.get('legal_registration_identifier'))
            recipient_siret = _resolve_recipient_siret(_legal_id_value(buyer.get('legal_registration_identifier')))
            invoice_date = en_invoice.get('issue_date')
            total_ttc = totals.get('total_with_vat')

            # Préfixe fournisseur : deux fournisseurs peuvent émettre le même numéro
            safe_num = re.sub(r'[^A-Za-z0-9._-]', '_', number)
            file_prefix = f"{company_siret or 'inconnu'}-{safe_num}"
            pdf_path = incoming_storage / f"facture-{file_prefix}.pdf"
            xml_path = incoming_storage / f"facturx-{file_prefix}.xml"

            download_invoice_file(pa_id, 'factur-x', str(pdf_path), pdp_suffix)
            download_invoice_file(pa_id, 'cii', str(xml_path), pdp_suffix)
            xml_content = xml_path.read_text(encoding='utf-8')

            with db_connection() as conn:
                was_inserted = insert_incoming_invoice(
                    conn, number, company_name, company_siret, recipient_siret,
                    xml_content, str(pdf_path), invoice_date, total_ttc, pa_id,
                )
                conn.commit()

            if was_inserted:
                known_pa_ids.add(pa_id)
                inserted += 1
            else:
                skipped += 1
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] FETCH  {number} (pa_id={pa_id}) — {'INSÉRÉE' if was_inserted else 'DÉJÀ EN BASE'} | fournisseur: {company_name}")
        except Exception as e:
            errors += 1
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] FETCH  pa_id={pa_id} — ERREUR: {e}")
            print(f"[WARNING] fetch-invoices pa_id={pa_id}: {e}")

    return jsonify({
        'fetched': len(overviews),
        'inserted': inserted,
        'skipped': skipped,
        'errors': errors,
    })


@app.route('/api/next-number')
def api_next_number():
    """Prochain numéro auto pour un type de document (prévisualisation step1)."""
    if not is_auto_numbering():
        return jsonify({'error': 'Numérotation auto désactivée'}), 404

    type_code = request.args.get('type_code', '380')
    try:
        with db_cursor() as (conn, _cursor):
            number = get_next_invoice_number(conn, type_code)
        session['next_invoice_number'] = number
        return jsonify({'next_invoice_number': number})
    except Exception as e:
        print(f"[ERROR] api_next_number: {e}")
        return jsonify({'error': str(e)}), 500


@app.route('/api/clients/count')
def count_clients():
    """Retourne le nombre de clients en base (requiert is_db_pg=True)."""
    if CONFIG.get('is_db_pg') is not True:
        return jsonify({'error': 'Base de données non activée'}), 404

    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute("SELECT COUNT(*) FROM client_metadata WHERE emitter_siret = %s",
                           (current_emitter_siret(),))
            count = cursor.fetchone()[0]
            return jsonify({'count': count})
    except Exception as e:
        print(f"[ERROR] Comptage clients: {e}")
        return jsonify({'count': 0, 'error': str(e)}), 500


@app.route('/invoice/step2')
def show_step2():
    """Affiche le formulaire step2 avec les données de step1."""
    invoice_data = session.get('invoice_data')

    if not invoice_data:
        return redirect(url_for('show_step1'))

    invoice = {
        **invoice_data,
        'type_label': TYPE_LABELS.get(invoice_data['type_code'], 'Facture'),
        'issue_date_display': format_date_display(invoice_data['issue_date']),
        'due_date_display': format_date_display(invoice_data['due_date']),
        'preceding_invoice_date_display': format_date_display(invoice_data.get('preceding_invoice_date', '')),
    }

    return render_template(
        'html/invoice_step2.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        invoice=invoice,
    )


def _sanitize_invoice_number(invoice_number: str) -> str:
    """Nettoie le numéro de facture pour l'utiliser dans un nom de fichier."""
    return re.sub(r'[^\w\-]', '_', invoice_number)


def save_to_storage(content, invoice_number: str, storage_type: str) -> str:
    """Sauvegarde un fichier (xml ou pdf) dans le répertoire de stockage."""
    config_key = f'{storage_type}_storage'
    defaults = {'xml': './data/factures-xml', 'pdf': './data/factures-pdf'}
    storage_dir = CONFIG.get(config_key, defaults[storage_type])

    safe_number = _sanitize_invoice_number(invoice_number)
    filename = f"{safe_number}.{storage_type}"
    filepath = Path(storage_dir) / filename

    if storage_type == 'xml':
        with open(filepath, 'w', encoding='utf-8') as f:
            f.write(content)
    else:
        with open(filepath, 'wb') as f:
            f.write(content)

    print(f"[OK] {storage_type.upper()} sauvegardé: {filepath}")
    return str(filepath)


@app.route('/invoice', methods=['POST'])
def generate_invoice():
    """Génère le fichier PDF Factur-X complet (PDF + XML embarqué)."""
    invoice_data = session.get('invoice_data')

    if not invoice_data:
        return jsonify({
            'success': False,
            'errors': [{'field': '_form', 'message': 'Session expirée, veuillez recommencer'}]
        }), 400

    lines = parse_lines_from_form(request.form)
    errors = validate_step2(lines)

    if errors:
        return jsonify({'success': False, 'errors': errors}), 400

    # Émetteur courant (sélectionné sur le dashboard)
    emitter = current_emitter()
    emitter_logo = current_logo_path()

    try:
        auto_num = is_auto_numbering()

        # Calculer les totaux avant la génération pour disposer de total_ttc
        invoice_totals = calculate_invoice_totals(lines)
        total_ttc_value = float(invoice_totals['total_ttc'])

        try:
            # Si numérotation auto : ouvrir connexion, lock table, calcul du numéro
            if auto_num:
                with db_connection() as conn:
                    cursor = conn.cursor()
                    cursor.execute("LOCK TABLE sent_invoices IN EXCLUSIVE MODE")
                    cursor.close()
                    invoice_data['invoice_number'] = get_next_invoice_number(conn, invoice_data.get('type_code', '380'))
                    session['invoice_data'] = invoice_data

                    # Génération dans la transaction (le lock empêche les doublons)
                    full_data = {
                        'emitter': emitter,
                        'invoice': invoice_data,
                        'lines': lines,
                    }
                    pdf_bytes = generate_invoice_pdf(full_data, logo_path=emitter_logo)
                    xml_content = generate_facturx_xml(full_data)
                    facturx_pdf_bytes = generate_from_binary(
                        pdf_file=pdf_bytes,
                        xml=xml_content.encode('utf-8'),
                        flavor='factur-x',
                        level='en16931',
                        check_xsd=True,
                        pdf_metadata={
                            'author': emitter['name'],
                            'title': f"Facture {invoice_data['invoice_number']}",
                            'subject': 'Facture électronique Factur-X',
                        }
                    )
                    xml_filepath = save_to_storage(xml_content, invoice_data['invoice_number'], 'xml')
                    pdf_filepath = save_to_storage(facturx_pdf_bytes, invoice_data['invoice_number'], 'pdf')

                    insert_sent_invoice(
                        conn,
                        invoice_num=invoice_data['invoice_number'],
                        company_name=invoice_data['recipient_name'],
                        company_siret=invoice_data['recipient_siret'],
                        xml_content=xml_content,
                        pdf_path=pdf_filepath,
                        invoice_date=invoice_data['issue_date'],
                        total_ttc=total_ttc_value,
                        emitter_siret=emitter['siret'],
                    )
                    conn.commit()
                    print(f"[OK] Facture {invoice_data['invoice_number']} insérée en base")
            else:
                # Pas de numérotation auto : génération simple
                full_data = {
                    'emitter': emitter,
                    'invoice': invoice_data,
                    'lines': lines,
                }
                pdf_bytes = generate_invoice_pdf(full_data, logo_path=emitter_logo)
                xml_content = generate_facturx_xml(full_data)
                facturx_pdf_bytes = generate_from_binary(
                    pdf_file=pdf_bytes,
                    xml=xml_content.encode('utf-8'),
                    flavor='factur-x',
                    level='en16931',
                    check_xsd=True,
                    pdf_metadata={
                        'author': emitter['name'],
                        'title': f"Facture {invoice_data['invoice_number']}",
                        'subject': 'Facture électronique Factur-X',
                    }
                )
                xml_filepath = save_to_storage(xml_content, invoice_data['invoice_number'], 'xml')
                pdf_filepath = save_to_storage(facturx_pdf_bytes, invoice_data['invoice_number'], 'pdf')

        except Exception as e:
            print(f"[ERROR] Échec de la génération Factur-X: {e}")
            return jsonify({
                'success': False,
                'errors': [{'field': '_form', 'message': f'Erreur lors de la génération: {str(e)}'}]
            }), 500

        # Insérer en base si is_db_pg activé (sans auto_num, l'insertion auto_num est déjà faite)
        db_status = 'non_applicable'
        if auto_num:
            db_status = 'ok'
        elif CONFIG.get('is_db_pg') is True:
            try:
                with db_cursor(commit=True) as (db_conn, _cursor):
                    insert_sent_invoice(
                        db_conn,
                        invoice_num=invoice_data['invoice_number'],
                        company_name=invoice_data['recipient_name'],
                        company_siret=invoice_data['recipient_siret'],
                        xml_content=xml_content,
                        pdf_path=pdf_filepath,
                        invoice_date=invoice_data['issue_date'],
                        total_ttc=total_ttc_value,
                        emitter_siret=emitter['siret'],
                    )
                print(f"[OK] Facture {invoice_data['invoice_number']} insérée en base")
                db_status = 'ok'
            except Exception as e:
                print(f"[WARNING] Échec de l'insertion en base: {e}")
                db_status = 'erreur'

        # Construire le récapitulatif en session
        def _fmt(value):
            return str(Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))

        safe_number = _sanitize_invoice_number(invoice_data['invoice_number'])
        pdf_filename = f"{safe_number}.pdf"
        xml_filename = f"{safe_number}.xml"

        summary_lines = []
        for line in lines:
            lt = calculate_line_totals(line)
            vat_display = str(lt['vat_rate'])
            if lt['vat_category'] != 'S':
                vat_display += f" ({lt['vat_category']})"
            summary_lines.append({
                'description': line['description'],
                'quantity': str(lt['quantity']),
                'unit_price': _fmt(lt['unit_price']),
                'vat_rate': vat_display,
                'net_ht': _fmt(lt['net_ht']),
                'discount_amount': _fmt(lt['discount_amount']),
            })

        vat_breakdown = []
        for rate_key in sorted(invoice_totals['vat_breakdown'].keys(), key=lambda k: invoice_totals['vat_breakdown'][k]['rate'], reverse=True):
            info = invoice_totals['vat_breakdown'][rate_key]
            rate_display = str(info['rate'])
            if info.get('vat_category', 'S') != 'S':
                rate_display += f" ({info['vat_category']})"
            vat_breakdown.append({
                'rate': rate_display,
                'base_ht': _fmt(info['base_ht']),
                'vat_amount': _fmt(info['vat_amount']),
            })

        session['invoice_summary'] = {
            'invoice_number': invoice_data['invoice_number'],
            'type_code': invoice_data['type_code'],
            'type_label': TYPE_LABELS.get(invoice_data['type_code'], 'Facture'),
            'currency_code': invoice_data.get('currency_code', 'EUR'),
            'issue_date': format_date_display(invoice_data['issue_date']),
            'due_date': format_date_display(invoice_data.get('due_date', '')),
            'preceding_invoice_number': invoice_data.get('preceding_invoice_number', ''),
            'preceding_invoice_date': format_date_display(invoice_data.get('preceding_invoice_date', '')),
            'payment_terms': invoice_data.get('payment_terms', ''),
            'recipient_name': invoice_data['recipient_name'],
            'recipient_siret': invoice_data['recipient_siret'],
            'emitter_name': emitter['name'],
            'emitter_siret': emitter['siret'],
            'lines': summary_lines,
            'total_ht': _fmt(invoice_totals['total_ht']),
            'total_vat': _fmt(invoice_totals['total_vat']),
            'total_ttc': _fmt(invoice_totals['total_ttc']),
            'vat_breakdown': vat_breakdown,
            'pdf_filename': pdf_filename,
            'xml_filename': xml_filename,
            'db_status': db_status,
        }

        return jsonify({'success': True, 'redirect': '/invoice/step3'})
    except Exception as e:
        print(f"[ERROR] Erreur inattendue lors de la génération: {e}")
        return jsonify({
            'success': False,
            'errors': [{'field': '_form', 'message': f'Erreur inattendue: {str(e)}'}]
        }), 500


@app.route('/invoice/step3')
def show_step3():
    """Affiche la page récapitulative après génération."""
    summary = session.get('invoice_summary')
    if not summary:
        return redirect(url_for('index'))

    return render_template(
        'html/invoice_step3.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        summary=summary,
    )


@app.route('/invoice/download-pdf')
def download_pdf():
    """Sert le PDF Factur-X depuis le répertoire de stockage."""
    summary = session.get('invoice_summary')
    if not summary:
        return redirect(url_for('index'))

    pdf_storage = CONFIG.get('pdf_storage', './data/factures-pdf')
    filename = summary['pdf_filename']

    return send_from_directory(os.path.abspath(pdf_storage), filename, as_attachment=True)


@app.route('/invoice/new')
def new_invoice():
    """Vide la session (sauf l'émetteur sélectionné) et redirige vers step1."""
    emitter_id = session.get('emitter_id')
    session.clear()
    if emitter_id:
        session['emitter_id'] = emitter_id
    return redirect(url_for('show_step1'))


@app.route('/send-to-pa')
def send_to_pa():
    """Affiche la page d'envoi groupé des factures PENDING vers la PA."""
    if CONFIG.get('is_db_pg') is not True or CONFIG.get('super_pdp_as_pa') is not True:
        return redirect(url_for('dashboard'))

    emitter_siret = current_emitter()['siret']

    try:
        with db_cursor() as (_conn, cursor):
            cursor.execute(
                """SELECT invoice_num, company_name, invoice_date, total_ttc, pdf_path
                   FROM sent_invoices
                   WHERE sent_status = 'PENDING' AND emitter_siret = %s
                   ORDER BY created_at ASC""",
                (emitter_siret,),
            )
            columns = [desc[0] for desc in cursor.description]
            rows = cursor.fetchall()
            invoices = []
            for row in rows:
                inv = dict(zip(columns, row))
                if inv.get('invoice_date'):
                    inv['invoice_date'] = str(inv['invoice_date'])
                if inv.get('total_ttc') is not None:
                    inv['total_ttc'] = float(inv['total_ttc'])
                invoices.append(inv)
    except Exception as e:
        print(f"[ERROR] Chargement factures PENDING: {e}")
        invoices = []

    return render_template(
        'html/send_to_pa.html',
        logo_path=get_logo_url(),
        emitter=current_emitter(),
        invoices=invoices,
    )


@app.route('/api/send-to-pa', methods=['POST'])
def api_send_to_pa():
    """Envoie les factures sélectionnées vers la PA SuperPDP."""
    if CONFIG.get('is_db_pg') is not True or CONFIG.get('super_pdp_as_pa') is not True:
        return jsonify({'error': 'Fonctionnalité non activée'}), 403

    data = request.get_json()
    if not data or not data.get('invoice_nums'):
        return jsonify({'error': 'Aucune facture sélectionnée'}), 400

    invoice_nums = data['invoice_nums']
    emitter_siret = current_emitter()['siret']
    results = []

    pdp_suffix = current_pdp_suffix()
    # Loguer le token Bearer (tronqué) et sa validité
    try:
        token_data = get_cached_pdp_token(pdp_suffix)
        token_short = token_data['access_token'][-6:]
        fetched_at = token_data.get('fetched_at', 0)
        expires_in = token_data.get('expires_in', 0)
        expiry_time = datetime.fromtimestamp(fetched_at + expires_in).strftime('%H:%M:%S')
        now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        _log_pa(f"[{now_ts}] TOKEN Bearer ...{token_short} — valide jusqu'à {expiry_time}")
    except Exception as e:
        now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        _log_pa(f"[{now_ts}] TOKEN ERROR — {e}")

    for num in invoice_nums:
        now = datetime.now().isoformat()
        try:
            with db_cursor() as (_conn, cursor):
                cursor.execute(
                    "SELECT pdf_path FROM sent_invoices WHERE invoice_num = %s AND sent_status = 'PENDING' AND emitter_siret = %s",
                    (num, emitter_siret),
                )
                row = cursor.fetchone()

            if not row:
                results.append({'invoice_num': num, 'status': 'error', 'message': 'Facture introuvable ou déjà envoyée'})
                continue

            pdf_path = row[0]
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] ENVOI {num}")
            response = send_facturx_to_pdp(pdf_path, pdp_suffix)
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] REPONSE {json.dumps(response, ensure_ascii=False)}")

            if 'error' in response or response.get('http_status_code', 200) >= 400:
                error_msg = response.get('error', response.get('message', str(response)))
                update_invoice_sent_error(num, str(error_msg), now)
                _log_pa(f"[{now_ts}] ERROR {num} — {error_msg}")
                results.append({'invoice_num': num, 'status': 'error', 'message': str(error_msg)})
            else:
                sent_at = response.get('created_at', now)
                pa_id = response.get('id')
                update_invoice_sent_ok(num, sent_at, pa_id)
                _log_pa(f"[{now_ts}] OK    {num} — Envoyée avec succès (pa_id={pa_id})")
                results.append({'invoice_num': num, 'status': 'ok', 'message': 'Envoyée avec succès'})

        except Exception as e:
            print(f"[ERROR] Envoi facture {num}: {e}")
            now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            _log_pa(f"[{now_ts}] ERROR {num} — {e}")
            try:
                update_invoice_sent_error(num, str(e), now)
            except Exception:
                pass
            results.append({'invoice_num': num, 'status': 'error', 'message': str(e)})

    return jsonify({'results': results})


@app.route('/api/shutdown', methods=['POST'])
def shutdown():
    """Termine la session et éteint le serveur."""
    now_ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    _log_pa(f"[{now_ts}] Session terminée par {os.getlogin()}")
    _log_pa('*' * 90)
    func = request.environ.get('werkzeug.server.shutdown')
    if func is not None:
        func()
        return jsonify({'message': 'Serveur arrêté'}), 200
    # Fallback : os._exit pour les versions récentes de Werkzeug
    os._exit(0)


if __name__ == '__main__':
    # Valider la configuration au démarrage
    validate_startup_config()
    app.run(debug=True, port=5000)
