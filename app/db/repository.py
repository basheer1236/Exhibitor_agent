"""
app/db/repository.py
PostgreSQL Repository implementation for Agent 1 (Universal Exhibitor Scraper).
Handles atomic multi-table transactions:
1. scrape_jobs metadata recording
2. exhibitor master upserts (cross-run deduplication via SHA-256 identity hash)
3. scrape_job_exhibitors junction/history creation
4. rejected_exhibitors audit logging
5. Failure policy management (lenient vs. strict)
"""

import hashlib
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
from urllib.parse import urlparse

import psycopg
from psycopg import Connection, Cursor
from psycopg.types.json import Jsonb

from app.db.config import DatabaseSettings, FailurePolicy, get_db_settings
from app.db.connection import DatabaseManager, get_db_manager
from app.extraction.normalizer import (
    normalize_company_name,
    normalize_string,
    normalize_url,
    normalize_website,
)
from app.models.exhibitor import ExhibitorRecord
from app.models.scrape_result import ScrapeResult

logger = logging.getLogger(__name__)

_JOB_UUID_NAMESPACE = uuid.UUID("a17e2c90-4b1e-5d6f-9c8a-0e3f4a5b6c7d")


def to_db_job_uuid(job_id: str) -> str:
    """
    Deterministically map an external job_id (e.g. 'my-job-1' or a 32-char hex UUID)
    to a valid PostgreSQL UUID string for scrape_jobs.id.
    Valid UUID strings are preserved as their canonical UUID representation;
    custom strings use deterministic UUIDv5 so retries and hydration resolve identically.
    """
    raw = str(job_id or "").strip()
    if not raw:
        return str(uuid.uuid4())
    try:
        return str(uuid.UUID(raw))
    except (ValueError, AttributeError, TypeError):
        return str(uuid.uuid5(_JOB_UUID_NAMESPACE, raw))


@dataclass
class PersistenceResult:
    """Structured response detailing the outcome of a persistence operation."""
    job_id: str
    total_extracted: int = 0
    records_inserted: int = 0
    records_updated: int = 0
    records_linked: int = 0
    records_rejected: int = 0
    persistence_status: str = "SUCCESS"  # SUCCESS | FAILED | DISABLED | SKIPPED
    error_details: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "total_extracted": self.total_extracted,
            "records_inserted": self.records_inserted,
            "records_updated": self.records_updated,
            "records_linked": self.records_linked,
            "records_rejected": self.records_rejected,
            "persistence_status": self.persistence_status,
            "error_details": self.error_details,
        }


def canonical_company_key(name: str) -> str:
    """Canonical representation of company name for cross-job matching."""
    raw = normalize_company_name(name).strip().lower()
    return re.sub(r"[^\w\s]", "", raw).strip()


def compute_identity_hash(
    company_name: str,
    website: Optional[str] = None,
    detail_url: Optional[str] = None,
    country: Optional[str] = None,
) -> str:
    """
    Computes a deterministic SHA-256 hash identifying a company across scraping runs.
    Normalizes company name (stripping punctuation noise) and extracts root domain.
    If domain is present, domain is a globally unique namespace.
    If domain is absent, country helps distinguish different regional entities with the same name.
    Guarantees stable IDs for cross-run deduplication and Agent 2 consumption.
    """
    raw_name = normalize_company_name(company_name).strip().lower()
    cleaned_name = re.sub(r"[^\w\s]", " ", raw_name)
    cleaned_name = re.sub(r"\s+", " ", cleaned_name).strip()

    clean_domain = ""
    target_url = website or detail_url
    if target_url:
        norm = str(target_url).strip()
        if not norm.startswith(("http://", "https://")):
            norm = f"https://{norm}"
        try:
            parsed = urlparse(norm)
            host = (parsed.netloc or "").lower().split(":")[0]
            if host.startswith("www."):
                host = host[4:]
            clean_domain = host
        except Exception:
            clean_domain = norm.strip().lower()

    # When domain is absent, country partitions regional companies with identical names
    clean_country = (normalize_string(country) or "").strip().lower() if not clean_domain and country else ""

    identity_string = f"{cleaned_name}|{clean_domain}|{clean_country}"
    return hashlib.sha256(identity_string.encode("utf-8")).hexdigest()


