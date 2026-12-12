-- Job-local normalized inputs are not Silver and cannot be selected by a reindex.
-- Promotion, resolution, Gold and the terminal job record commit together.
CREATE TABLE IF NOT EXISTS catalog_import_stage (
    job_id UUID NOT NULL REFERENCES catalog_job(job_id) ON DELETE CASCADE,
    record_ref TEXT NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (job_id, record_ref)
);

-- Preserve the observation's original dataset/revision while recording every dataset
-- that supplies the same current value. No-change imports must not erase provenance
-- or create observation/Gold churn. Evidence is promoted in the publication transaction.
CREATE TABLE IF NOT EXISTS catalog_observation_dataset (
    observation_id BIGINT NOT NULL REFERENCES plant_property_observation(observation_id),
    dataset_id UUID NOT NULL REFERENCES dataset(dataset_id),
    job_id UUID REFERENCES catalog_job(job_id),
    PRIMARY KEY (observation_id, dataset_id)
);
CREATE INDEX IF NOT EXISTS catalog_observation_dataset_dataset_idx
    ON catalog_observation_dataset (dataset_id);
INSERT INTO catalog_observation_dataset (observation_id, dataset_id)
    SELECT observation_id, dataset_id FROM plant_property_observation WHERE dataset_id IS NOT NULL
    ON CONFLICT DO NOTHING;

-- Enforce the publication lock even for Silver writers that do not call the Python
-- helper. BEFORE STATEMENT takes it before row locks, avoiding inverted lock order.
CREATE OR REPLACE FUNCTION catalog_lock_silver() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(1128354881); -- 0x43415441
    RETURN NULL;
END;
$$;
DO $$
DECLARE table_name TEXT;
BEGIN
    FOREACH table_name IN ARRAY ARRAY['plant', 'taxon', 'plant_name', 'plant_external_id',
        'plant_distribution', 'plant_property_observation', 'catalog_observation_dataset', 'data_source', 'dataset']
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname = 'catalog_silver_lock'
                       AND tgrelid = table_name::regclass) THEN
            EXECUTE format('CREATE TRIGGER catalog_silver_lock BEFORE INSERT OR UPDATE OR DELETE ON %I '
                           'FOR EACH STATEMENT EXECUTE FUNCTION catalog_lock_silver()', table_name);
        END IF;
    END LOOP;
END;
$$;
CREATE INDEX IF NOT EXISTS observation_revision_idx ON plant_property_observation
    (source_id, external_id, plant_id, property_code, revision DESC)
    WHERE contribution_id IS NULL;
CREATE INDEX IF NOT EXISTS catalog_version_job_idx ON catalog_version (job_id) WHERE job_id IS NOT NULL;

INSERT INTO catalog_schema_info (key, value) VALUES ('schema_version', '3')
ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value;
