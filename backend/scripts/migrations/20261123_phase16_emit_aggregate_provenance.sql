CREATE TABLE IF NOT EXISTS emit_aggregate_provenance (
    price_format_id integer PRIMARY KEY REFERENCES price_formats(id) ON DELETE CASCADE,
    source_scope text NOT NULL,
    policy_fingerprint varchar(64) NOT NULL,
    input_fingerprint varchar(64) NOT NULL,
    output_fingerprint varchar(64) NOT NULL
);
