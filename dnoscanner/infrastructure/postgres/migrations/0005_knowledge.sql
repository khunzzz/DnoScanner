CREATE TABLE knowledge_documents (
    workspace_id UUID NOT NULL,
    source_id UUID NOT NULL,
    document_id UUID NOT NULL,
    external_id TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    language TEXT NOT NULL,
    license TEXT NOT NULL,
    document_type TEXT NOT NULL,
    trust TEXT NOT NULL,
    namespace TEXT NOT NULL,
    search_text TEXT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL,
    published_at TIMESTAMPTZ,
    PRIMARY KEY (workspace_id, document_id),
    UNIQUE (workspace_id, source_id, external_id)
);

CREATE INDEX knowledge_documents_fts_idx
    ON knowledge_documents
    USING GIN (to_tsvector('simple', title || ' ' || search_text));

CREATE INDEX knowledge_documents_namespace_idx
    ON knowledge_documents (workspace_id, namespace, source_id);
