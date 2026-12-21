from datetime import datetime, timezone

import pytest

from cd.etl.models.congress_gov import BillTextResponse, BillTextVersion

BASE = "https://www.congress.gov/119/bills/hr1/BILLS-119hr1"


def _formats(code, *, xml=True, uslm=False):
    formats = [
        {"type": "Formatted Text", "url": f"{BASE}{code}.htm"},
        {"type": "PDF", "url": f"{BASE}{code}.pdf"},
    ]
    if uslm:
        formats.append({"type": "United States Legislative Markup", "url": f"{BASE}{code}_uslm.xml"})
    if xml:
        formats.append({"type": "Formatted XML", "url": f"{BASE}{code}.xml"})
    return formats


# Trimmed from the live GET /v3/bill/119/hr/1/text response: the API lists
# Enrolled Bill first with a null date and Public Law last, USLM-only.
HR1_PAYLOAD = {
    "pagination": {"count": 4},
    "textVersions": [
        {"date": None, "type": "Enrolled Bill", "formats": _formats("enr", uslm=True)},
        {"date": "2025-07-01T04:00:00Z", "type": "Engrossed Amendment Senate", "formats": _formats("eas")},
        {"date": "2025-05-22T04:00:00Z", "type": "Engrossed in House", "formats": _formats("eh")},
        {
            "date": "2025-07-05T03:59:59Z",
            "type": "Public Law",
            "formats": [
                {"type": "Formatted Text", "url": "https://www.congress.gov/119/plaws/publ21/PLAW-119publ21.htm"},
                {"type": "PDF", "url": "https://www.congress.gov/119/plaws/publ21/PLAW-119publ21.pdf"},
                {
                    "type": "United States Legislative Markup",
                    "url": "https://www.congress.gov/119/plaws/publ21/PLAW-119publ21_uslm.xml",
                },
            ],
        },
    ],
}


def test_parses_the_live_response_shape():
    response = BillTextResponse.model_validate(HR1_PAYLOAD)

    assert [v.type for v in response.text_versions] == [
        "Enrolled Bill", "Engrossed Amendment Senate", "Engrossed in House", "Public Law",
    ]
    assert response.text_versions[0].date is None
    assert response.text_versions[1].date == datetime(2025, 7, 1, 4, tzinfo=timezone.utc)


def test_format_urls_pick_formatted_xml_never_uslm():
    enrolled = BillTextResponse.model_validate(HR1_PAYLOAD).text_versions[0]

    assert enrolled.xml_url == f"{BASE}enr.xml"
    assert enrolled.html_url == f"{BASE}enr.htm"
    assert enrolled.pdf_url == f"{BASE}enr.pdf"


@pytest.mark.parametrize(
    "url, code",
    [
        ("https://www.congress.gov/119/bills/hr1/BILLS-119hr1enr.xml", "enr"),
        ("https://www.congress.gov/119/bills/hres5/BILLS-119hres5eh.htm", "eh"),
        ("https://www.congress.gov/119/bills/sjres14/BILLS-119sjres14is.pdf", "is"),
        ("https://www.congress.gov/119/bills/hr1/BILLS-119hr1enr_uslm.xml", "enr"),
        # A repeated stage is numbered (live: HR 6644's second Senate amendment).
        ("https://www.congress.gov/119/bills/hr6644/BILLS-119hr6644eas2.xml", "eas2"),
        ("https://www.congress.gov/119/bills/hr6644/BILLS-119hr6644eas2_uslm.xml", "eas2"),
        ("https://www.congress.gov/119/plaws/publ21/PLAW-119publ21.htm", None),
        ("https://www.congress.gov/119/bills/hr1/BILLS-119hr1enr.xml?download=1", "enr"),
        ("https://www.congress.gov/119/bills/hr1/BILLS-119hr1enr.xml#top", "enr"),
    ],
)
def test_version_code_is_read_from_the_gpo_file_name(url, code):
    version = BillTextVersion(formats=[{"type": "PDF", "url": url}])

    assert version.version_code == code


