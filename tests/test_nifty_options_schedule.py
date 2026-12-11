from pathlib import Path


def test_nifty_options_final_snapshot_has_weekday_1545_ist_schedule():
    workflow = Path(".github/workflows/nifty-options-collector.yml").read_text(encoding="utf-8")

    # GitHub Actions cron is UTC: 10:15 UTC = 15:45 Asia/Kolkata.
    assert 'cron: "15 10 * * 1-5"' in workflow
    assert "workflow_dispatch:" in workflow
    assert "NIFTY_OPTIONS_DATABASE_URL" in workflow
    assert "python scripts/collect_nifty_options.py" in workflow
