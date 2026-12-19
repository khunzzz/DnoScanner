CREATE INDEX artifact_content_hash_idx
    ON domain_aggregates ((payload->'sha256'->>'value'))
    WHERE aggregate_type = 'artifact';

CREATE INDEX cleanup_engagement_state_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'state'))
    WHERE aggregate_type = 'cleanup';
