from pathlib import Path


def test_nifty_options_collector_preserves_existing_weekday_ist_schedule():
    workflow = Path(".github/workflows/nifty-options-collector.yml").read_text(encoding="utf-8")

    # These are the three pre-existing UTC cron slots, corresponding to
    # 09:16, 09:46, ... 15:16, 15:31, 15:46 IST on weekdays.
    expected_crons = (
        'cron: "46 3,4,5,6,7,8,9 * * 1-5"',
        'cron: "16 4,5,6,7,8,9,10 * * 1-5"',
        'cron: "1 10 * * 1-5"',
    )
    for cron in expected_crons:
        assert cron in workflow

    # Assert the workflow still uses exactly those three schedule entries.
    schedule_block = workflow.split("  workflow_dispatch:", 1)[0]
    actual_crons = tuple(line.strip().removeprefix("- ") for line in schedule_block.splitlines() if "cron:" in line)
    assert actual_crons == expected_crons

    assert "workflow_dispatch:" in workflow
    assert "NIFTY_OPTIONS_DATABASE_URL" in workflow
    assert "python scripts/collect_nifty_options.py" in workflow
