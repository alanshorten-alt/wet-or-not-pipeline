import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import run_radar  # noqa: E402

T0 = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)


def f(site: str, t: datetime) -> str:
    return f"T_PAGZ4{1 if site == 'd' else 0}_C_EIDB_{t:%Y%m%d%H%M%S}.h5"


def test_pairs_matches_both_radars():
    out = run_radar.pairs([f("d", T0), f("s", T0 + timedelta(seconds=40))])
    assert len(out) == 1 and out[0][1] and out[0][2]


def test_pairs_keeps_single_radar_scans_when_shannon_is_down():
    listing = [f("d", T0 - timedelta(minutes=5 * i)) for i in range(4)]
    out = run_radar.pairs(listing)
    assert [p[2] for p in out] == [None] * 4 and run_radar.radars_used(out[0]) == ["dublin"]


def test_pairs_keeps_shannon_only_scans():
    out = run_radar.pairs([f("s", T0)])
    assert run_radar.radars_used(out[0]) == ["shannon"]


def test_recent_single_scan_is_held_while_other_radar_still_delivers():
    # Dublin's 06:00 scan is in, Shannon's newest is 05:55: Shannon is just late, so wait for the pair.
    listing = [f("d", T0), f("s", T0 - timedelta(minutes=5)), f("d", T0 - timedelta(minutes=5))]
    out = run_radar.pairs(listing, now=T0 + timedelta(minutes=12))
    assert out[0][0] == T0 - timedelta(minutes=5) and out[0][2]


def test_single_scan_used_once_other_radar_is_down():
    listing = [f("d", T0 - timedelta(minutes=5 * i)) for i in range(3)] + [f("s", T0 - timedelta(hours=3))]
    out = run_radar.pairs(listing, now=T0 + timedelta(minutes=12))
    assert out[0][0] == T0 and run_radar.radars_used(out[0]) == ["dublin"]


def run_main(monkeypatch, tmp_path, prev):
    monkeypatch.setattr(run_radar, "fetch_json", lambda url: prev if url.endswith("manifest.json") else None)
    monkeypatch.setattr(run_radar, "get", lambda *a, **k: (_ for _ in ()).throw(OSError("met.ie unreachable")))
    now = datetime.now(timezone.utc)
    monkeypatch.setattr(run_radar, "build_ground", lambda n, g: {"generatedAt": "x", "sourceTime": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "regions": []})
    monkeypatch.setattr(run_radar, "fetch_observations", lambda n: [])
    monkeypatch.setattr(sys, "argv", ["run_radar.py", "--out", str(tmp_path), "--base-url", "http://x"])
    run_radar.main()


def test_ground_still_updates_when_radar_fails(monkeypatch, tmp_path, capsys):
    prev = {"generatedAt": "2026-12-03T20:00:00Z", "radarFiles": ["radar/a.json"], "nowcastFile": "nowcast.json",
            "groundFile": "ground.json", "radars": ["dublin", "shannon"],
            "radarLastSeen": {"dublin": "2026-12-03T19:45:00Z", "shannon": "2026-12-03T19:45:00Z"},
            "freshness": {"ingest": {"sourceTime": "2026-12-03T19:45:04Z", "stale": False},
                          "nowcast": {"sourceTime": "2026-12-03T19:45:04Z", "stale": False},
                          "ground": {"sourceTime": "2026-12-03T19:00:00Z", "stale": False}}}
    run_radar.make_grid  # grid and mask load before the radar engine
    run_main(monkeypatch, tmp_path, prev)
    m = json.loads((tmp_path / "manifest.json").read_text())
    assert (tmp_path / "ground.json").exists()
    assert m["radarFiles"] == ["radar/a.json"] and m["radars"] == ["dublin", "shannon"]
    assert m["radarLastSeen"]["shannon"] == "2026-12-03T19:45:00Z"
    assert m["freshness"]["ingest"]["stale"] is True and m["freshness"]["ground"]["stale"] is False
    assert "changed=true" in capsys.readouterr().out


def test_no_radar_and_no_previous_manifest_fails(monkeypatch, tmp_path):
    with pytest.raises(SystemExit):
        run_main(monkeypatch, tmp_path, None)


def test_manual_last_seen_correction(monkeypatch, tmp_path):
    monkeypatch.setenv("RADAR_LAST_SEEN", "shannon=2026-12-03T19:45:04Z,dublin=2026-01-01T00:00:00Z,bogus=x")
    test_missing_radar_with_no_record_is_counted_from_now(monkeypatch, tmp_path, check=False)
    m = json.loads((tmp_path / "manifest.json").read_text())
    assert m["radarLastSeen"]["shannon"] == "2026-12-03T19:45:04Z"
    assert m["radarLastSeen"]["dublin"] != "2026-01-01T00:00:00Z" and "bogus" not in m["radarLastSeen"]


def test_missing_radar_with_no_record_is_counted_from_now(monkeypatch, tmp_path, check=True):
    scans = [f("d", T0 - timedelta(minutes=5 * i)) for i in range(3)]
    monkeypatch.setattr(run_radar, "fetch_json", lambda url: None)
    monkeypatch.setattr(run_radar, "get", lambda *a, **k: " ".join(scans).encode())
    monkeypatch.setattr(run_radar, "build", lambda *a: {"sourceTime": "2026-12-04T06:00:00Z", "grid": {}, "rainMmh": []})
    monkeypatch.setattr(run_radar, "make_grid", lambda: type("G", (), {"rows": 0, "cols": 0})())
    monkeypatch.setattr(run_radar, "load_clutter_mask", lambda *a: None)
    monkeypatch.setattr(run_radar, "build_nowcast", lambda *a, **k: {"sourceTime": "2026-12-04T06:00:00Z"})
    monkeypatch.setattr(run_radar, "now_utc", lambda: T0 + timedelta(minutes=12))
    monkeypatch.setattr(run_radar, "build_ground", lambda n, g: {"generatedAt": "x", "sourceTime": "2026-12-04T05:36:00Z", "regions": []})
    monkeypatch.setattr(run_radar, "fetch_observations", lambda n: [])
    monkeypatch.setattr(sys, "argv", ["run_radar.py", "--out", str(tmp_path), "--base-url", "http://x", "--backfill", "0"])
    run_radar.main()
    m = json.loads((tmp_path / "manifest.json").read_text())
    if check:
        assert m["radars"] == ["dublin"] and m["radarLastSeen"]["shannon"].startswith("2026-12-04T")


def test_list_scans_merges_dated_folders_when_latest_is_frozen(monkeypatch):
    now = datetime(2026, 12, 9, 19, 47, tzinfo=timezone.utc)
    stale, fresh = f("d", now - timedelta(days=1, hours=8)), f("d", now - timedelta(minutes=7))
    pages = {"/latest/": stale, "/2026/12/09/": stale + fresh, "/2026/12/08/": stale}

    def fake_get(url, timeout=60):
        for k, v in pages.items():
            if url.endswith(k):
                return v.encode()
        raise OSError("404")

    monkeypatch.setattr(run_radar, "get", fake_get)
    assert run_radar.list_scans(now) == sorted({stale, fresh})
    assert run_radar.scan_url(fresh).endswith("/2026/12/09/" + fresh)
