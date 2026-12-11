"""Shared writer/validator contract for the homepage metadata projection."""
# Only fields the homepage, graph, entities and reader-update scripts read.
# Identity/provenance fields that no page reads (canonical_url, url_aliases,
# publisher ids, fetched_at, source_modified_at, translation_reason,
# title_translation_status, summary_evidence_status) stay in articles.json:
# dropping them cut ~30% of this ~4.9 MB payload (2026-12-11 review).
INDEX_FIELDS = (
    'id', 'title', 'source', 'date', 'category', 'thumbnail', 'summary', 'score',
    'tags', 'sentiment', 'topic', 'cluster_size', 'cluster_id', 'event_type',
    'duplicate_of', 'duplicate_count', 'headline_fit', 'published_at',
    'content_updated_at', 'content_hash', 'evidence_status', 'content_quality',
    'scrape_error', 'content_retention', 'summary_evidence',
    'id_aliases', 'memberships',
    'translation_status', 'analysis_status',
    'body_status',
    'summary_points', 'summary_format', 'summary_status',
)


def project_article(article):
    return {key: article.get(key, 'unavailable' if key == 'summary_evidence_status' else None)
            for key in INDEX_FIELDS}
