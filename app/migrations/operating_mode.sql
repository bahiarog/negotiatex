-- NX-030: Test- und Produktivbetrieb. Idempotent. Als Superuser (negotiatex) VOR dem Deploy ausfuehren:
-- der neue Code liest tenants.live_mode und projects.force_test bei jedem Mailentwurf.
-- Alle bestehenden Mandanten und Vorhaben bleiben im Testbetrieb (Standard false).

ALTER TABLE tenants  ADD COLUMN IF NOT EXISTS live_mode  BOOLEAN NOT NULL DEFAULT false;
ALTER TABLE projects ADD COLUMN IF NOT EXISTS force_test BOOLEAN NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS tenant_mode_changes (
  id               UUID PRIMARY KEY,
  tenant_id        UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  project_id       UUID REFERENCES projects(id) ON DELETE SET NULL,
  scope            VARCHAR(20) NOT NULL,
  live             BOOLEAN NOT NULL,
  previous_live    BOOLEAN NOT NULL,
  reason           TEXT NOT NULL,
  changed_by       VARCHAR(100) NOT NULL,
  changed_by_email VARCHAR(255),
  created_at       TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_tenant_mode_changes_tenant_id ON tenant_mode_changes (tenant_id);

-- Protokoll: fuer die Anwendung nur lesen und anlegen (wie die Freigaben, NX-033).
-- Keine RLS: Der Plattform-Admin schreibt fuer fremde Mandanten; Lesen fuer Kunden filtert der Code nach tenant_id.
REVOKE UPDATE, DELETE, TRUNCATE ON tenant_mode_changes FROM negotiatex_app;
GRANT SELECT, INSERT ON tenant_mode_changes TO negotiatex_app;