class ExhibitorPostgresRepository:
    """
    Transactional repository for exhibitor scraping runs.
    Ensures that scrape jobs, master entities, discovery history,
    and audit rejections are persisted atomically.
    """

    def __init__(
        self,
        db_manager: Optional[DatabaseManager] = None,
        settings: Optional[DatabaseSettings] = None,
    ):
        self.settings = settings or get_db_settings()
        self.db_manager = db_manager or get_db_manager()

    def persist_scrape_result(
        self,
        result: ScrapeResult,
        job_id: Optional[str] = None,
        rejected_records: Optional[Sequence[Dict[str, Any]]] = None,
    ) -> PersistenceResult:
        """
        Convenience wrapper extracting metadata and records from a ScrapeResult instance.
        """
        effective_job_id = job_id or uuid.uuid4().hex
        valid_records = result.records or []

        return self.save_scraping_run(
            job_id=effective_job_id,
            source_url=result.source_url,
            final_url=result.final_url,
            strategy=result.strategy,
            success=result.success,
            duration_seconds=result.duration_seconds,
            quality_status=result.quality_status,
            quality_score=result.quality_score,
            pages_scraped=result.pages_scraped,
            requests_made=result.requests_made,
            duplicates_removed=result.duplicates_removed,
            errors=result.errors,
            observability=result.observability or {},
            valid_records=valid_records,
            rejected_records=rejected_records or [],
            started_at=result.started_at,
            finished_at=result.finished_at or datetime.now(timezone.utc),
        )

    def save_scraping_run(
        self,
        job_id: str,
        source_url: str,
        valid_records: Sequence[Union[ExhibitorRecord, Dict[str, Any]]],
        final_url: Optional[str] = None,
        strategy: Optional[str] = None,
        success: bool = True,
        duration_seconds: float = 0.0,
        quality_status: Optional[str] = None,
        quality_score: float = 0.0,
        pages_scraped: int = 0,
        requests_made: int = 0,
        duplicates_removed: int = 0,
        errors: Optional[List[str]] = None,
        observability: Optional[Dict[str, Any]] = None,
        rejected_records: Optional[Sequence[Dict[str, Any]]] = None,
        started_at: Optional[datetime] = None,
        finished_at: Optional[datetime] = None,
    ) -> PersistenceResult:
        """
        Atomic multi-table transaction persisting the entire scraping run.
        Rolls back completely upon any unhandled SQL error.
        """
        if not self.settings.enabled:
            logger.info("PostgreSQL persistence is disabled; skipping database write.")
            return PersistenceResult(
                job_id=job_id,
                total_extracted=len(valid_records),
                persistence_status="DISABLED",
            )

        rejected = rejected_records or []
        total_extracted = len(valid_records) + len(rejected)
        db_job_id = to_db_job_uuid(job_id)
        obs_payload = dict(observability or {})
        obs_payload.setdefault("external_job_id", str(job_id))

        max_attempts = 2
        for attempt in range(1, max_attempts + 1):
            try:
                # Ensure schema exists before write
                self.db_manager.initialize_schema()

                with self.db_manager.connection() as conn:
                    with conn.transaction():
                        with conn.cursor() as cur:
                            # 1. Create Scrape Job
                            self._insert_scrape_job(
                                cur,
                                job_id=db_job_id,
                                source_url=source_url,
                                final_url=final_url,
                                strategy=strategy,
                                success=success,
                                total_extracted=total_extracted,
                                records_rejected=len(rejected),
                                pages_scraped=pages_scraped,
                                requests_made=requests_made,
                                duplicates_removed=duplicates_removed,
                                duration_seconds=duration_seconds,
                                quality_status=quality_status,
                                quality_score=quality_score,
                                errors=errors or [],
                                observability=obs_payload,
                                created_at=started_at or datetime.now(timezone.utc),
                                finished_at=finished_at or datetime.now(timezone.utc),
                            )

                            # 2. Upsert Master Exhibitor Records & Determine Inserted vs. Updated
                            inserted_cnt, updated_cnt, master_mappings = self._upsert_exhibitors(
                                cur,
                                job_id=db_job_id,
                                records=valid_records,
                            )

                            # 3. Create scrape_job_exhibitors History Links
                            linked_cnt = self._create_job_exhibitor_links(
                                cur,
                                job_id=db_job_id,
                                records=valid_records,
                                master_mappings=master_mappings,
                            )

                            # 4. Insert Rejected Records for Auditability (idempotent per job_id)
                            rejected_cnt = self._insert_rejected_records(
                                cur,
                                job_id=db_job_id,
                                rejected_records=rejected,
                            )

                            # 5. Update Scrape Job counts
                            cur.execute(
                                """
                                UPDATE exhibitor_scraper.scrape_jobs
                                SET records_saved = %s,
                                    records_rejected = %s
                                WHERE id = %s;
                                """,
                                (linked_cnt, rejected_cnt, db_job_id),
                            )

                logger.info(
                    "Persisted job %s to PostgreSQL: %d inserted, %d updated, %d linked, %d rejected",
                    job_id,
                    inserted_cnt,
                    updated_cnt,
                    linked_cnt,
                    rejected_cnt,
                )

                return PersistenceResult(
                    job_id=job_id,
                    total_extracted=total_extracted,
                    records_inserted=inserted_cnt,
                    records_updated=updated_cnt,
                    records_linked=linked_cnt,
                    records_rejected=rejected_cnt,
                    persistence_status="SUCCESS",
                )

            except (psycopg.OperationalError, psycopg.errors.OperationalError) as op_exc:
                logger.warning(
                    "PostgreSQL OperationalError on attempt %d/%d for job %s: %s. Resetting connection pool...",
                    attempt,
                    max_attempts,
                    job_id,
                    op_exc,
                )
                self.db_manager.close()
                if attempt == max_attempts:
                    err_msg = f"PostgreSQL persistence failure for job {job_id}: {op_exc}"
                    logger.error(err_msg, exc_info=True)

                    if self.settings.failure_policy == FailurePolicy.STRICT:
                        raise RuntimeError(err_msg) from op_exc

                    return PersistenceResult(
                        job_id=job_id,
                        total_extracted=total_extracted,
                        persistence_status="FAILED",
                        error_details=str(op_exc),
                    )
            except Exception as exc:
                err_msg = f"PostgreSQL persistence failure for job {job_id}: {exc}"
                logger.error(err_msg, exc_info=True)

                if self.settings.failure_policy == FailurePolicy.STRICT:
                    raise RuntimeError(err_msg) from exc

                return PersistenceResult(
                    job_id=job_id,
                    total_extracted=total_extracted,
                    persistence_status="FAILED",
                    error_details=str(exc),
                )

    # -------------------------------------------------------------------------
    # Internal Transaction Steps
    # -------------------------------------------------------------------------

    def _insert_scrape_job(
        self,
        cur: Cursor,
        job_id: str,
        source_url: str,
        final_url: Optional[str],
        strategy: Optional[str],
        success: bool,
        total_extracted: int,
        records_rejected: int,
        pages_scraped: int,
        requests_made: int,
        duplicates_removed: int,
        duration_seconds: float,
        quality_status: Optional[str],
        quality_score: float,
        errors: List[str],
        observability: Dict[str, Any],
        created_at: datetime,
        finished_at: datetime,
    ) -> None:
        """Inserts the initial scrape job execution record."""
        query = """
        INSERT INTO exhibitor_scraper.scrape_jobs (
            id, source_url, final_url, strategy, success,
            total_extracted, records_saved, records_rejected,
            pages_scraped, requests_made, duplicates_removed,
            duration_seconds, quality_status, quality_score,
            errors, observability, created_at, finished_at
        ) VALUES (
            %s, %s, %s, %s, %s,
            %s, 0, %s,
            %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s
        )
        ON CONFLICT (id) DO UPDATE SET
            final_url = EXCLUDED.final_url,
            strategy = EXCLUDED.strategy,
            success = EXCLUDED.success,
            duration_seconds = EXCLUDED.duration_seconds,
            quality_status = EXCLUDED.quality_status,
            quality_score = EXCLUDED.quality_score,
            finished_at = EXCLUDED.finished_at;
        """
        cur.execute(
            query,
            (
                job_id,
                source_url,
                final_url,
                strategy,
                success,
                total_extracted,
                records_rejected,
                pages_scraped,
                requests_made,
                duplicates_removed,
                round(duration_seconds, 2),
                quality_status,
                round(quality_score, 2),
                Jsonb(errors),
                Jsonb(observability),
                created_at,
                finished_at,
            ),
        )

    def _upsert_exhibitors(
        self,
        cur: Cursor,
        job_id: str,
        records: Sequence[Union[ExhibitorRecord, Dict[str, Any]]],
    ) -> Tuple[int, int, Dict[str, str]]:
        """
        Upserts master exhibitor records using identity_hash for cross-run deduplication.
        Returns (inserted_count, updated_count, identity_hash_to_uuid_map).
        """
        if not records:
            return 0, 0, {}

        # Prepare records and compute identity hashes
        prepared_data = []
        hashes = set()
        for r in records:
            data = r if isinstance(r, dict) else r.model_dump()
            cname = data.get("company_name", "").strip()
            if not cname:
                continue

            norm_cname = normalize_company_name(cname)
            raw_web = data.get("website")
            norm_web = normalize_website(raw_web) if raw_web else None

            ident_hash = compute_identity_hash(
                company_name=cname,
                website=raw_web,
                detail_url=data.get("detail_url"),
                country=data.get("country"),
            )
            data["identity_hash"] = ident_hash
            data["normalized_company_name"] = norm_cname
            data["canonical_key"] = canonical_company_key(cname)
            data["normalized_website"] = norm_web
            hashes.add(ident_hash)
            prepared_data.append(data)

        if not prepared_data:
            return 0, 0, {}

        # Check existing master records to accurately count inserted vs. updated
        cur.execute(
            """
            SELECT identity_hash, id, normalized_company_name, normalized_website 
            FROM exhibitor_scraper.exhibitors
            WHERE identity_hash = ANY(%s);
            """,
            (list(hashes),),
        )
        existing_rows = cur.fetchall()
        existing_lookup = {row["identity_hash"]: str(row["id"]) for row in existing_rows}

        # Check for company name matches to handle website identity promotion across runs
        unmatched_names = [
            d["normalized_company_name"]
            for d in prepared_data
            if d["identity_hash"] not in existing_lookup and d.get("normalized_company_name")
        ]
        if unmatched_names:
            cur.execute(
                """
                SELECT id, identity_hash, normalized_company_name, normalized_website, website, country
                FROM exhibitor_scraper.exhibitors
                WHERE normalized_company_name = ANY(%s);
                """,
                (list(set(unmatched_names)),),
            )
            name_matches = cur.fetchall()
            name_to_row = {
                canonical_company_key(r.get("normalized_company_name") or ""): r
                for r in name_matches
            }

            promoted_hashes: set[str] = set()
            for d in prepared_data:
                ih = d["identity_hash"]
                if ih in existing_lookup:
                    continue
                can_k = d.get("canonical_key", "")
                if can_k and can_k in name_to_row:
                    matched_row = name_to_row[can_k]
                    existing_uuid = str(matched_row["id"])
                    existing_norm_web = matched_row.get("normalized_website")

                    # Country conflict guard: never merge companies with explicitly distinct countries
                    existing_country = (matched_row.get("country") or "").strip().lower()
                    incoming_country = (d.get("country") or "").strip().lower()
                    if existing_country and incoming_country and existing_country != incoming_country:
                        continue

                    # Incoming has website, existing had none: safely promote identity_hash iff unowned
                    if d.get("normalized_website") and not existing_norm_web:
                        if ih in existing_lookup or ih in promoted_hashes:
                            logger.warning(
                                "Skipping identity_hash promotion for '%s' (%s): target hash already owned.",
                                d.get("company_name"),
                                ih[:12],
                            )
                            continue

                        cur.execute(
                            """
                            UPDATE exhibitor_scraper.exhibitors
                            SET identity_hash = %s,
                                website = %s,
                                normalized_website = %s,
                                last_seen_job_id = %s,
                                updated_at = NOW()
                            WHERE id = %s
                              AND NOT EXISTS (
                                  SELECT 1 FROM exhibitor_scraper.exhibitors WHERE identity_hash = %s
                              )
                            RETURNING id;
                            """,
                            (
                                ih,
                                d.get("website"),
                                d.get("normalized_website"),
                                job_id,
                                existing_uuid,
                                ih,
                            ),
                        )
                        updated_promo = cur.fetchone()
                        if updated_promo:
                            promoted_hashes.add(ih)
                            existing_lookup[ih] = existing_uuid
                        else:
                            logger.warning(
                                "Concurrent identity_hash promotion collision detected for '%s' (%s); keeping existing record.",
                                d.get("company_name"),
                                ih[:12],
                            )
                    # Incoming lacks website, existing already had one: link to existing master record
                    elif existing_norm_web and not d.get("normalized_website"):
                        existing_lookup[ih] = existing_uuid

        upsert_query = """
        INSERT INTO exhibitor_scraper.exhibitors (
            id, identity_hash, company_name, normalized_company_name,
            description, website, normalized_website,
            email, emails, phone, phones,
            address, country, city, state,
            booth, hall, category, products,
            detail_url, source_url, confidence,
            first_seen_job_id, last_seen_job_id,
            created_at, updated_at
        ) VALUES (
            gen_random_uuid(), %(identity_hash)s, %(company_name)s, %(normalized_company_name)s,
            %(description)s, %(website)s, %(normalized_website)s,
            %(email)s, %(emails)s, %(phone)s, %(phones)s,
            %(address)s, %(country)s, %(city)s, %(state)s,
            %(booth)s, %(hall)s, %(category)s, %(products)s,
            %(detail_url)s, %(source_url)s, %(confidence)s,
            %(job_id)s, %(job_id)s,
            NOW(), NOW()
        )
        ON CONFLICT (identity_hash) DO UPDATE SET
            last_seen_job_id = EXCLUDED.last_seen_job_id,
            updated_at = NOW(),
            -- Carefully merge non-empty latest values while preserving existing data
            description = COALESCE(NULLIF(EXCLUDED.description, ''), exhibitor_scraper.exhibitors.description),
            website = COALESCE(NULLIF(EXCLUDED.website, ''), exhibitor_scraper.exhibitors.website),
            normalized_website = COALESCE(NULLIF(EXCLUDED.normalized_website, ''), exhibitor_scraper.exhibitors.normalized_website),
            email = COALESCE(NULLIF(EXCLUDED.email, ''), exhibitor_scraper.exhibitors.email),
            phone = COALESCE(NULLIF(EXCLUDED.phone, ''), exhibitor_scraper.exhibitors.phone),
            address = COALESCE(NULLIF(EXCLUDED.address, ''), exhibitor_scraper.exhibitors.address),
            country = COALESCE(NULLIF(EXCLUDED.country, ''), exhibitor_scraper.exhibitors.country),
            city = COALESCE(NULLIF(EXCLUDED.city, ''), exhibitor_scraper.exhibitors.city),
            state = COALESCE(NULLIF(EXCLUDED.state, ''), exhibitor_scraper.exhibitors.state),
            booth = COALESCE(NULLIF(EXCLUDED.booth, ''), exhibitor_scraper.exhibitors.booth),
            hall = COALESCE(NULLIF(EXCLUDED.hall, ''), exhibitor_scraper.exhibitors.hall),
            detail_url = COALESCE(NULLIF(EXCLUDED.detail_url, ''), exhibitor_scraper.exhibitors.detail_url),
            -- Preserve array contents by combining without duplication
            emails = COALESCE((
                SELECT jsonb_agg(DISTINCT elem)
                FROM (
                    SELECT jsonb_array_elements_text(exhibitor_scraper.exhibitors.emails) AS elem
                    UNION
                    SELECT jsonb_array_elements_text(EXCLUDED.emails) AS elem
                ) s
                WHERE elem IS NOT NULL AND elem != ''
            ), '[]'::jsonb),
            phones = COALESCE((
                SELECT jsonb_agg(DISTINCT elem)
                FROM (
                    SELECT jsonb_array_elements_text(exhibitor_scraper.exhibitors.phones) AS elem
                    UNION
                    SELECT jsonb_array_elements_text(EXCLUDED.phones) AS elem
                ) s
                WHERE elem IS NOT NULL AND elem != ''
            ), '[]'::jsonb),
            category = COALESCE((
                SELECT jsonb_agg(DISTINCT elem)
                FROM (
                    SELECT jsonb_array_elements_text(exhibitor_scraper.exhibitors.category) AS elem
                    UNION
                    SELECT jsonb_array_elements_text(EXCLUDED.category) AS elem
                ) s
                WHERE elem IS NOT NULL AND elem != ''
            ), '[]'::jsonb),
            products = COALESCE((
                SELECT jsonb_agg(DISTINCT elem)
                FROM (
                    SELECT jsonb_array_elements_text(exhibitor_scraper.exhibitors.products) AS elem
                    UNION
                    SELECT jsonb_array_elements_text(EXCLUDED.products) AS elem
                ) s
                WHERE elem IS NOT NULL AND elem != ''
            ), '[]'::jsonb)
        RETURNING identity_hash, id;
        """

        master_mappings = {}
        inserted_count = 0
        updated_count = 0

        # Prepare parameters for batch upsert
        params_list = []
        for d in prepared_data:
            cname = d.get("company_name", "")
            norm_name = normalize_company_name(cname)
            raw_web = d.get("website")
            norm_web = normalize_website(raw_web) if raw_web else None

            params = {
                "identity_hash": d["identity_hash"],
                "company_name": cname,
                "normalized_company_name": norm_name,
                "description": normalize_string(d.get("description")),
                "website": normalize_url(raw_web) if raw_web else None,
                "normalized_website": norm_web,
                "email": normalize_string(d.get("email")),
                "emails": Jsonb(d.get("emails") or ([d["email"]] if d.get("email") else [])),
                "phone": normalize_string(d.get("phone")),
                "phones": Jsonb(d.get("phones") or ([d["phone"]] if d.get("phone") else [])),
                "address": normalize_string(d.get("address")),
                "country": normalize_string(d.get("country")),
                "city": normalize_string(d.get("city")),
                "state": normalize_string(d.get("state")),
                "booth": normalize_string(d.get("booth")),
                "hall": normalize_string(d.get("hall")),
                "category": Jsonb(d.get("category") or []),
                "products": Jsonb(d.get("products") or []),
                "detail_url": normalize_url(d.get("detail_url")) if d.get("detail_url") else None,
                "source_url": d.get("source_url") or "",
                "confidence": float(d.get("confidence", 1.0)),
                "job_id": job_id,
            }
            params_list.append(params)

        if params_list:
            batch_size = 200
            for i in range(0, len(params_list), batch_size):
                chunk_params = params_list[i : i + batch_size]
                chunk_prepared = prepared_data[i : i + batch_size]
                cur.executemany(upsert_query, chunk_params, returning=True)
                for d in chunk_prepared:
                    row = cur.fetchone()
                    if row:
                        i_hash = d["identity_hash"]
                        ex_id = str(row["id"])
                        master_mappings[i_hash] = ex_id
                        if i_hash in existing_lookup:
                            updated_count += 1
                        else:
                            inserted_count += 1
                    if hasattr(cur, "nextset") and not cur.nextset():
                        break

        return inserted_count, updated_count, master_mappings

    def _create_job_exhibitor_links(
        self,
        cur: Cursor,
        job_id: str,
        records: Sequence[Union[ExhibitorRecord, Dict[str, Any]]],
        master_mappings: Dict[str, str],
    ) -> int:
        """
        Creates junction rows in scrape_job_exhibitors to track complete discovery history.
        """
        if not records or not master_mappings:
            return 0

        link_query = """
        INSERT INTO exhibitor_scraper.scrape_job_exhibitors (
            job_id, exhibitor_id, booth_at_job, hall_at_job, detail_url_at_job, discovered_at
        ) VALUES (
            %s, %s, %s, %s, %s, NOW()
        )
        ON CONFLICT (job_id, exhibitor_id) DO NOTHING;
        """

        seen_pairs = set()
        link_params = []

        for r in records:
            data = r if isinstance(r, dict) else r.model_dump()
            cname = data.get("company_name", "").strip()
            if not cname:
                continue

            ident_hash = compute_identity_hash(
                company_name=cname,
                website=data.get("website"),
                detail_url=data.get("detail_url"),
                country=data.get("country"),
            )
            ex_id = master_mappings.get(ident_hash)
            if not ex_id or (job_id, ex_id) in seen_pairs:
                continue

            seen_pairs.add((job_id, ex_id))
            link_params.append((
                job_id,
                ex_id,
                normalize_string(data.get("booth")),
                normalize_string(data.get("hall")),
                data.get("detail_url"),
            ))

        if link_params:
            batch_size = 200
            for i in range(0, len(link_params), batch_size):
                cur.executemany(link_query, link_params[i : i + batch_size])

        return len(link_params)

    def _insert_rejected_records(
        self,
        cur: Cursor,
        job_id: str,
        rejected_records: Sequence[Dict[str, Any]],
    ) -> int:
        """
        Persists invalid or unvalidated records into rejected_exhibitors idempotently.
        Replaces prior rejected entries for the same job_id within the atomic transaction
        so job retries never create duplicate rejected rows.
        """
        cur.execute(
            "DELETE FROM exhibitor_scraper.rejected_exhibitors WHERE job_id = %s;",
            (job_id,),
        )
        if not rejected_records:
            return 0

        query = """
        INSERT INTO exhibitor_scraper.rejected_exhibitors (
            job_id, raw_record, company_name, rejection_reasons, created_at
        ) VALUES (
            %s, %s, %s, %s, NOW()
        );
        """

        count = 0
        seen_signatures: set[str] = set()
        for item in rejected_records:
            raw = item.get("raw_record") or item
            cname = item.get("company_name") or (raw.get("company_name") if isinstance(raw, dict) else None)
            reasons = item.get("rejection_reasons") or item.get("issues") or ["Failed structural validation"]

            raw_payload = raw if isinstance(raw, (dict, list)) else {"data": str(raw)}
            sig = hashlib.sha256(
                json.dumps(
                    {"c": cname, "r": reasons, "raw": raw_payload},
                    sort_keys=True,
                    default=str,
                ).encode("utf-8")
            ).hexdigest()
            if sig in seen_signatures:
                continue
            seen_signatures.add(sig)

            cur.execute(
                query,
                (
                    job_id,
                    Jsonb(raw_payload),
                    cname,
                    Jsonb(reasons),
                ),
            )
            count += 1

        return count

    def get_job_details(self, job_id: str) -> Optional[Dict[str, Any]]:
        """
        Hydrate a persisted scrape job and its associated exhibitors & rejected records
        from PostgreSQL using the real schema columns.
        """
        if not self.settings.enabled:
            return None

        db_job_id = to_db_job_uuid(job_id)
        with self.db_manager.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, source_url, final_url, strategy, success,
                           total_extracted, records_saved, records_rejected,
                           pages_scraped, requests_made, duplicates_removed,
                           duration_seconds, quality_status, quality_score,
                           errors, observability, created_at, finished_at
                    FROM exhibitor_scraper.scrape_jobs
                    WHERE id = %s;
                    """,
                    (db_job_id,),
                )
                job_row = cur.fetchone()
                if not job_row:
                    return None

                cur.execute(
                    """
                    SELECT e.id AS exhibitor_id,
                           e.company_name,
                           e.description,
                           e.website,
                           e.email,
                           e.emails,
                           e.phone,
                           e.phones,
                           e.address,
                           e.country,
                           e.city,
                           e.state,
                           COALESCE(NULLIF(sje.booth_at_job, ''), e.booth) AS booth,
                           COALESCE(NULLIF(sje.hall_at_job, ''), e.hall) AS hall,
                           e.category,
                           e.products,
                           COALESCE(NULLIF(sje.detail_url_at_job, ''), e.detail_url) AS detail_url,
                           e.source_url,
                           e.confidence
                    FROM exhibitor_scraper.scrape_job_exhibitors sje
                    JOIN exhibitor_scraper.exhibitors e ON e.id = sje.exhibitor_id
                    WHERE sje.job_id = %s
                    ORDER BY sje.id ASC;
                    """,
                    (db_job_id,),
                )
                ex_rows = cur.fetchall()
                records = [
                    {
                        "exhibitor_id": str(r["exhibitor_id"]) if r.get("exhibitor_id") else None,
                        "company_name": r.get("company_name") or "",
                        "description": r.get("description"),
                        "website": r.get("website"),
                        "email": r.get("email"),
                        "emails": list(r.get("emails") or []),
                        "phone": r.get("phone"),
                        "phones": list(r.get("phones") or []),
                        "address": r.get("address"),
                        "country": r.get("country"),
                        "city": r.get("city"),
                        "state": r.get("state"),
                        "booth": r.get("booth"),
                        "hall": r.get("hall"),
                        "category": list(r.get("category") or []),
                        "products": list(r.get("products") or []),
                        "detail_url": r.get("detail_url"),
                        "source_url": r.get("source_url") or (job_row.get("source_url") or ""),
                        "confidence": float(r["confidence"]) if r.get("confidence") is not None else 1.0,
                    }
                    for r in ex_rows
                ]

                cur.execute(
                    """
                    SELECT company_name, raw_record, rejection_reasons
                    FROM exhibitor_scraper.rejected_exhibitors
                    WHERE job_id = %s
                    ORDER BY id ASC;
                    """,
                    (db_job_id,),
                )
                rej_rows = cur.fetchall()
                rejected_records = [
                    {
                        "company_name": r.get("company_name"),
                        "raw_record": r.get("raw_record") or {},
                        "rejection_reasons": list(r.get("rejection_reasons") or []),
                    }
                    for r in rej_rows
                ]

        obs = dict(job_row.get("observability") or {})
        ext_job_id = obs.get("external_job_id") or job_id
        src_url = job_row.get("source_url") or ""
        parsed = urlparse(src_url) if src_url else None
        domain_slug = re.sub(r"[^a-zA-Z0-9_-]", "_", parsed.netloc if parsed and parsed.netloc else "job")
        created_at = job_row.get("created_at")
        created_iso = created_at.isoformat() if hasattr(created_at, "isoformat") else (str(created_at) if created_at else datetime.now(timezone.utc).isoformat())

        diag_summary = obs.get("stage_diagnostics", {}) if isinstance(obs, dict) else {}
        failure_user_msg = diag_summary.get("primary_user_message") if diag_summary.get("has_failures") else None

        return {
            "job_id": ext_job_id,
            "db_job_id": db_job_id,
            "url": src_url,
            "domain_slug": domain_slug,
            "created_at": created_iso,
            "success": bool(job_row.get("success", False)),
            "strategy": job_row.get("strategy") or "postgres_hydrated",
            "records_count": len(records),
            "records": records,
            "rejected_records": rejected_records,
            "pages_scraped": int(job_row.get("pages_scraped") or 0),
            "requests_made": int(job_row.get("requests_made") or 0),
            "duration_seconds": float(job_row.get("duration_seconds") or 0.0),
            "quality_status": job_row.get("quality_status") or "UNKNOWN",
            "quality_score": float(job_row.get("quality_score") or 0.0),
            "failure_reason": failure_user_msg,
            "failure_category": diag_summary.get("primary_failure_category"),
            "errors": list(job_row.get("errors") or []),
            "observability": obs,
            "db_status": "SUCCESS",
            "db_inserted_count": 0,
            "db_saved_count": int(job_row.get("records_saved") or len(records)),
            "db_updated_count": 0,
            "db_rejected_count": int(job_row.get("records_rejected") or len(rejected_records)),
            "db_error": None,
        }
