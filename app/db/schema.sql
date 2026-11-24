


-- Schema Definition for Agent 1 (Universal Exhibitor Scraper)
-- Database: PostgreSQL 14+ compatible

CREATE SCHEMA IF NOT EXISTS exhibitor_scraper;

-- Enable pgcrypto for UUID generation if needed
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- 1. Scrape Jobs Table: Records each scraping run and its aggregate metrics
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exhibitor_scraper.scrape_jobs (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source_url TEXT NOT NULL,
    final_url TEXT,
    strategy VARCHAR(64),
    success BOOLEAN NOT NULL DEFAULT FALSE,
    total_extracted INTEGER NOT NULL DEFAULT 0,
    records_saved INTEGER NOT NULL DEFAULT 0,
    records_rejected INTEGER NOT NULL DEFAULT 0,
    pages_scraped INTEGER NOT NULL DEFAULT 0,
    requests_made INTEGER NOT NULL DEFAULT 0,
    duplicates_removed INTEGER NOT NULL DEFAULT 0,
    duration_seconds NUMERIC(8, 2) NOT NULL DEFAULT 0.0,
    quality_status VARCHAR(32),
    quality_score NUMERIC(4, 2) NOT NULL DEFAULT 0.0,
    errors JSONB NOT NULL DEFAULT '[]'::jsonb,
    observability JSONB DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_scrape_jobs_created_at 
    ON exhibitor_scraper.scrape_jobs (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_scrape_jobs_source_url 
    ON exhibitor_scraper.scrape_jobs (source_url);

-- ---------------------------------------------------------------------------
-- 2. Master Exhibitors Table: Stable entity identity across scraping jobs
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exhibitor_scraper.exhibitors (
    id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    identity_hash VARCHAR(64) UNIQUE NOT NULL, -- SHA-256 deterministic key for cross-job deduplication
    company_name VARCHAR(512) NOT NULL,
    normalized_company_name VARCHAR(512) NOT NULL,
    description TEXT,
    website TEXT,
    normalized_website TEXT,
    email VARCHAR(256),
    emails JSONB NOT NULL DEFAULT '[]'::jsonb,
    phone VARCHAR(64),
    phones JSONB NOT NULL DEFAULT '[]'::jsonb,
    address TEXT,
    country VARCHAR(128),
    city VARCHAR(128),
    state VARCHAR(128),
    booth VARCHAR(64),
    hall VARCHAR(64),
    category JSONB NOT NULL DEFAULT '[]'::jsonb,
    products JSONB NOT NULL DEFAULT '[]'::jsonb,
    detail_url TEXT,
    source_url TEXT NOT NULL,
    confidence NUMERIC(3, 2) NOT NULL DEFAULT 1.0,
    first_seen_job_id UUID REFERENCES exhibitor_scraper.scrape_jobs(id) ON DELETE SET NULL,
    last_seen_job_id UUID REFERENCES exhibitor_scraper.scrape_jobs(id) ON DELETE SET NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_exhibitors_company_name 
    ON exhibitor_scraper.exhibitors (company_name);
CREATE INDEX IF NOT EXISTS idx_exhibitors_norm_name 
    ON exhibitor_scraper.exhibitors (normalized_company_name);
CREATE INDEX IF NOT EXISTS idx_exhibitors_website 
    ON exhibitor_scraper.exhibitors (normalized_website);
CREATE INDEX IF NOT EXISTS idx_exhibitors_first_seen 
    ON exhibitor_scraper.exhibitors (first_seen_job_id);

-- ---------------------------------------------------------------------------
-- 3. Job-Exhibitor Junction / Discovery History Table
--    Preserves complete event-level exhibitor history across multiple jobs
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exhibitor_scraper.scrape_job_exhibitors (
    id BIGSERIAL PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES exhibitor_scraper.scrape_jobs(id) ON DELETE CASCADE,
    exhibitor_id UUID NOT NULL REFERENCES exhibitor_scraper.exhibitors(id) ON DELETE CASCADE,
    booth_at_job VARCHAR(64),
    hall_at_job VARCHAR(64),
    detail_url_at_job TEXT,
    discovered_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_job_exhibitor UNIQUE (job_id, exhibitor_id)
);

CREATE INDEX IF NOT EXISTS idx_job_exhibitors_job_id 
    ON exhibitor_scraper.scrape_job_exhibitors (job_id);
CREATE INDEX IF NOT EXISTS idx_job_exhibitors_exhibitor_id 
    ON exhibitor_scraper.scrape_job_exhibitors (exhibitor_id);

-- ---------------------------------------------------------------------------
-- 4. Rejected Exhibitors Audit Table: Stores unvalidated / malformed entries
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS exhibitor_scraper.rejected_exhibitors (
    id BIGSERIAL PRIMARY KEY,
    job_id UUID NOT NULL REFERENCES exhibitor_scraper.scrape_jobs(id) ON DELETE CASCADE,
    raw_record JSONB NOT NULL,
    company_name TEXT,
    rejection_reasons JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_rejected_exhibitors_job_id 
    ON exhibitor_scraper.rejected_exhibitors (job_id);
