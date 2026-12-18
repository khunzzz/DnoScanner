CREATE UNIQUE INDEX har_import_source_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->'source_hash'->>'value'))
    WHERE aggregate_type = 'har_import';

CREATE UNIQUE INDEX session_role_origin_idx
    ON domain_aggregates (
        workspace_id,
        engagement_id,
        (payload->>'role'),
        (payload->'origin'->>'scheme'),
        (payload->'origin'->>'host'),
        (payload->'origin'->>'port')
    )
    WHERE aggregate_type = 'session';

CREATE INDEX request_template_engagement_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'source_role'))
    WHERE aggregate_type = 'request_template';

CREATE INDEX traffic_exchange_engagement_time_idx
    ON domain_aggregates (workspace_id, engagement_id, created_at, aggregate_id)
    WHERE aggregate_type = 'traffic_exchange';

CREATE INDEX traffic_exchange_role_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'role'))
    WHERE aggregate_type = 'traffic_exchange';

CREATE INDEX domain_events_type_sequence_idx
    ON domain_events (workspace_id, engagement_id, event_type, sequence);

CREATE TABLE request_gates (
    workspace_id UUID NOT NULL,
    engagement_id UUID NOT NULL,
    origin TEXT NOT NULL,
    action_id UUID NOT NULL,
    request_count INTEGER NOT NULL CHECK (request_count >= 0),
    available_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (engagement_id, action_id)
);

CREATE INDEX request_gates_expiry_idx ON request_gates (expires_at);

CREATE TABLE request_gate_totals (
    engagement_id UUID NOT NULL,
    origin TEXT NOT NULL,
    request_count INTEGER NOT NULL CHECK (request_count >= 0),
    available_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY (engagement_id, origin)
);
