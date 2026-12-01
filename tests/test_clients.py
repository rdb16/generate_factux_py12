"""
Tests de la gestion des fiches clients (page Clients et routes /api/clients).

La base PostgreSQL est remplacée par un faux curseur : aucun test n'écrit
dans une vraie base.
"""

import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

import app as app_module  # noqa: E402
from app import app, validate_client, read_client_form  # noqa: E402


SIRET = '12345678901234'

# Compte courant par défaut (Burger Queen) et compte SNTP Capitalisation
BQ = app_module.EMITTERS[app_module.DEFAULT_EMITTER_ID]['emitter']['siret']
SNTP = app_module.EMITTERS['sntp']['emitter']['siret']

VALID_CLIENT = {
    'recipient_name': 'Client Test SARL',
    'cie_legal_form': 'SARL',
    'recipient_siret': SIRET,
    'recipient_pepol': '',
    'recipient_vat_number': 'FR12345678901',
    'recipient_address': '10 rue de la République',
    'recipient_postal_code': '75001',
    'recipient_city': 'Paris',
    'recipient_country_code': 'FR',
}


class FakeCursor:
    """Curseur qui enregistre les requêtes et rend les résultats prévus,
    dans l'ordre des appels à fetchone/fetchall."""

    def __init__(self, results, description=None):
        self.results = list(results)
        self.executed = []
        self.description = description

    def execute(self, sql, params=None):
        self.executed.append((' '.join(sql.split()), params))

    def fetchone(self):
        return self.results.pop(0)

    def fetchall(self):
        return self.results.pop(0)

    def sql(self, keyword):
        """Requêtes exécutées commençant par ce mot-clé SQL."""
        return [(s, p) for s, p in self.executed if s.upper().startswith(keyword)]


@pytest.fixture
def fake_db(monkeypatch):
    """Remplace db_cursor ; renvoie une fonction qui installe les résultats."""
    state = {'cursor': None, 'committed': False}

    def install(results, description=None):
        cursor = FakeCursor(results, description)
        state['cursor'] = cursor

        @contextmanager
        def fake_db_cursor(commit=False):
            yield None, cursor
            if commit:
                state['committed'] = True

        monkeypatch.setattr(app_module, 'db_cursor', fake_db_cursor)
        return cursor

    install.state = state
    return install


@pytest.fixture
def client():
    app.config['TESTING'] = True
    return app.test_client()


# --- Validation ------------------------------------------------------------

def test_validate_client_ok():
    assert validate_client(read_client_form(VALID_CLIENT), creating=True) == []


def test_validate_client_errors():
    data = read_client_form({**VALID_CLIENT, 'recipient_name': ' ', 'recipient_siret': '123',
                             'recipient_pepol': 'abc', 'cie_legal_form': 'X' * 21,
                             'recipient_country_code': 'US'})
    fields = {e['field'] for e in validate_client(data, creating=True)}
    assert fields == {'recipient_name', 'recipient_siret', 'recipient_pepol',
                      'cie_legal_form', 'recipient_country_code'}


def test_validate_client_siret_ignored_on_update():
    data = read_client_form({**VALID_CLIENT, 'recipient_siret': ''})
    assert validate_client(data, creating=False) == []


# --- Création --------------------------------------------------------------

def test_create_client(client, fake_db):
    cursor = fake_db([[], (42,)])  # aucun conflit, puis id créé
    resp = client.post('/api/clients', data=VALID_CLIENT)

    assert resp.status_code == 201
    assert resp.get_json() == {'success': True, 'id': 42}
    (_sql, conflict_params), = cursor.sql('SELECT')
    assert conflict_params[0] == BQ, 'Doublons cherchés dans le compte courant'
    (_sql, params), = cursor.sql('INSERT')
    assert params[0] == BQ, 'Fiche rattachée au compte courant'
    assert params[3] == SIRET
    assert params[4] == SIRET, 'Peppol par défaut : le SIRET'
    assert fake_db.state['committed'] is True


def test_create_client_invalid(client, fake_db):
    cursor = fake_db([])
    resp = client.post('/api/clients', data={**VALID_CLIENT, 'recipient_siret': '123'})

    assert resp.status_code == 400
    assert [e['field'] for e in resp.get_json()['errors']] == ['recipient_siret']
    assert cursor.executed == []


def test_create_client_duplicate_siret(client, fake_db):
    cursor = fake_db([[(SIRET, SIRET)]])
    resp = client.post('/api/clients', data=VALID_CLIENT)

    assert resp.status_code == 409
    fields = {e['field'] for e in resp.get_json()['errors']}
    assert 'recipient_siret' in fields
    assert cursor.sql('INSERT') == []


# --- Modification ----------------------------------------------------------

def test_update_client_keeps_siret(client, fake_db):
    cursor = fake_db([(SIRET,), []])  # SIRET en base, aucun conflit
    form = {**VALID_CLIENT, 'recipient_siret': '99999999999999',
            'recipient_address': '5 avenue Foch'}
    resp = client.put('/api/clients/7', data=form)

    assert resp.status_code == 200
    (sql, params), = cursor.sql('UPDATE')
    assert 'recipient_siret' not in sql, 'Le SIRET ne doit jamais être modifié'
    assert 'updated_at = now()' in sql
    assert '5 avenue Foch' in params
    assert '99999999999999' not in params
    assert params[-2:] == (7, BQ), 'Seule une fiche du compte courant est modifiée'
    assert SIRET in params, 'Peppol vide : reprend le SIRET en base'
    assert cursor.sql('SELECT')[0][1] == (7, BQ)


