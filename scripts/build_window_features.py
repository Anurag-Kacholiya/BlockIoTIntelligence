"""Time-window features for dataset v2's time split (add-on after final task 1; src/edge/feature_extraction.py).

For each time-split window (train, validation, test), every labelled packet of the 24 captures is placed on the
replay timeline (configs/datasets.yaml realistic.window_features) and each device's stream gets the edge's window
statistics. They are computed on all of the window's traffic, before de-duplication and sampling, and joined to
dataset v2's rows by packet:
  data/splits/real_time_windows/{train,validation,test}.parquet   split B + the window features
  data/splits/real_windows/canonical.parquet                      every dataset v2 row + them (leave-one-device-out)
Robustness test sets, the same test rows with the features recomputed:
  data/splits/real_time_windows_reordered/test.parquet   timeline with the attacks in another order (seed + 1)
  data/splits/real_time_windows_overlay/test.parquet     every capture session from 0, as the replay of tasks 1-3
Last, the pipeline's own path is checked: the whole test window is replayed (RealtimeReplay, timeline) and the edge's
live extractor must give exactly the stored features for every packet.

  python scripts/build_window_features.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.common.config import config_hash, load_config, resolve  # noqa: E402
from src.common.storage import git_commit, read_parquet, write_parquet  # noqa: E402
from src.data.preparation.realistic import TIMING_COLUMNS, captures, source_row_ids, window_packets  # noqa: E402
from src.data.preparation.splits import PARTITIONS  # noqa: E402
from src.edge.feature_extraction import (  # noqa: E402
    LENGTH,
    WindowExtractor,
    feature_names,
    replay_offsets,
    window_features,
)


def window_stream(window: str, cuts: pd.DataFrame, layout: str, seed: int, windows: list[int]) -> pd.DataFrame:
    """Every labelled packet of one window in replay order (RealtimeReplay's), with its window features."""
    packets = pd.concat([window_packets(c, window, cuts, columns=[*TIMING_COLUMNS, LENGTH]).drop(columns="offset_us")
                         for c in captures()], ignore_index=True)
    offsets = replay_offsets(packets, cuts, window, layout, seed)
    order = np.lexsort((packets.packet_no.to_numpy(), pd.factorize(packets.capture, sort=True)[0], offsets))
    packets, offsets = packets.iloc[order].reset_index(drop=True), offsets[order]
    features = window_features(packets.device_id.to_numpy(), offsets, packets[LENGTH].to_numpy(), windows)
    row_id = pd.concat([source_row_ids(c, g.packet_no) for c, g in packets.groupby("capture", sort=False)])
    features.insert(0, "source_row_id", row_id.sort_index().to_numpy())
    return features


def attach(rows: pd.DataFrame, features: pd.DataFrame, names: list[str]) -> pd.DataFrame:
    """rows + their packets' window features; every row must have exactly one."""
    out = rows.merge(features[["source_row_id", *names]], on="source_row_id", how="left", validate="one_to_one")
    if out[names[0]].isna().any():
        raise ValueError(f"{int(out[names[0]].isna().sum())} rows have no window features")
    return out


def check_pipeline_parity(test_features: pd.DataFrame, cuts: pd.DataFrame, layout: str, seed: int,
                          windows: list[int]) -> dict:
    """Replay the whole test window as the pipeline does and run the edge's live extractor on every message."""
    from src.device.simulator import RealtimeReplay
    from src.edge.service import offset_us
    from src.pipeline import load_replay_rows

    rows, _ = load_replay_rows(10**12)
    sim = RealtimeReplay(rows, offsets_us=replay_offsets(rows, cuts, "test", layout, seed))
    ex, live, ids = WindowExtractor(windows), [], []
    for batch in sim.batches(4096):
        for e in batch:
            live.append(list(ex.observe(e["device_id"], offset_us(e), int(e["values"][LENGTH])).values()))
            ids.append(e["source_row_id"])
    names = feature_names(windows)
    stored = test_features.set_index("source_row_id").loc[ids, names].to_numpy()
    identical = bool(np.array_equal(np.asarray(live), stored))
    if not identical:
        raise ValueError("the edge's live features differ from the stored ones")
    return {"messages": len(ids), "identical": identical}


def main() -> None:
    t0 = time.time()
    cfg = load_config("datasets")
    windows = cfg["edge_iiotset"]["temporal"]["windows_seconds"]
    layout, seed = cfg["realistic"]["window_features"]["layout"], cfg["realistic"]["window_features"]["seed"]
    names = feature_names(windows)
    splits, manifests = resolve(cfg["paths"]["splits"]), resolve(cfg["paths"]["manifests"])
    cuts = read_parquet(splits / "real" / "session_cuts.parquet")
    canonical = read_parquet(splits / "real" / "canonical.parquet")

    per_window, stream_packets = {}, {}
    for window in PARTITIONS:
        f = window_stream(window, cuts, layout, seed, windows)
        stream_packets[window] = len(f)
        rows = canonical.loc[canonical.time_partition == window, ["source_row_id"]]
        per_window[window] = attach(rows, f, names)
        if window == "test":
            test_stream = f
        print(f"{window:10s} {len(f):>10,} packets ({layout} layout); {len(rows):,} dataset v2 rows "
              f"({time.time() - t0:.0f}s)", flush=True)
        del f
    window_cols = pd.concat(per_window.values(), ignore_index=True)

    lineage = {"window_features": {"windows_seconds": windows, "layout": layout, "seed": seed, "features": names,
                                   "stream_packets": stream_packets},
               "config_hash": config_hash("datasets"), "git_commit": git_commit()}
    canonical_w = attach(canonical, window_cols, names)
    write_parquet(canonical_w, splits / "real_windows" / "canonical.parquet",
                  lineage | {"rows_from": "data/splits/real/canonical.parquet"})

    base = json.loads((manifests / "real_time_preparation.json").read_text())
    file_hashes = {}
    for part in PARTITIONS:
        rows = read_parquet(splits / "real_time" / f"{part}.parquet")
        rec = write_parquet(attach(rows, window_cols, names), splits / "real_time_windows" / f"{part}.parquet",
                            lineage | {"split": part, "rows_from": f"data/splits/real_time/{part}.parquet"})
        file_hashes[f"splits/{part}"] = rec["file_hash"]
    test_rows = read_parquet(splits / "real_time" / "test.parquet")
    for name, (alt_layout, alt_seed) in {"reordered": ("timeline", seed + 1), "overlay": ("overlay", seed)}.items():
        f = window_stream("test", cuts, alt_layout, alt_seed, windows)
        alt = lineage["window_features"] | {"layout": alt_layout, "seed": alt_seed}
        write_parquet(attach(test_rows, f, names), splits / f"real_time_windows_{name}" / "test.parquet",
                      lineage | {"window_features": alt, "split": "test",
                                 "rows_from": "data/splits/real_time/test.parquet"})
        print(f"test window, {name}: {alt_layout} seed {alt_seed} ({time.time() - t0:.0f}s)", flush=True)

    parity = check_pipeline_parity(test_stream, cuts, layout, seed, windows)
    print(f"pipeline parity: {parity} ({time.time() - t0:.0f}s)", flush=True)

    views = {k: dict(v) for k, v in base["views"].items()}
    for layer in ("edge", "fog", "cloud"):                 # the device layer has no window: it sees one message
        views[layer]["features"] = views[layer]["features"] + names
        views[layer]["n_features"] = len(views[layer]["features"])
    manifest = base | lineage | {
        "scheme": base["scheme"] + "; plus time-window features computed at the edge (derived)",
        "cleaning": base["cleaning"] | {"numeric_columns": base["cleaning"]["numeric_columns"] + names},
        "views": views, "file_hashes": file_hashes,
        "window_features": lineage["window_features"] | {"pipeline_parity": parity},
    }
    (manifests / "real_time_windows_preparation.json").write_text(json.dumps(manifest, indent=2, default=str))
    print(f"done in {time.time() - t0:.0f} s")


if __name__ == "__main__":
    main()
