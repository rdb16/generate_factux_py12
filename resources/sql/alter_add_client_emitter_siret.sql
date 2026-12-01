-- ============================================================
-- Migration : rattacher chaque fiche client à un compte émetteur
-- A lancer une fois : psql -v ON_ERROR_STOP=1 -f resources/sql/alter_add_client_emitter_siret.sql
-- ============================================================
-- Ajoute client_metadata.emitter_siret : SIRET du compte (fichier .conf)
-- propriétaire de la fiche. Les comptes ne sont pas en base : pas de clé
-- étrangère, comme sent_invoices.emitter_siret.
--
-- Répartition des fiches existantes :
--   - facultatif : les clients propres à un autre compte -> ce compte
--     (exemple commenté plus bas, à adapter avant de lancer le script)
--   - les autres                      -> Burger Queen (00000000200000),
--     compte par défaut
--   - copie des fiches Burger Queen   -> Tricatel (00000000100001),
--     sauf la fiche Tricatel elle-même (un compte ne se facture pas)
--
-- Le SIRET et l'identifiant Peppol deviennent uniques par compte, et non
-- plus dans toute la table : un même client peut exister dans deux comptes.
-- ============================================================

BEGIN;

ALTER TABLE client_metadata
    ADD COLUMN IF NOT EXISTS emitter_siret VARCHAR(14);

-- Facultatif : rattacher d'abord à leur compte les clients qui lui sont
-- propres ; ils ne vont alors ni à Burger Queen ni dans la copie pour
-- Tricatel. Exemple à adapter, puis décommenter :
-- UPDATE client_metadata
--     SET emitter_siret = '<SIRET du compte>'
--     WHERE emitter_siret IS NULL AND recipient_siret IN ('<SIRET du client>');

UPDATE client_metadata
    SET emitter_siret = '00000000200000'
    WHERE emitter_siret IS NULL;

ALTER TABLE client_metadata
    ALTER COLUMN emitter_siret SET NOT NULL;

-- Unicité globale remplacée par une unicité par compte
ALTER TABLE client_metadata DROP CONSTRAINT IF EXISTS client_metadata_recipient_siret_key;
ALTER TABLE client_metadata DROP CONSTRAINT IF EXISTS client_metadata_recipient_pepol_key;
DROP INDEX IF EXISTS idx_client_metadata_siret;

DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'client_metadata_emitter_siret_key') THEN
        ALTER TABLE client_metadata
            ADD CONSTRAINT client_metadata_emitter_siret_key UNIQUE (emitter_siret, recipient_siret);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'client_metadata_emitter_pepol_key') THEN
        ALTER TABLE client_metadata
            ADD CONSTRAINT client_metadata_emitter_pepol_key UNIQUE (emitter_siret, recipient_pepol);
    END IF;
END $$;

-- Copie des clients de test de Burger Queen pour Tricatel
INSERT INTO client_metadata (
    emitter_siret, recipient_name, cie_legal_form, recipient_siret, recipient_pepol,
    recipient_vat_number, recipient_address, recipient_postal_code, recipient_city,
    recipient_country_code
)
SELECT '00000000100001', c.recipient_name, c.cie_legal_form, c.recipient_siret, c.recipient_pepol,
       c.recipient_vat_number, c.recipient_address, c.recipient_postal_code, c.recipient_city,
       c.recipient_country_code
FROM client_metadata c
WHERE c.emitter_siret = '00000000200000'
  AND c.recipient_siret <> '00000000100001'
ON CONFLICT DO NOTHING;

COMMIT;
