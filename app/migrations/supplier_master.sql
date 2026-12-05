-- NX-035: Lieferantenstamm nach Zuschlag, Bankdaten im Vier-Augen-Prinzip. Idempotent.
-- Als Superuser VOR dem Deploy ausfuehren (der neue Code liest die neuen Spalten von suppliers_v2).

ALTER TABLE suppliers_v2 ADD COLUMN IF NOT EXISTS bank_data_entered_by VARCHAR(100);
ALTER TABLE suppliers_v2 ADD COLUMN IF NOT EXISTS bank_data_entered_at TIMESTAMP;
ALTER TABLE suppliers_v2 ADD COLUMN IF NOT EXISTS bank_data_verified_by VARCHAR(100);
ALTER TABLE suppliers_v2 ADD COLUMN IF NOT EXISTS bank_data_editors JSON;

CREATE TABLE IF NOT EXISTS supplier_master_events (
  id          UUID PRIMARY KEY,
  tenant_id   UUID NOT NULL REFERENCES tenants(id) ON DELETE CASCADE,
  supplier_id UUID NOT NULL REFERENCES suppliers_v2(id) ON DELETE CASCADE,
  project_id  UUID REFERENCES projects(id) ON DELETE SET NULL,
  action      VARCHAR(40) NOT NULL,
  field       VARCHAR(60),
  old_value   VARCHAR(500),
  new_value   VARCHAR(500),
  note        TEXT,
  actor       VARCHAR(100) NOT NULL,
  created_at  TIMESTAMP NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS ix_supplier_master_events_tenant_id ON supplier_master_events (tenant_id);
CREATE INDEX IF NOT EXISTS ix_supplier_master_events_supplier_id ON supplier_master_events (supplier_id);
CREATE INDEX IF NOT EXISTS ix_supplier_master_events_project_id ON supplier_master_events (project_id);

-- Mandantentrennung wie alle Fachtabellen
ALTER TABLE supplier_master_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE supplier_master_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_isolation ON supplier_master_events;
CREATE POLICY tenant_isolation ON supplier_master_events
  USING (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid);

-- Protokoll: fuer die Anwendung nur lesen und anlegen
REVOKE UPDATE, DELETE, TRUNCATE ON supplier_master_events FROM negotiatex_app;
GRANT SELECT, INSERT ON supplier_master_events TO negotiatex_app;
