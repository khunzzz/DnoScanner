CREATE INDEX intercept_engagement_state_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'state'))
    WHERE aggregate_type = 'intercept';