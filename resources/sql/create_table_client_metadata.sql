-- Base k_factur_x dans PG 16
-- Métadonnées client nécessaires à l'émission d'une Factur-X
-- Chaque fiche appartient à un compte émetteur (emitter_siret, SIRET du
-- fichier .conf) ; SIRET et Peppol sont uniques par compte.

CREATE TABLE IF NOT EXISTS client_metadata (
    id                  SERIAL                   PRIMARY KEY,
    emitter_siret       VARCHAR(14)              NOT NULL,
    recipient_name      VARCHAR(255)             NOT NULL,
    cie_legal_form      VARCHAR(20),
    recipient_siret     VARCHAR(14)              NOT NULL,
    recipient_pepol     VARCHAR(32)              NOT NULL,
    recipient_vat_number VARCHAR(20),
    recipient_address   VARCHAR(500),
    recipient_postal_code VARCHAR(10),
    recipient_city      VARCHAR(100),
    recipient_country_code VARCHAR(2)            NOT NULL DEFAULT 'FR',
    created_at          TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    updated_at          TIMESTAMP WITH TIME ZONE DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT client_metadata_emitter_siret_key UNIQUE (emitter_siret, recipient_siret),
    CONSTRAINT client_metadata_emitter_pepol_key UNIQUE (emitter_siret, recipient_pepol)
);

CREATE INDEX IF NOT EXISTS idx_client_metadata_name
    ON client_metadata (recipient_name);
