"""bills.text_versions + bill_texts -- full bill text

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-18 00:00:00.000000

First schema step for storing each bill's full text (rchacon/cd-platform#130,
Tier 1), which cd-platform#131's passage-level semantic search (Tier 2)
chunks and embeds. Schema only: nothing writes these yet.
bills_common.sync_bill starts filling them in a later PR, once it fetches
Congress.gov's /bill/{congress}/{type}/{number}/text sub-resource.

bills.text_versions (JSONB, nullable) is the version list /text returns, one
entry per legislative stage (Introduced in House, Reported in Senate,
Enrolled Bill, ...): [{type, date, html_url, xml_url, pdf_url}, ...]. It's
what cd-api exposes so a client can show a version timeline and link out to
congress.gov for reading -- nothing in this project serves the text itself.
JSONB rather than a child table for the same reason 0004 kept crs_summary on
bills itself: nothing in scope queries individual versions relationally, the
list is small, and it's always read whole. NULL means "never synced" --
distinct from '[]', which /text can legitimately return for a bill with no
published text yet. The CHECK only pins the top-level shape (an array).
Validating each entry's fields is left to the ETL's Pydantic model rather
than a jsonb_path CHECK, the same split party_history (0001) already uses --
it doesn't validate its entries in the database either.

bill_texts holds the document for ONE version per bill -- the one sync_bill
picks (Enrolled Bill if present, else the newest dated version; see
cd-platform#202) -- as the raw "Formatted XML" bytes. It exists only so
#131's embed DAG can chunk the text without re-downloading it; the chunks
(and their excerpts) land in a table of their own in a later migration.

- Latest-only by construction: bill_id is the primary key, so a newer
  version is an upsert over the same row, never a second row and never an
  orphaned old copy to clean up.
- Its own table rather than a column on bills: the largest measured
  document is 9.4 MB (119-s-1071), and keeping it off bills means no bills
  query ever drags it along. Postgres TOASTs and compresses the value
  out of line; the whole measured corpus is ~42 MB of XML before
  compression.
- In Postgres rather than S3 (the earlier plan): the text and the chunks
  built from it live in one database, so the embed DAG can read a
  version, chunk it, and record what it embedded in one transaction --
  no cross-system race between an S3 overwrite and a database update, and
  no bucket, VPC endpoint or IAM to run.
- xml is BYTEA, not TEXT: the bytes are stored exactly as downloaded, so
  the hash below is of the real document, with no decode/re-encode step
  that could change it.
- text_sha256 is GENERATED from xml (the same precedent 0006 set for
  bill_key): the database derives it on every write, so it can never
  disagree with the stored bytes, and the ETL never computes it. sha256()
  is IMMUTABLE in Postgres, as a generated expression requires.
  sync_bill compares it against a fresh download's hash to skip
  rewriting unchanged text; #131's embed DAG compares it against the hash
  its chunks were built from.
- version_code is GPO's short code for the stored version (ih, eh, rfs,
  enr, ...), taken from the document's URL (BILLS-119hr2616enr.xml ->
  enr): short and fixed, unlike text_versions' free-text type names.
"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = '0008'
down_revision: Union[str, Sequence[str], None] = '0007'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE bills
            ADD COLUMN text_versions JSONB,
            ADD CONSTRAINT bills_text_versions_is_array
                CHECK (text_versions IS NULL OR jsonb_typeof(text_versions) = 'array')
        """
    )
    op.execute(
        """
        COMMENT ON COLUMN bills.text_versions IS
            'Version list from Congress.gov /text: '
            '[{type, date, html_url, xml_url, pdf_url}]. NULL = never synced.'
        """
    )

    op.execute(
        """
        CREATE TABLE bill_texts (
            bill_id       BIGINT PRIMARY KEY
                REFERENCES bills (bill_id)
                ON DELETE CASCADE,

            version_code  TEXT NOT NULL,
            source_url    TEXT NOT NULL,
            xml           BYTEA NOT NULL,

            text_sha256   TEXT NOT NULL
                GENERATED ALWAYS AS (encode(sha256(xml), 'hex')) STORED,

            fetched_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),

            CONSTRAINT bill_texts_version_code_format
                CHECK (version_code ~ '^[a-z0-9]+$')
        )
        """
    )
    op.execute(
        """
        COMMENT ON TABLE bill_texts IS
            'One stored text version per bill (raw Formatted XML), '
            'for cd-platform#131''s chunk/embed DAG.'
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE bill_texts")
    op.execute(
        """
        ALTER TABLE bills
            DROP CONSTRAINT bills_text_versions_is_array,
            DROP COLUMN text_versions
        """
    )
