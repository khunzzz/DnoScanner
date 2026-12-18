CREATE TABLE domain_aggregates (
    aggregate_type TEXT NOT NULL,
    aggregate_id UUID NOT NULL,
    workspace_id UUID NOT NULL,
    engagement_id UUID,
    version INTEGER NOT NULL CHECK (version > 0),
    schema_version INTEGER NOT NULL CHECK (schema_version > 0),
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (aggregate_type, aggregate_id)
);

CREATE INDEX domain_aggregates_workspace_idx
    ON domain_aggregates (workspace_id, aggregate_type);
CREATE INDEX domain_aggregates_engagement_idx
    ON domain_aggregates (workspace_id, engagement_id, aggregate_type);

CREATE TABLE domain_graphs (
    engagement_id UUID NOT NULL,
    workspace_id UUID NOT NULL,
    kind TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    schema_version INTEGER NOT NULL CHECK (schema_version > 0),
    payload JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (engagement_id, kind)
);

CREATE INDEX domain_graphs_workspace_idx
    ON domain_graphs (workspace_id, engagement_id);

CREATE TABLE domain_events (
    sequence BIGSERIAL UNIQUE,
    event_id UUID PRIMARY KEY,
    workspace_id UUID NOT NULL,
    engagement_id UUID,
    event_type TEXT NOT NULL,
    aggregate_type TEXT NOT NULL,
    aggregate_id UUID NOT NULL,
    aggregate_version INTEGER NOT NULL CHECK (aggregate_version > 0),
    occurred_at TIMESTAMPTZ NOT NULL,
    payload JSONB NOT NULL
);

CREATE INDEX domain_events_workspace_sequence_idx
    ON domain_events (workspace_id, sequence);
CREATE INDEX domain_events_engagement_sequence_idx
    ON domain_events (workspace_id, engagement_id, sequence);

CREATE TABLE outbox (
    event_id UUID PRIMARY KEY REFERENCES domain_events(event_id),
    available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    claim_token UUID,
    claim_expires_at TIMESTAMPTZ,
    published_at TIMESTAMPTZ,
    dead_lettered_at TIMESTAMPTZ,
    last_error TEXT
);

CREATE INDEX outbox_pending_idx
    ON outbox (available_at)
    WHERE published_at IS NULL AND dead_lettered_at IS NULL;

CREATE TABLE inbox (
    consumer TEXT NOT NULL,
    event_id UUID NOT NULL REFERENCES domain_events(event_id),
    processed_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (consumer, event_id)
);

CREATE FUNCTION reject_domain_event_mutation() RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'domain_events is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER domain_events_reject_update
    BEFORE UPDATE ON domain_events
    FOR EACH ROW EXECUTE FUNCTION reject_domain_event_mutation();
CREATE TRIGGER domain_events_reject_delete
    BEFORE DELETE ON domain_events
    FOR EACH ROW EXECUTE FUNCTION reject_domain_event_mutation();
