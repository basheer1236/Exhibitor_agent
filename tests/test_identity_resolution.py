"""
Unit tests for Exhibitor Identity Resolution and Cross-Run Deduplication.
Rigorously tests:
  Case 1: Same company name with different official websites.
  Case 2: Same company name in different countries (without websites).
  Case 3: Same company across multiple directories (discovery history tracking).
  Case 4: Initial discovery without a website followed by discovery with a website (UUID preservation).
  Case 5: Website changes for an existing exhibitor.
  Case 6: Concurrent scraping jobs attempting to insert the same exhibitor.
"""

import uuid
from unittest.mock import MagicMock, call
import psycopg
import pytest

from app.db.repository import (
    ExhibitorPostgresRepository,
    compute_identity_hash,
    canonical_company_key,
)
from app.models.exhibitor import ExhibitorRecord


def test_case_1_different_websites_produce_different_identities():
    """
    Case 1: Same company name with different official websites must produce
    distinct identity hashes and maintain separate master records.
    """
    company_name = "Apex Industrial Solutions"
    website_a = "https://apex-us.com"
    website_b = "https://apex-germany.de"

    hash_a = compute_identity_hash(company_name, website=website_a)
    hash_b = compute_identity_hash(company_name, website=website_b)

    assert hash_a != hash_b, "Different websites for the same company name must produce different identity hashes"

    mock_manager = MagicMock()
    mock_cursor = MagicMock()
    mock_manager.transaction.return_value.__enter__.return_value = mock_cursor

    # Simulate empty table
    mock_cursor.fetchall.return_value = []
    uuid_a = str(uuid.uuid4())
    uuid_b = str(uuid.uuid4())
    mock_cursor.fetchone.side_effect = [{"id": uuid_a}, {"id": uuid_b}]

    repo = ExhibitorPostgresRepository(db_manager=mock_manager)
    records = [
        ExhibitorRecord(company_name=company_name, website=website_a, source_url="https://expo.com"),
        ExhibitorRecord(company_name=company_name, website=website_b, source_url="https://expo.com"),
    ]

    inserted, updated, mappings = repo._upsert_exhibitors(mock_cursor, "job-1", records)

    assert hash_a in mappings
    assert hash_b in mappings
    assert mappings[hash_a] == uuid_a
    assert mappings[hash_b] == uuid_b
    assert mappings[hash_a] != mappings[hash_b], "Master records must have distinct UUIDs"
    assert inserted == 2
    assert updated == 0


def test_case_2_different_countries_no_website_produce_different_identities():
    """
    Case 2: Same company name in different countries (without websites)
    must produce distinct identity hashes and never falsely merge.
    """
    company_name = "Precision Engineering"
    country_a = "Germany"
    country_b = "Japan"

    hash_a = compute_identity_hash(company_name, country=country_a)
    hash_b = compute_identity_hash(company_name, country=country_b)

    assert hash_a != hash_b, "Identical company names in different countries without websites must not collide"

    # Same country must produce identical hash
    hash_a_dup = compute_identity_hash(company_name, country="germany")
    assert hash_a == hash_a_dup, "Country comparison must be case-insensitive"


