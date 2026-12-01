-- 격리된 로컬 PostgreSQL 검증 전용입니다. dev Cloud SQL에서 실행하지 않습니다.
CREATE TABLE public.news_articles (
    id TEXT PRIMARY KEY,
    published_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE public.article_views (
    view_id UUID PRIMARY KEY,
    reader_id TEXT NOT NULL,
    article_id TEXT NOT NULL,
    viewed_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE public.article_likes (
    reader_id TEXT NOT NULL,
    article_id TEXT NOT NULL REFERENCES public.news_articles(id),
    liked_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (reader_id, article_id)
);
CREATE TABLE public.news_ranking_snapshots (
    snapshot_at TIMESTAMPTZ PRIMARY KEY,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE public.news_rankings (
    snapshot_at TIMESTAMPTZ NOT NULL
        REFERENCES public.news_ranking_snapshots(snapshot_at) ON DELETE CASCADE,
    ranking_type TEXT NOT NULL CHECK (ranking_type IN ('popular', 'likes', 'trending')),
    article_id TEXT NOT NULL,
    rank_position BIGINT NOT NULL CHECK (rank_position > 0),
    score BIGINT NOT NULL CHECK (score >= 0),
    PRIMARY KEY (snapshot_at, ranking_type, rank_position),
    UNIQUE (snapshot_at, ranking_type, article_id)
);
