CREATE UNIQUE INDEX execution_idempotency_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'idempotency_key'))
    WHERE aggregate_type = 'execution';

CREATE UNIQUE INDEX budget_engagement_idx
    ON domain_aggregates (workspace_id, engagement_id)
    WHERE aggregate_type = 'budget';

CREATE INDEX execution_engagement_state_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'state'))
    WHERE aggregate_type = 'execution';