def test_case_3_same_company_across_multiple_directories():
    """
    Case 3: Same company across multiple directories must resolve to the same
    master exhibitor UUID, update the master record, and preserve discovery history
    in scrape_job_exhibitors for both jobs.
    """
    company_name = "Siemens Energy AG"
    website = "https://siemens-energy.com"
    ident_hash = compute_identity_hash(company_name, website=website)

    mock_manager = MagicMock()
    mock_cursor = MagicMock()
    mock_manager.transaction.return_value.__enter__.return_value = mock_cursor

    existing_uuid = "11111111-2222-3333-4444-555555555555"

    # Simulate existing master exhibitor in DB
    mock_cursor.fetchall.return_value = [
        {
            "identity_hash": ident_hash,
            "id": existing_uuid,
            "normalized_company_name": "siemens energy",
            "normalized_website": "siemens-energy.com",
        }
    ]
    mock_cursor.fetchone.return_value = {"id": existing_uuid}

    repo = ExhibitorPostgresRepository(db_manager=mock_manager)
    records = [
        ExhibitorRecord(
            company_name=company_name,
            website=website,
            booth="Hall 5 / B-20",
            source_url="https://directory-b.org/exhibitors",
        )
    ]

    inserted, updated, mappings = repo._upsert_exhibitors(mock_cursor, "job-directory-b", records)

    assert inserted == 0
    assert updated == 1
    assert mappings[ident_hash] == existing_uuid, "Existing exhibitor UUID must be preserved"

    # Verify link creation into scrape_job_exhibitors
    repo._create_job_exhibitor_links(mock_cursor, "job-directory-b", records, mappings)
    all_calls = mock_cursor.execute.call_args_list + mock_cursor.executemany.call_args_list
    link_insert_call = [
        c for c in all_calls 
        if "scrape_job_exhibitors" in str(c)
    ]
    assert len(link_insert_call) >= 1, "Must insert relationship linking job-directory-b to existing master record"


def test_case_4_identity_promotion_preserves_uuid():
    """
    Case 4: Initial discovery without a website followed by discovery with a website
    must promote the identity hash and preserve the original master exhibitor UUID.
    """
    company_name = "Nordic Robotics"
    country = "Norway"
    website = "https://nordic-robotics.no"

    initial_hash = compute_identity_hash(company_name, country=country)
    promoted_hash = compute_identity_hash(company_name, website=website, country=country)

    assert initial_hash != promoted_hash

    mock_manager = MagicMock()
    mock_cursor = MagicMock()
    mock_manager.transaction.return_value.__enter__.return_value = mock_cursor

    stable_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    # Query 1: exact hash match on promoted_hash -> empty
    # Query 2: company name lookup -> returns existing record without website
    mock_cursor.fetchall.side_effect = [
        [],  # No match for promoted_hash
        [    # Match on normalized company name
            {
                "id": stable_uuid,
                "identity_hash": initial_hash,
                "normalized_company_name": "nordic robotics",
                "normalized_website": None,
                "website": None,
                "country": "Norway",
            }
        ],
    ]
    mock_cursor.fetchone.return_value = {"id": stable_uuid}

    repo = ExhibitorPostgresRepository(db_manager=mock_manager)
    records = [
        ExhibitorRecord(
            company_name=company_name,
            website=website,
            country=country,
            source_url="https://nordic-expo.no",
        )
    ]

    inserted, updated, mappings = repo._upsert_exhibitors(mock_cursor, "job-with-website", records)

    assert inserted == 0
    assert updated == 1
    assert mappings[promoted_hash] == stable_uuid, "UUID must remain unchanged when website is discovered"

    # Verify SQL UPDATE was executed to promote identity_hash on the master entity
    update_calls = [
        c for c in mock_cursor.execute.call_args_list 
        if "UPDATE exhibitor_scraper.exhibitors" in str(c) and "SET identity_hash" in str(c)
    ]
    assert len(update_calls) == 1, "Must update master exhibitor with new promoted identity hash"


def test_case_4b_identity_promotion_avoids_country_collision():
    """
    Case 4b: If incoming company has the same name but a different country,
    it must NOT promote or merge into the existing exhibitor record.
    """
    company_name = "Delta Automation"
    existing_country = "France"
    incoming_country = "USA"
    website = "https://delta-automation.com"

    mock_manager = MagicMock()
    mock_cursor = MagicMock()
    mock_manager.transaction.return_value.__enter__.return_value = mock_cursor

    existing_uuid = "ffffffff-1111-2222-3333-444444444444"
    new_uuid = "33333333-4444-5555-6666-777777777777"

    # Query 1: hash match -> empty
    # Query 2: name match -> returns French company
    mock_cursor.fetchall.side_effect = [
        [],
        [
            {
                "id": existing_uuid,
                "identity_hash": "existing-hash",
                "normalized_company_name": "delta automation",
                "normalized_website": None,
                "website": None,
                "country": existing_country,
            }
        ],
    ]
    mock_cursor.fetchone.return_value = {"id": new_uuid}

    repo = ExhibitorPostgresRepository(db_manager=mock_manager)
    records = [
        ExhibitorRecord(
            company_name=company_name,
            website=website,
            country=incoming_country,
            source_url="https://usa-automation.com",
        )
    ]

    inserted, updated, mappings = repo._upsert_exhibitors(mock_cursor, "job-usa", records)

    # Must treat as a new distinct company because countries differ
    assert inserted == 1
    assert updated == 0
    new_hash = compute_identity_hash(company_name, website=website, country=incoming_country)
    assert mappings[new_hash] != existing_uuid
    assert mappings[new_hash] == new_uuid


