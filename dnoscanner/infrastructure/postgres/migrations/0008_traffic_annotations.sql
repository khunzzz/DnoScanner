CREATE INDEX traffic_annotation_exchange_idx
    ON domain_aggregates (workspace_id, engagement_id, (payload->>'exchange_id'))
    WHERE aggregate_type = 'traffic_annotation';
