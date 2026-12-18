CREATE UNIQUE INDEX web_import_source_idx
    ON domain_aggregates (
        workspace_id,
        engagement_id,
        (payload->'source_hash'->>'value'),
        (payload->>'source_url'),
        (payload->>'role')
    )
    WHERE aggregate_type = 'web_import';

CREATE INDEX web_import_engagement_idx
    ON domain_aggregates (workspace_id, engagement_id, created_at)
    WHERE aggregate_type = 'web_import';