def test_case_5_website_changes_for_existing_exhibitor():
    """
    Case 5: Website URL changes or updates (e.g. HTTP to HTTPS, www prefixes, paths)
    for an existing exhibitor must update the exhibitor record while preserving
    the stable UUID and linking discovery history.
    """
    company_name = "Global Logistics Alliance"
    old_website = "http://globallogistics.com"
    new_website = "https://www.globallogistics.com/portal/about-us"

    mock_manager = MagicMock()
    mock_cursor = MagicMock()
    mock_manager.transaction.return_value.__enter__.return_value = mock_cursor

    existing_uuid = "99999999-8888-7777-6666-555555555555"
    ident_hash = compute_identity_hash(company_name, website=old_website)
    new_hash = compute_identity_hash(company_name, website=new_website)

    # Normalized domain is identical ('globallogistics.com'), so hashes match
    assert ident_hash == new_hash, "Protocol and subpath differences should normalize to the same domain hash"

    # Simulate existing record in DB
    mock_cursor.fetchall.return_value = [
        {
            "identity_hash": ident_hash,
            "id": existing_uuid,
            "normalized_company_name": "global logistics alliance",
            "normalized_website": "globallogistics.com",
            "website": old_website,
            "country": None,
        }
    ]
    mock_cursor.fetchone.return_value = {"id": existing_uuid}

    repo = ExhibitorPostgresRepository(db_manager=mock_manager)
    records = [
        ExhibitorRecord(
            company_name=company_name,
            website=new_website,
            description="Leading logistics provider worldwide",
            source_url="https://expo-2026.com",
        )
    ]

    inserted, updated, mappings = repo._upsert_exhibitors(mock_cursor, "job-rebrand", records)

    assert inserted == 0
    assert updated == 1
    assert mappings[ident_hash] == existing_uuid, "UUID must remain stable across website updates"


def test_case_6_concurrent_inserts_on_conflict_handling():
    """
    Case 6: Master exhibitor insertion SQL statement must feature ON CONFLICT (identity_hash)
    to guarantee concurrency safety when multiple scraping workers insert the same exhibitor.
    """
    mock_manager = MagicMock()
    mock_cursor = MagicMock()
    mock_manager.transaction.return_value.__enter__.return_value = mock_cursor
    mock_cursor.fetchall.return_value = []
    mock_cursor.fetchone.return_value = {"id": str(uuid.uuid4())}

    repo = ExhibitorPostgresRepository(db_manager=mock_manager)
    records = [
        ExhibitorRecord(company_name="Concurrent Tech", website="https://concurrent.io", source_url="https://expo.com")
    ]

    repo._upsert_exhibitors(mock_cursor, "job-worker-1", records)

    # Inspect all executed queries
    all_calls = mock_cursor.execute.call_args_list + mock_cursor.executemany.call_args_list
    insert_queries = [
        call.args[0] for call in all_calls
        if "INSERT INTO exhibitor_scraper.exhibitors" in str(call.args[0])
    ]

    assert len(insert_queries) == 1, "Must execute exhibitor insert query"
    query_str = insert_queries[0]

    assert "ON CONFLICT (identity_hash)" in query_str, "Insert query MUST contain ON CONFLICT (identity_hash) for concurrency safety"
    assert "DO UPDATE SET" in query_str, "Insert query must use DO UPDATE SET"
    assert "last_seen_job_id = EXCLUDED.last_seen_job_id" in query_str
    assert "updated_at = NOW()" in query_str
