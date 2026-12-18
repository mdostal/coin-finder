from pathlib import Path
from unittest.mock import patch

from scripts.brand_css import stylesheet
from web.app import create_app


def test_offline_brand_tokens_are_current():
    root = Path(__file__).resolve().parents[1]
    for directory in ("docs/assets", "web/static", "frontend"):
        assert (root / directory / "tokens.css").read_text() == stylesheet()


@patch("web.app.list_targets", return_value=[])
@patch("web.app.list_mounted_volumes", return_value=[])
@patch("web.app.list_excludes", return_value=[])
def test_picker_targets_are_distinct(*_):
    html = create_app().test_client().get("/targets").get_data(as_text=True)
    for field in ("path-path", "excluded-path"):
        assert html.count(f'id="{field}"') == 1
        assert f'for="{field}"' in html
        assert f'data-target="{field}"' in html


@patch("web.app.check_network_status", return_value="OFFLINE")
def test_local_discovery_available_offline(_):
    status = create_app().test_client().get("/api/status").get_json()
    assert "works offline" in status["features"]["scan"]


def test_empty_findings_offer_a_scan_without_destructive_controls():
    html = create_app().test_client().get("/findings").get_data(as_text=True)
    assert "No findings yet" in html and 'href="/"' in html
    assert "/findings/clear-all" not in html
    assert "/findings/archive-all-zero" not in html


def test_missing_job_has_a_way_back():
    response = create_app().test_client().get("/scan/expired")
    assert response.status_code == 404
    assert b'href="/jobs"' in response.data
    assert b'href="/scans"' in response.data


def test_invalid_directory_preserves_the_entry_and_checkbox(tmp_path):
    missing = str(tmp_path / "unavailable")
    response = create_app().test_client().post("/scan", data={"input_dir": missing})
    assert response.status_code == 400
    assert f'value="{missing}"' in response.get_data(as_text=True)
    assert b'name="dedup_index" value="1" checked' not in response.data
