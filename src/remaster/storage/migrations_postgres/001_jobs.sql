CREATE TABLE jobs (
    id TEXT PRIMARY KEY NOT NULL,
    document_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    params TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN ('uploaded', 'queued', 'processing', 'processed', 'rejected', 'failed', 'cancelled')
    ),
    result TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    CHECK ((status = 'processed') = (result IS NOT NULL)),
    CHECK ((status IN ('rejected', 'failed')) = (error_code IS NOT NULL)),
    CHECK ((error_code IS NULL) = (error_message IS NULL))
);

CREATE TABLE idempotency_keys (
    key TEXT PRIMARY KEY NOT NULL,
    request_body TEXT NOT NULL,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX idempotency_keys_expiry ON idempotency_keys(expires_at);
