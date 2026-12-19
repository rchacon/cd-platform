"""bills.text_versions / bills.text_sha256 -- full bill text metadata

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-18 00:00:00.000000

First schema step for storing each bill's full text (rchacon/cd-platform#130,
Tier 1), which cd-platform#131's passage-level semantic search (Tier 2)
chunks and embeds. Schema only: nothing writes these columns yet.
bills_common.sync_bill starts filling them in a later PR, once it fetches
Congress.gov's /bill/{congress}/{type}/{number}/text sub-resource.

text_versions (JSONB, nullable) is the version list /text returns, one entry
per legislative stage (Introduced in House, Reported in Senate, Enrolled
Bill, ...): [{type, date, html_url, xml_url, pdf_url, s3_key}, ...]. Only the
one version sync_bill actually downloads and writes to S3 carries an s3_key;
the rest are kept as metadata so the UI can show a version timeline and link
out to congress.gov, and so older versions can be backfilled later without
another migration. JSONB rather than a child table for the same reason 0004
kept crs_summary on bills itself: nothing in scope queries individual
versions relationally, the list is small, and it's always read whole. NULL
means "never synced" -- distinct from '[]', which /text can legitimately
return for a bill with no published text yet. The CHECK only pins the
top-level shape (an array). Validating each entry's fields is left to the
ETL's Pydantic model rather than a jsonb_path CHECK, the same split
party_history (0001) already uses -- it doesn't validate its entries in the
database either.

text_sha256 (TEXT, nullable) is the SHA-256 of the stored version's document
bytes, lowercase hex. sync_bill uses it to skip a redundant S3 write when a
refresh re-downloads unchanged text, and #131's bill_text_embed_etl DAG
selects bills whose text_sha256 differs from the hash their chunks were
built from (a column that DAG's own migration adds). The CHECK enforces the
format so a truncated or uppercased hash can't silently make every bill look
changed to that comparison. NULL means "no stored text".

Neither column feeds source_hash, and this migration doesn't touch its
COMMENT: whether a text change should bump updated_at is sync_bill's call,
made in the PR that starts writing these columns.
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
            ADD COLUMN text_sha256 TEXT,
            ADD CONSTRAINT bills_text_versions_is_array
                CHECK (text_versions IS NULL OR jsonb_typeof(text_versions) = 'array'),
            ADD CONSTRAINT bills_text_sha256_format
                CHECK (text_sha256 IS NULL OR text_sha256 ~ '^[0-9a-f]{64}$')
        """
    )

    op.execute(
        """
        COMMENT ON COLUMN bills.text_versions IS
            'Version list from Congress.gov /text: '
            '[{type, date, html_url, xml_url, pdf_url, s3_key}]. '
            's3_key is set only on the version stored in S3. NULL = never synced.'
        """
    )
    op.execute(
        """
        COMMENT ON COLUMN bills.text_sha256 IS
            'Lowercase hex SHA-256 of the stored text version''s document bytes. '
            'NULL = no stored text.'
        """
    )


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE bills
            DROP CONSTRAINT bills_text_sha256_format,
            DROP CONSTRAINT bills_text_versions_is_array,
            DROP COLUMN text_sha256,
            DROP COLUMN text_versions
        """
    )