def test_stored_version_prefers_enrolled_over_newer_dated_versions():
    # Public Law is the newest dated entry but only has USLM; the enrolled
    # bill carries the same text as Formatted XML.
    stored = BillTextResponse.model_validate(HR1_PAYLOAD).stored_version()

    assert stored.type == "Enrolled Bill"
    assert stored.version_code == "enr"


def test_stored_version_finds_enrolled_by_gpo_code_not_label():
    # A reworded label must not hide the enrolled bill: falling back to
    # Public Law (USLM only) would store nothing for an enacted bill.
    versions = [dict(v) for v in HR1_PAYLOAD["textVersions"]]
    versions[0]["type"] = "Enrolled"

    stored = BillTextResponse.model_validate({"textVersions": versions}).stored_version()

    assert stored is not None
    assert stored.version_code == "enr"
    assert stored.xml_url == f"{BASE}enr.xml"


def test_stored_version_without_enrolled_is_the_newest_dated():
    payload = {"textVersions": HR1_PAYLOAD["textVersions"][1:3]}

    stored = BillTextResponse.model_validate(payload).stored_version()

    assert stored.type == "Engrossed Amendment Senate"
    assert stored.version_code == "eas"


def test_stored_version_is_none_when_the_chosen_version_has_no_formatted_xml():
    # 2 of 402 measured bills: the latest version is HTML/PDF only. An
    # older version with XML must not be stored instead.
    payload = {
        "textVersions": [
            {"date": "2025-06-01T04:00:00Z", "type": "Reported in House", "formats": _formats("rh", xml=False)},
            {"date": "2025-05-01T04:00:00Z", "type": "Introduced in House", "formats": _formats("ih")},
        ],
    }

    assert BillTextResponse.model_validate(payload).stored_version() is None


@pytest.mark.parametrize(
    "payload",
    [
        {"textVersions": []},
        {},
        {"textVersions": [{"date": None, "type": "Introduced in House", "formats": _formats("ih")}]},
    ],
)
def test_stored_version_is_none_with_nothing_to_choose(payload):
    assert BillTextResponse.model_validate(payload).stored_version() is None


def test_version_code_comes_from_the_stored_xml_url_first():
    # If the formats ever disagreed, the code must describe the document
    # actually stored (the Formatted XML), not whichever URL is listed first.
    version = BillTextVersion(formats=[
        {"type": "Formatted Text", "url": f"{BASE}rh.htm"},
        {"type": "Formatted XML", "url": f"{BASE}eh.xml"},
    ])

    assert version.version_code == "eh"


def test_stored_version_warns_when_xml_exists_but_no_code_parses(caplog):
    payload = {
        "textVersions": [{
            "date": "2025-06-01T04:00:00Z",
            "type": "Engrossed in House",
            "formats": [{"type": "Formatted XML", "url": "https://www.congress.gov/119/bills/hr1/renamed.xml"}],
        }],
    }

    with caplog.at_level("WARNING"):
        assert BillTextResponse.model_validate(payload).stored_version() is None

    assert "renamed.xml" in caplog.text


def test_stored_version_keeps_a_numbered_stage():
    # HR 6644's newest version is its second Senate amendment (eas2); a
    # letters-only code pattern stored nothing for it.
    base = "https://www.congress.gov/119/bills/hr6644/BILLS-119hr6644"
    payload = {
        "textVersions": [
            {
                "date": "2026-06-22T04:00:00Z",
                "type": "Engrossed Amendment Senate",
                "formats": [{"type": "Formatted XML", "url": f"{base}eas2.xml"}],
            },
            {
                "date": "2026-03-10T04:00:00Z",
                "type": "Engrossed in House",
                "formats": [{"type": "Formatted XML", "url": f"{base}eh.xml"}],
            },
        ],
    }

    stored = BillTextResponse.model_validate(payload).stored_version()

    assert stored is not None
    assert stored.version_code == "eas2"
