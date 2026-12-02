-- NX-036: Nachweis des abgerechneten Betrags. Idempotent. Als Superuser VOR dem Deploy ausfuehren
-- (der neue Code liest projects.invoice_evidence_json bei jeder Ergebnisberechnung).
-- Bestehende Werte bleiben unveraendert und erscheinen als "ohne Nachweis".
ALTER TABLE projects ADD COLUMN IF NOT EXISTS invoice_evidence_json JSON;