def test_update_client_not_found(client, fake_db):
    cursor = fake_db([None])
    resp = client.put('/api/clients/7', data=VALID_CLIENT)

    assert resp.status_code == 404
    assert cursor.sql('UPDATE') == []


def test_update_client_duplicate_pepol(client, fake_db):
    cursor = fake_db([(SIRET,), [('55555555555555', '111111111')]])
    resp = client.put('/api/clients/7', data={**VALID_CLIENT, 'recipient_pepol': '111111111'})

    assert resp.status_code == 409
    assert [e['field'] for e in resp.get_json()['errors']] == ['recipient_pepol']
    assert cursor.sql('UPDATE') == []


# --- Suppression -----------------------------------------------------------

def test_delete_client(client, fake_db):
    cursor = fake_db([('Client Test SARL', SIRET)])
    resp = client.delete('/api/clients/7')

    assert resp.status_code == 200
    (_sql, params), = cursor.sql('DELETE')
    assert params == (7, BQ), 'Seule une fiche du compte courant est supprimée'
    assert fake_db.state['committed'] is True


def test_delete_client_not_found(client, fake_db):
    fake_db([None])
    resp = client.delete('/api/clients/7')
    assert resp.status_code == 404


# --- Pages -----------------------------------------------------------------

def test_clients_page_lists_clients(client, fake_db):
    columns = ['id', 'recipient_name', 'cie_legal_form', 'recipient_siret',
               'recipient_postal_code', 'recipient_city', 'recipient_country_code', 'updated_at']
    rows = [(7, 'Client Test', 'SARL', SIRET, '75001', 'Paris', 'FR', datetime(2026, 12, 1))]
    cursor = fake_db([rows], description=[(c,) for c in columns])
    resp = client.get('/clients?ok=updated')

    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'Client Test' in html
    assert '/clients/7/edit' in html
    assert '01/12/2026' in html
    assert 'Fiche client mise à jour.' in html
    assert cursor.sql('SELECT')[0][1] == (BQ,)


def test_edit_page_siret_readonly(client, fake_db):
    columns = ['id', *app_module.CLIENT_FIELDS]
    row = (7, *(VALID_CLIENT[f] for f in app_module.CLIENT_FIELDS))
    cursor = fake_db([row], description=[(c,) for c in columns])
    resp = client.get('/clients/7/edit')

    assert resp.status_code == 200
    assert cursor.sql('SELECT')[0][1] == (7, BQ)
    html = resp.get_data(as_text=True)
    assert 'name="recipient_siret"' not in html, 'SIRET non envoyé en modification'
    assert f'value="{SIRET}" readonly' in html
    assert 'data-action="/api/clients/7"' in html


def test_edit_page_not_found(client, fake_db):
    fake_db([None], description=[('id',)])
    resp = client.get('/clients/7/edit')
    assert resp.status_code == 404


def test_new_client_page(client):
    resp = client.get('/clients/new')
    assert resp.status_code == 200
    assert 'name="recipient_siret"' in resp.get_data(as_text=True)


# --- Clients par compte ----------------------------------------------------

def test_clients_scoped_to_selected_account(client, fake_db):
    """Après sélection du compte SNTP, la liste ne lit que ses clients."""
    with client.session_transaction() as sess:
        sess['emitter_id'] = 'sntp'
    cursor = fake_db([[]], description=[('id',)])
    resp = client.get('/clients')

    assert resp.status_code == 200
    assert cursor.sql('SELECT')[0][1] == (SNTP,)


def test_search_scoped_to_account(client, fake_db):
    cursor = fake_db([[]], description=[('id',)])
    resp = client.get('/api/clients/search?q=dupont')

    assert resp.status_code == 200
    assert cursor.sql('SELECT')[0][1] == (BQ, '%dupont%', '%dupont%')


def test_count_scoped_to_account(client, fake_db):
    cursor = fake_db([(3,)])
    resp = client.get('/api/clients/count')

    assert resp.get_json() == {'count': 3}
    assert cursor.sql('SELECT')[0][1] == (BQ,)


def test_step1_new_client_saved_in_account(client, fake_db, monkeypatch):
    """Le client créé depuis l'étape 1 est rattaché au compte courant."""
    monkeypatch.setitem(app_module.CONFIG, 'is_num_facturx_auto', False)
    cursor = fake_db([])
    data = {**VALID_CLIENT, 'recipient_legal_form': 'SARL', 'save_new_client': '1',
            'invoice_number': 'TEST-001', 'type_code': '380', 'currency_code': 'EUR',
            'issue_date': '2026-12-01', 'due_date': '2026-12-31'}
    resp = client.post('/invoice/step1', data=data)

    assert resp.status_code == 200
    (_sql, params), = cursor.sql('INSERT')
    assert params[0] == BQ
