import pandas as pd

from pi_compression_tuner import PointConfig, Series, tune_point
from pi_compression_tuner.export import write_pibuilder_csv, write_results_csv
from pi_compression_tuner.sources.csvfiles import read_configs, read_series


def test_long_and_wide_data(tmp_path):
    long = tmp_path / "long.csv"
    long.write_text("Tag,Timestamp,Value\nA,2026-01-01T00:00:00Z,1\nA,2026-01-01T00:00:05Z,2\nB,2026-01-01T00:00:00Z,3\n")
    wide = tmp_path / "wide.csv"
    wide.write_text("Time,A,B\n2026-01-01T00:00:00Z,1,3\n2026-01-01T00:00:05Z,2,\n")
    for p in (long, wide):
        s = read_series(p)
        assert len(s["A"]) == 2 and len(s["B"]) == 1
        assert s["A"].t[1] - s["A"].t[0] == 5


def test_system_states_are_dropped(tmp_path):
    p = tmp_path / "d.csv"
    p.write_text("Tag,Timestamp,Value\nA,2026-01-01T00:00:00Z,1\nA,2026-01-01T00:00:05Z,Shutdown\n")
    assert len(read_series(p)["A"]) == 1


def test_config_percent_fallback_and_case(tmp_path):
    p = tmp_path / "c.csv"
    p.write_text("name,COMPDEVPERCENT,ExcDev,span,compressing\nA,2,0.5,50,0\n")
    c = read_configs(p)["A"]
    assert c.compdev == 1.0 and c.excdev == 0.5 and c.span == 50 and c.compressing is False


def test_exports(tmp_path):
    import numpy as np
    t = np.arange(0.0, 86400.0, 10.0)
    s = Series(t, 50 + 10 * np.sin(t / 3000))
    results = [tune_point("A", s, PointConfig(compdev=0.0001, span=100))]
    write_results_csv(results, tmp_path / "r.csv")
    n = write_pibuilder_csv(results, tmp_path / "b.csv", server="PISRV")
    r = pd.read_csv(tmp_path / "r.csv")
    b = pd.read_csv(tmp_path / "b.csv")
    assert r.loc[0, "Classification"] == "Storing noise"
    assert n == 1 and b.loc[0, "Name"] == "A" and b.loc[0, "Parent"] == "PISRV" and b.loc[0, "Selected(x)"] == "x"
    assert list(b.columns[:4]) == ["Selected(x)", "Parent", "Name", "ObjectType"]


def test_results_frame_stays_numeric_when_no_point_has_settings():
    import numpy as np
    import pandas as pd

    from pi_compression_tuner.export import results_frame
    from pi_compression_tuner.models import PointConfig, Series
    from pi_compression_tuner.tune import TuneOptions, tune_point

    t = pd.date_range("2026-01-01", periods=10, freq="h", tz="UTC")
    few = Series.from_pandas(pd.Series(np.arange(10.0), index=t))
    df = results_frame([tune_point("A", few, PointConfig(), TuneOptions()),
                        tune_point("B", Series([], []), PointConfig(), TuneOptions())])
    assert df["CurrentEventsPerDay"].dtype == float and df["CurrentEventsPerDay"].isna().all()
    df["CurrentEventsPerDay"].round()  # what the UI does; raised TypeError on None before


def test_pibuilder_sheet_carries_zero_span_and_excdev_suggestions():
    import numpy as np

    from pi_compression_tuner.export import pibuilder_frame, results_frame

    rng = np.random.default_rng(0)
    t = np.arange(0.0, 86400, 6.0)
    wide = tune_point("E", Series(t, 14 + 0.25 * np.sin(2 * np.pi * t / 7200) + rng.normal(0, 0.005, len(t))),
                      PointConfig(excdev=0.1, compdev=0.2, span=100))
    ranged = tune_point("P", Series(t, 1060 + 20 * np.sin(2 * np.pi * t / 7200) + rng.normal(0, 0.5, len(t))),
                        PointConfig(excdev=0.1, compdev=0.2, span=100))
    noisy = tune_point("A", Series(t, 50 + 10 * np.sin(t / 3000)), PointConfig(compdev=0.0001, span=100))
    b = pibuilder_frame([wide, ranged, noisy]).set_index("Name")
    assert list(b.columns) == ["Selected(x)", "Parent", "ObjectType", "Zero", "Span", "ExcDevPercent", "CompDevPercent"]
    # Percent of the new span, so the result does not depend on which column PI Builder applies first.
    assert b.loc["P", "Span"] == 1200 and np.isclose(b.loc["P", "CompDevPercent"], ranged.recommended.config.compdev / 12)
    assert b.loc["E", "Selected(x)"] == "" and np.isclose(b.loc["E", "ExcDevPercent"], wide.suggested.excdev)
    assert b.loc["A", "Selected(x)"] == "x" and b.loc["A", "Span"] == 100
    # Without a range change or ExcDev suggestion the sheet keeps its plain columns.
    assert list(pibuilder_frame([noisy]).columns) == ["Selected(x)", "Parent", "Name", "ObjectType", "CompDev"]
    rf = results_frame([wide, ranged]).set_index("Tag")
    assert rf.loc["E", "SuggestedExcDev"] == wide.suggested.excdev and rf.loc["P", "ProposedSpan"] == 1200


def test_local_time_csv_that_repeats_an_hour_is_refused(tmp_path):
    import pytest
    times = ["2026-11-01 01:40:00", "2026-11-01 01:50:00", "2026-11-01 01:00:00", "2026-11-01 01:10:00"]  # clocks fell back
    p = tmp_path / "local.csv"
    pd.DataFrame({"Tag": "A", "Timestamp": times, "Value": [1, 2, 3, 4]}).to_csv(p, index=False)
    with pytest.raises(ValueError, match="go backward"):
        read_series(p)
    p.write_text("Timestamp,A\n2026-11-01T01:50:00Z,1\n2026-11-01T01:00:00-05:00,2\n")  # with offsets: fine
    assert read_series(p)["A"].v.tolist() == [1.0, 2.0]
