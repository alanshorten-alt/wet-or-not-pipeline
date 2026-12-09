"""One 5-minute run: ingest the newest radar pair, update history, nowcast, write files.

    python pipeline/run_radar.py --out out --base-url https://<r2 public url>/live

Stateless: the previous manifest and frames are read back from the published
base URL, so a fresh runner needs no cache. Writes only what changed (the new
radar frame, nowcast.json, manifest.json) into --out; publish.mjs uploads it.
Each scan is a Dublin+Shannon pair, or a single-radar scan when the other radar is not publishing (the
manifest's `radars` says which). If radar cannot run, ground.json and manifest.json are still refreshed so
the stations engines do not stall. Prints `changed=true` when files were written.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from nowcast import build_nowcast  # noqa: E402
from stations import build_ground  # noqa: E402
from synoptic import fetch_observations  # noqa: E402
from radar import DUBLIN, SHANNON, build_frame, load_clutter_mask, make_grid, read_volume  # noqa: E402

BASE = "https://opendata2.met.ie/radar"
MASK = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clutter_mask.json")
HISTORY = 12
RADAR_STALE_MIN = 15  # keep in step with src/lib/data.ts
HOLD_MIN = 25   # hold a single-site scan this long while the other radar is still delivering
ALIVE_MIN = 30  # a radar with no file newer than this is treated as down
NEVER = "1970-01-01T00:00:00Z"


def get(url: str, timeout: int = 60) -> bytes:
    # Published files are stored gzipped (publish.mjs), and urllib does not undo Content-Encoding itself.
    req = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": "wet-or-not-pipeline/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
        if r.headers.get("Content-Encoding", "").lower() == "gzip":
            body = gzip.decompress(body)
        return body


def stamp(name: str) -> datetime:
    return datetime.strptime(re.search(r"_(\d{14})\.", name).group(1), "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)


def pairs(listing: list[str], tol_s: int = 150, now: datetime | None = None) -> list[tuple[datetime, str | None, str | None]]:
    """(time, dublin file, shannon file), newest first. A scan is a Dublin+Shannon pair when both radars
    scanned within tol_s of each other. A scan only one radar delivered is kept with None for the other, so an
    outage at one site degrades coverage instead of stopping the run. A recent single-site scan is held back
    while the other radar is still delivering (its files arrive a few minutes apart), so a normal lag never
    shows up as reduced coverage; `now` enables that check."""
    dub = sorted(f for f in listing if f.startswith("T_PAGZ41"))
    sha = sorted(f for f in listing if f.startswith("T_PAGZ40"))
    out = []
    used: set[str] = set()
    for d in dub:
        s = min((f for f in sha if f not in used), key=lambda f: abs((stamp(f) - stamp(d)).total_seconds()), default=None)
        if s and abs((stamp(s) - stamp(d)).total_seconds()) <= tol_s:
            used.add(s)
        else:
            s = None
        out.append((stamp(d), d, s))
    out += [(stamp(s), None, s) for s in sha if s not in used]
    out.sort(key=lambda t: t[0], reverse=True)
    if now is not None:
        newest = {"dublin": max(map(stamp, dub), default=None), "shannon": max(map(stamp, sha), default=None)}
        def alive(site: str) -> bool:
            t = newest[site]
            return t is not None and now - t < timedelta(minutes=ALIVE_MIN)
        def holding(p) -> bool:
            if p[1] and p[2]:
                return False
            other = "shannon" if p[1] else "dublin"
            return now - p[0] < timedelta(minutes=HOLD_MIN) and alive(other)
        out = [p for p in out if not holding(p)]
    return out


def radars_used(pair) -> list[str]:
    return [n for n, f in (("dublin", pair[1]), ("shannon", pair[2])) if f]


def frame_name(source_time: str) -> str:
    return "radar/" + datetime.fromisoformat(source_time.replace("Z", "+00:00")).strftime("%Y%m%dT%H%MZ") + ".json"


def build(pair, grid, mask, tmp) -> dict:
    vols = []
    for f, site in ((pair[1], DUBLIN), (pair[2], SHANNON)):
        if not f:
            continue
        p = os.path.join(tmp, f)
        with open(p, "wb") as fh:
            fh.write(get(scan_url(f)))
        vols.append((read_volume(p), site))
    return build_frame(vols, grid, clutter_mask=mask)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


SCAN_RE = re.compile(r"T_PAGZ4[01]_C_EIDB_\d{14}\.h5")


def scan_url(name: str) -> str:
    """Dated folder URL of a scan. These folders are always current; latest/ has been seen frozen."""
    t = stamp(name)
    return f"{BASE}/{t:%Y/%m/%d}/{name}"


def list_scans(now: datetime) -> list[str]:
    """Scans in latest/ plus today's and yesterday's dated folders. On 2026-12-08 the latest/ listing stopped
    updating at 11:05 UTC while the dated folder kept receiving Dublin scans, so latest/ alone is not trusted."""
    found: set[str] = set()
    urls = [f"{BASE}/latest/"] + [f"{BASE}/{d:%Y/%m/%d}/" for d in (now, now - timedelta(days=1))]
    for u in urls:
        try:
            found.update(SCAN_RE.findall(get(u, 30).decode("latin-1")))
        except Exception as e:  # a missing folder just after midnight is normal
            print(f"could not list {u}: {e}")
    return sorted(found)


def fetch_json(url: str):
    try:
        return json.loads(get(url, 30))
    except Exception as e:  # missing or unreachable history is normal on the first run
        print(f"could not read {url}: {e}")
        return None


def run_radar_engine(a, grid, mask, have: list[str], base_url: str) -> dict | None:
    """Ingest the newest scan, rebuild missing history, nowcast. Writes frames and nowcast.json into a.out.
    Returns None when there is no new scan since the last run; raises when no scan can be read at all."""
    listing = list_scans(now_utc())
    avail = pairs(listing, now=now_utc())
    if not avail:
        raise RuntimeError("no usable scan from either radar in latest/ or the dated folders")
    newest = avail[0]
    seen = {}
    for site, prefix in (("dublin", "T_PAGZ41"), ("shannon", "T_PAGZ40")):
        times = [stamp(f) for f in listing if f.startswith(prefix)]
        if times:
            seen[site] = max(times).strftime("%Y-%m-%dT%H:%M:%SZ")
    frames: dict[str, dict] = {}
    with tempfile.TemporaryDirectory() as tmp:
        new = build(newest, grid, mask, tmp)
        name = frame_name(new["sourceTime"])
        if name in have:
            print("no new scan since the last run")
            return {"unchanged": True, "seen": seen}
        frames[name] = new
        # History: published frames first, then rebuild missing recent slots from latest/.
        for n in have[-(HISTORY - 1):]:
            fr = fetch_json(f"{base_url}/{n}")
            if fr and fr.get("grid") == new["grid"]:
                frames[n] = fr

        def covered(t: datetime) -> bool:
            return any(abs((datetime.fromisoformat(f["sourceTime"].replace("Z", "+00:00")) - t).total_seconds()) <= 150
                       for f in frames.values())

        rebuilt = 0
        for p in avail[1:]:
            if rebuilt >= a.backfill or len(frames) >= HISTORY:
                break
            if newest[0] - p[0] > timedelta(minutes=5 * HISTORY) or covered(p[0]):
                continue
            fr = build(p, grid, mask, tmp)
            fname = frame_name(fr["sourceTime"])
            frames[fname] = fr
            with open(os.path.join(a.out, fname), "w") as fh:
                json.dump(fr, fh, separators=(",", ":"))
            rebuilt += 1

    with open(os.path.join(a.out, name), "w") as fh:
        json.dump(new, fh, separators=(",", ":"))
    ordered = sorted(frames)[-HISTORY:]
    series = [(datetime.fromisoformat(frames[n]["sourceTime"].replace("Z", "+00:00")),
               np.array(frames[n]["rainMmh"], dtype=np.float32).reshape(grid.rows, grid.cols)) for n in ordered]
    nowcast = build_nowcast(series, new["grid"], series[-1][0], now=now_utc())
    with open(os.path.join(a.out, "nowcast.json"), "w") as fh:
        json.dump(nowcast, fh, separators=(",", ":"))
    radars = radars_used(newest)
    if len(radars) < 2:
        print(f"::warning::only the {radars[0]} radar is publishing; coverage is reduced")
    return {"name": name, "ordered": ordered, "nowcast": nowcast, "ingestTime": new["sourceTime"], "radars": radars, "seen": seen}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--base-url", required=True, help="public URL of the published folder, no trailing slash")
    ap.add_argument("--backfill", type=int, default=HISTORY - 1, help="max older frames to rebuild when history is missing")
    a = ap.parse_args()
    base_url = a.base_url.rstrip("/")

    prev = fetch_json(f"{base_url}/manifest.json") or {}
    have = list(prev.get("radarFiles", []))
    grid = make_grid()
    mask = load_clutter_mask(MASK, grid)
    os.makedirs(os.path.join(a.out, "radar"), exist_ok=True)

    # Radar engine. If it cannot run (no scans, Met Éireann unreachable) the ground and synoptic engines
    # still run below, and the manifest keeps the last radar entries so they go stale on screen.
    radar = None
    try:
        radar = run_radar_engine(a, grid, mask, have, base_url)
    except Exception as e:  # noqa: BLE001
        print(f"::warning::radar engine failed, publishing ground data only: {e}")
    if radar and radar.get("unchanged"):
        seen_now, radar = radar["seen"], None
    else:
        seen_now = (radar or {}).get("seen", {})
    if radar is None and not prev:
        sys.exit("no radar and no previous manifest to build on")
    now = now_utc()

    # Stations engine: gauge file is hourly and lags 30-90 minutes. If it fails, keep the last ground
    # file (its readings age on screen) instead of failing the radar run.
    ground = fetch_json(f"{base_url}/ground.json")
    prev_synoptic = (ground or {}).get("synoptic", [])
    try:
        ground = build_ground(now_utc(), ground)
    except Exception as e:  # noqa: BLE001
        print(f"stations engine failed, keeping the previous ground file: {e}")
        if not ground:
            ground = {"generatedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "sourceTime": NEVER, "regions": []}
    # Synoptic engine: hourly observations CSV. On failure keep the previous list (readings age on screen).
    try:
        ground["synoptic"] = fetch_observations(now_utc())
    except Exception as e:  # noqa: BLE001
        print(f"synoptic engine failed, keeping the previous list: {e}")
        ground["synoptic"] = prev_synoptic
    with open(os.path.join(a.out, "ground.json"), "w") as fh:
        json.dump(ground, fh, separators=(",", ":"))

    iso = lambda d: d.strftime("%Y-%m-%dT%H:%M:%SZ")
    age = lambda t: (now - datetime.fromisoformat(t.replace("Z", "+00:00"))).total_seconds() / 60.0
    if radar:
        manifest_core = {"radarFiles": radar["ordered"], "radars": radar["radars"],
                         "ingest": radar["ingestTime"], "nowcast": radar["nowcast"]["sourceTime"]}
        msg = f"frame {radar['name']}, {len(radar['ordered'])} in history, radars {'+'.join(radar['radars'])}"
    else:
        # No new radar data: keep the last radar entries; their freshness is recomputed so they go stale.
        pf = prev["freshness"]
        manifest_core = {"radarFiles": have, "radars": prev.get("radars"),
                         "ingest": pf["ingest"]["sourceTime"], "nowcast": pf["nowcast"]["sourceTime"]}
        msg = "no new radar frame; refreshed ground and manifest only"
    manifest = {
        "generatedAt": iso(now),
        "radarFiles": manifest_core["radarFiles"],
        "nowcastFile": "nowcast.json",
        "groundFile": "ground.json",
        "freshness": {
            "ingest": {"sourceTime": manifest_core["ingest"], "stale": age(manifest_core["ingest"]) > RADAR_STALE_MIN},
            "nowcast": {"sourceTime": manifest_core["nowcast"], "stale": age(manifest_core["nowcast"]) > RADAR_STALE_MIN},
            "ground": {"sourceTime": ground["sourceTime"], "stale": age(ground["sourceTime"]) > 60},
        },
    }
    if manifest_core["radars"]:
        manifest["radars"] = manifest_core["radars"]
    # Last scan time seen per radar at Met Éireann, carried forward across runs, so the app can tell a radar
    # that has been missing for hours from one that is merely late.
    last_seen = {**prev.get("radarLastSeen", {})}
    if prev.get("freshness") and "radarLastSeen" not in prev:  # first run with this field: the last frame used both radars
        last_seen = {site: prev["freshness"]["ingest"]["sourceTime"] for site in prev.get("radars", ["dublin", "shannon"])}
    for site, t in seen_now.items():
        last_seen[site] = max(t, last_seen.get(site, ""))
    # Manual correction (workflow input): "shannon=2026-12-03T19:45:04Z". Never overrides a radar seen at the source.
    for item in filter(None, os.environ.get("RADAR_LAST_SEEN", "").split(",")):
        site, _, t = item.strip().partition("=")
        if site in ("dublin", "shannon") and site not in seen_now and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", t):
            last_seen[site] = t
    if manifest.get("radars") and len(manifest["radars"]) == 1:
        # A radar we have no record of and cannot see at the source: count it as missing from this run, so the
        # app's outage threshold starts instead of waiting forever for a first sighting.
        other = "shannon" if manifest["radars"][0] == "dublin" else "dublin"
        last_seen.setdefault(other, iso(now))
    if last_seen:
        manifest["radarLastSeen"] = last_seen
    with open(os.path.join(a.out, "manifest.json"), "w") as fh:
        json.dump(manifest, fh, separators=(",", ":"))
    print(msg)
    print("changed=true")


if __name__ == "__main__":
    main()
