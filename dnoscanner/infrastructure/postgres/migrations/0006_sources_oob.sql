CREATE UNIQUE INDEX source_snapshot_content_idx
    ON domain_aggregates (
        workspace_id,
        engagement_id,
        (payload->>'source_uri'),
        (payload->>'content_hash')
    )
    WHERE aggregate_type = 'source_snapshot';

CREATE INDEX oob_interaction_engagement_status_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'status'))
    WHERE aggregate_type = 'oob_interaction';
