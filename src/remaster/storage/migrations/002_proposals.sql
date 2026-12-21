CREATE TABLE proposals (
    id TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id),
    advice TEXT NOT NULL
);

CREATE TABLE proposal_decisions (
    proposal_id TEXT PRIMARY KEY NOT NULL REFERENCES proposals(id),
    decision TEXT NOT NULL
);
