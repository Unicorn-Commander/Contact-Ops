-- Contact-Ops - Database Initialization
-- Run this against unicorn-postgresql to create the database and tables

-- Create database (run as superuser)
-- CREATE DATABASE contact_ops_db OWNER unicorn;

-- Connect to contact_ops_db before running the rest
-- \c contact_ops_db

-- Enable UUID extension
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- ============================================
-- CATALOGUE TABLES
-- ============================================

-- Companies
CREATE TABLE IF NOT EXISTS catalogue_companies (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name VARCHAR(500) NOT NULL,
    legal_name VARCHAR(500),
    primary_domain VARCHAR(255),
    industry VARCHAR(100),
    sub_industry VARCHAR(100),
    company_type VARCHAR(50),
    employee_count VARCHAR(50),
    revenue_range VARCHAR(50),
    headquarters_city VARCHAR(100),
    headquarters_state VARCHAR(50),
    headquarters_country VARCHAR(100) DEFAULT 'USA',
    full_address TEXT,
    enrichment_data JSONB DEFAULT '{}',
    source_apps TEXT[] DEFAULT '{}',
    first_seen_at TIMESTAMP DEFAULT NOW(),
    last_updated_at TIMESTAMP DEFAULT NOW(),
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_companies_domain ON catalogue_companies(primary_domain) WHERE primary_domain IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_companies_industry ON catalogue_companies(industry);
CREATE INDEX IF NOT EXISTS idx_companies_state ON catalogue_companies(headquarters_state);
CREATE INDEX IF NOT EXISTS idx_companies_name_fts ON catalogue_companies USING gin(to_tsvector('english', name));

-- Contacts
CREATE TABLE IF NOT EXISTS catalogue_contacts (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    company_id UUID REFERENCES catalogue_companies(id) ON DELETE SET NULL,
    full_name VARCHAR(255),
    first_name VARCHAR(100),
    last_name VARCHAR(100),
    title VARCHAR(255),
    primary_email VARCHAR(255),
    phone VARCHAR(50),
    mobile VARCHAR(50),
    linkedin_url TEXT,
    twitter_url TEXT,
    enrichment_data JSONB DEFAULT '{}',
    source_apps TEXT[] DEFAULT '{}',
    confidence_score DECIMAL(3,2),
    first_seen_at TIMESTAMP DEFAULT NOW(),
    last_updated_at TIMESTAMP DEFAULT NOW(),
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_contacts_email ON catalogue_contacts(primary_email) WHERE primary_email IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_contacts_company ON catalogue_contacts(company_id);
CREATE INDEX IF NOT EXISTS idx_contacts_name_fts ON catalogue_contacts USING gin(to_tsvector('english', full_name));

-- Emails (verification data)
CREATE TABLE IF NOT EXISTS catalogue_emails (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    contact_id UUID REFERENCES catalogue_contacts(id) ON DELETE SET NULL,
    email VARCHAR(255) UNIQUE NOT NULL,
    domain VARCHAR(255) NOT NULL,
    is_valid BOOLEAN,
    is_verified_smtp BOOLEAN DEFAULT FALSE,
    is_catchall BOOLEAN,
    is_disposable BOOLEAN,
    is_role_based BOOLEAN,
    risk_score DECIMAL(3,2),
    mx_records JSONB,
    smtp_response_code INT,
    smtp_response_message TEXT,
    bounce_count INT DEFAULT 0,
    last_bounce_at TIMESTAMP,
    last_verified_at TIMESTAMP,
    verification_count INT DEFAULT 0,
    discovered_by_app VARCHAR(50),
    created_at TIMESTAMP DEFAULT NOW(),
    updated_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_emails_domain ON catalogue_emails(domain);
CREATE INDEX IF NOT EXISTS idx_emails_contact ON catalogue_emails(contact_id);
CREATE INDEX IF NOT EXISTS idx_emails_verified ON catalogue_emails(is_verified_smtp, last_verified_at);
CREATE INDEX IF NOT EXISTS idx_emails_valid ON catalogue_emails(is_valid);

-- Verification Jobs
CREATE TABLE IF NOT EXISTS verification_jobs (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    status VARCHAR(20) DEFAULT 'queued',
    job_type VARCHAR(20) DEFAULT 'verify',
    total_count INT DEFAULT 0,
    processed_count INT DEFAULT 0,
    success_count INT DEFAULT 0,
    error_count INT DEFAULT 0,
    input_data JSONB,
    results JSONB DEFAULT '[]',
    error_message TEXT,
    created_by_app VARCHAR(50),
    created_by_user VARCHAR(255),
    created_at TIMESTAMP DEFAULT NOW(),
    started_at TIMESTAMP,
    completed_at TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON verification_jobs(status);
CREATE INDEX IF NOT EXISTS idx_jobs_created ON verification_jobs(created_at DESC);

-- Source Tracking
CREATE TABLE IF NOT EXISTS catalogue_sources (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    entity_type VARCHAR(20) NOT NULL,
    entity_id UUID NOT NULL,
    source_app VARCHAR(50) NOT NULL,
    source_record_id VARCHAR(255),
    source_url TEXT,
    contributed_data JSONB,
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_sources_entity ON catalogue_sources(entity_type, entity_id);
CREATE INDEX IF NOT EXISTS idx_sources_app ON catalogue_sources(source_app);

-- API Keys
CREATE TABLE IF NOT EXISTS api_keys (
    id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    key_prefix VARCHAR(20) NOT NULL,
    key_hash VARCHAR(64) NOT NULL,
    app_name VARCHAR(100) NOT NULL,
    description TEXT,
    tier VARCHAR(20) DEFAULT 'standard',
    rate_limit INT DEFAULT 1000,
    allowed_endpoints TEXT[],
    is_active BOOLEAN DEFAULT TRUE,
    expires_at TIMESTAMP,
    last_used_at TIMESTAMP,
    request_count BIGINT DEFAULT 0,
    created_by VARCHAR(255),
    created_at TIMESTAMP DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_api_keys_prefix ON api_keys(key_prefix) WHERE is_active = TRUE;
CREATE INDEX IF NOT EXISTS idx_api_keys_app ON api_keys(app_name);

-- API keys are NOT seeded here. Credentials in a committed init script are a
-- supply-chain hazard: anyone with this repo can read the key prefixes and
-- hashes. Issue keys through the MCP tool surface (issue_personal_access_token)
-- or an operator-only SQL snippet that is never committed.

-- ============================================
-- GRANT PERMISSIONS
-- ============================================

GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO unicorn;
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO unicorn;

-- ============================================
-- SUMMARY
-- ============================================

SELECT 'Database initialized successfully!' as status;
SELECT 'Tables created: ' || count(*) as tables FROM information_schema.tables WHERE table_schema = 'public';
