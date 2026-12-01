"""
Tests de la barre latérale de navigation (resources/templates/html/_sidebar.html).
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import app as app_module  # noqa: E402
from app import app  # noqa: E402


@pytest.fixture
def client():
    app.config['TESTING'] = True
    return app.test_client()


@pytest.fixture
def no_db(monkeypatch):
    """Configuration sans PostgreSQL : aucune page n'interroge la base."""
    monkeypatch.setitem(app_module.CONFIG, 'is_db_pg', False)


def test_sidebar_entries(client):
    html = client.get('/clients/new').get_data(as_text=True)

    assert 'class="sidebar"' in html
    for label in ('Tableau de bord', 'Créer une facture/avoir', 'Envoyer vers PA',
                  'Vérifier les validations', 'Récupérer les documents reçus',
                  'Liste des clients', 'Ajouter un client', 'Terminer la session'):
        assert label in html, f'Entrée manquante : {label}'
    assert 'href="/clients/new" class="nav-item active"' in html


def test_emitter_switch_outside_invoice_entry(client):
    html = client.get('/clients/new').get_data(as_text=True)
    has_select = 'id="navEmitterSelect"' in html
    assert has_select == (len(app_module.EMITTERS) > 1)


def test_emitter_locked_during_invoice_entry(client, no_db):
    html = client.get('/invoice/step1').get_data(as_text=True)

    assert 'id="navEmitterSelect"' not in html
    assert 'href="/invoice/new" class="nav-item active"' in html


def test_sidebar_without_db(client, no_db):
    html = client.get('/invoice/step1').get_data(as_text=True)

    assert 'href="/clients"' not in html
    assert 'href="/dashboard"' not in html
    assert 'href="/send-to-pa"' not in html
    assert 'title="Requiert PostgreSQL (is_db_pg)">Liste des clients' in html
    assert 'Terminer la session' in html
