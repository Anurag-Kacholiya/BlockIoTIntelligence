"""Dataset v2 without its per-(class, device) cap: every de-duplicated labelled packet (final task 1 follow-up).

The rules of scripts/build_realistic_dataset.py, except that nothing is sampled:
Rows      every labelled packet of the 24 captures; exact duplicates dropped per capture and time partition, so each
          capture keeps exactly dataset v2's de-duplicated count (checked against realistic_dataset.json).
Features  dataset v2's 41 (its four constant columns dropped), so models differ only in the rows they see.
Splits    B time: the saved session cut points (data/splits/real/session_cuts.parquet), i.e. the same windows as
            dataset v2 and the realistic replay                       -> data/splits/real_time_uncapped
          A random: one row per distinct feature vector and label over all captures, then 70/15/15 within each
            capture (each capture is one class-and-device stratum, so this is split A's stratified rule)
                                                                      -> data/splits/real_random_uncapped
16.3 M rows do not fit in memory at once, so the captures are streamed one at a time into the split files.
Manifests: experiments/manifests/<view>_preparation.json and realistic_dataset_uncapped.json.

  python scripts/build_uncapped_dataset.py
"""

from __future__ import annotations

import json
import platform
import sys
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.common.config import config_hash, load_config, resolve  # noqa: E402
from src.common.crypto import hash_file  # noqa: E402
from src.common.storage import ROOT, git_commit, read_parquet  # noqa: E402
from src.data.preparation.clean import TARGETS, feature_columns  # noqa: E402
from src.data.preparation.realistic import captures, read_events, source_row_ids  # noqa: E402
from src.data.preparation.splits import PARTITIONS, first_seen, row_hashes, stratum_split, time_partition  # noqa: E402

VIEWS = {"real_time_uncapped": "real_time", "real_random_uncapped": "real_random"}   # -> the capped view it mirrors
SCHEMES = {
    "real_time_uncapped": "B without the cap: per session, earliest 70% train / next 15% validation / latest 15% test",
    "real_random_uncapped": "A without the cap: one row per distinct vector and label; 70/15/15 within each capture",
}


class SplitFiles:
    """One view's train/validation/test files, appended capture by capture, with write_parquet-style manifests and
    the per-split counts and feature hashes its preparation manifest reports."""

    def __init__(self, view: str, schema: pa.Schema, features: list[str], lineage: dict):
        self.dir = resolve(load_config("datasets")["paths"]["splits"]) / view
        self.dir.mkdir(parents=True, exist_ok=True)
        self.schema, self.features, self.lineage = schema, features, lineage
        self.writers = {p: pq.ParquetWriter(self.dir / f"{p}.parquet", schema) for p in PARTITIONS}
        self.rows = dict.fromkeys(PARTITIONS, 0)
        self.classes = {p: Counter() for p in PARTITIONS}
        self.devices = {p: Counter() for p in PARTITIONS}
        self.hashes = {p: [] for p in PARTITIONS}           # feature hashes, as cross_split_overlap computes them
        self.test_classes: list[np.ndarray] = []

    def write(self, part: str, df: pd.DataFrame) -> None:
        if df.empty:
            return
        self.writers[part].write_table(pa.Table.from_pandas(df[self.schema.names], schema=self.schema,
                                                            preserve_index=False))
        self.rows[part] += len(df)
        self.classes[part].update(df.Attack_type.value_counts().to_dict())
        self.devices[part].update(df.loc[df.Attack_label == 0, "device_id"].value_counts().to_dict())
        self.hashes[part].append(pd.util.hash_pandas_object(df[self.features], index=False).to_numpy())
        if part == "test":
            self.test_classes.append(df.Attack_type.to_numpy())

    def close(self) -> dict[str, str]:
        hashes = {}
        for part, writer in self.writers.items():
            writer.close()
            path = self.dir / f"{part}.parquet"
            record = {"path": str(path.relative_to(ROOT)), "file_hash": hash_file(path), "rows": self.rows[part],
                      "columns": len(self.schema), "created_at": datetime.now(UTC).isoformat(),
                      "git_commit": git_commit(), "python": platform.python_version(), "pandas": pd.__version__,
                      **self.lineage, "split": part}
            path.with_suffix(".manifest.json").write_text(json.dumps(record, indent=2, default=str))
            hashes[f"splits/{part}"] = record["file_hash"]
        return hashes

    def overlap(self) -> tuple[dict[str, int], dict[str, float]]:
        """cross_split_overlap and seen_in_train_by_class of build_realistic_dataset.py, from the stored hashes."""
        train = np.unique(np.concatenate(self.hashes["train"]))
        cross = {p: int(np.isin(np.concatenate(self.hashes[p]), train).sum()) for p in ("validation", "test")}
        seen = np.isin(np.concatenate(self.hashes["test"]), train)
        by_class = pd.Series(seen).groupby(np.concatenate(self.test_classes)).mean().round(4).to_dict()
        return cross, by_class


def main() -> None:
    t0 = time.time()
    cfg = load_config("datasets")
    real, paths = cfg["realistic"], {k: resolve(v) for k, v in cfg["paths"].items()}
    seed = real["dataset"]["seed"]
    v2 = json.loads((paths["manifests"] / "realistic_dataset.json").read_text())
    v2_views = {v: json.loads((paths["manifests"] / f"{v}_preparation.json").read_text()) for v in VIEWS.values()}
    numeric = v2_views["real_time"]["cleaning"]["numeric_columns"]
    categorical = real["feature_schema"]["categorical_columns"]
    features = numeric + v2_views["real_time"]["cleaning"]["categorical_columns"]
    constant = v2_views["real_time"]["cleaning"]["constant_columns_dropped"]
    cuts = read_parquet(paths["splits"] / "real" / "session_cuts.parquet")
    schema = pq.read_schema(paths["splits"] / "real_time" / "test.parquet").remove_metadata()

    lineage = {"source": v2_views["real_time"]["source"], "preprocessing_version": "2.0.0-uncapped", "seed": seed,
               "config_hash": config_hash("datasets"), "max_rows_per_stratum": None}
    files = {view: SplitFiles(view, schema, features, lineage) for view in VIEWS}
    seen = np.empty(0, dtype=np.uint64)                     # split A: rows already kept, over all captures
    constant_values: dict[str, set] = {c: set() for c in constant}
    per_capture = {}

    for capture in captures():
        df = read_events(capture)
        all_features = feature_columns(df)
        df["time_partition"] = time_partition(df, cuts)
        rows_in = len(df)
        num = [c for c in all_features if c not in categorical]
        df[num] = df[num].replace([np.inf, -np.inf], np.nan)
        bad = df[num].isna().any(axis=1)
        df = df[~bad]
        dup = df.duplicated(subset=all_features + TARGETS + ["time_partition"])   # keeps the earliest (time order)
        df = df[~dup]
        expected = v2["per_capture"][capture]
        if (rows_in, len(df)) != (expected["rows_labelled"], expected["rows_after_dedup"]):
            raise ValueError(f"{capture}: {rows_in:,} labelled / {len(df):,} unique rows, dataset v2 recorded "
                             f"{expected['rows_labelled']:,} / {expected['rows_after_dedup']:,}")
        for c in constant:
            constant_values[c].update(df[c].unique()[:10].tolist())
        df.insert(0, "source_row_id", source_row_ids(capture, df.packet_no))

        for part in PARTITIONS:                             # split B
            files["real_time_uncapped"].write(part, df[df.time_partition == part])
        keep, seen = first_seen(row_hashes(df, features + TARGETS), seen)
        parts = stratum_split(df[keep], seed)              # split A
        for part in PARTITIONS:
            files["real_random_uncapped"].write(part, parts[part])
        per_capture[capture] = {"rows_labelled": rows_in, "rows_after_dedup": len(df),
                                "random_split_rows": int(keep.sum()),
                                **{f"time_{p}": int((df.time_partition == p).sum()) for p in PARTITIONS},
                                **{f"random_{p}": len(parts[p]) for p in PARTITIONS}}
        print(f"{capture:22s} unique={len(df):>9,}  split A rows={int(keep.sum()):>9,}  ({time.time() - t0:.0f}s)",
              flush=True)
        del df, parts

    constant_check = {c: sorted(map(str, v))[:10] for c, v in constant_values.items()}
    for view, mirror in VIEWS.items():
        f = files[view]
        file_hashes = f.close()
        cross, seen_by_class = f.overlap()
        capped = v2_views[mirror]
        manifest = lineage | {
            "git_commit": git_commit(), "scheme": SCHEMES[view], "mirrors": mirror, "canonical_hash": None,
            "cleaning": {
                "rows_labelled": v2["cleaning"]["rows_labelled"],
                "rows_after_dedup": v2["cleaning"]["rows_after_dedup"],
                "rows_after_dedup_with_label_conflict": v2["cleaning"]["rows_after_dedup_with_label_conflict"],
                "max_rows_per_stratum": None,
                "rows_out": sum(f.rows.values()),
                "numeric_columns": numeric,
                "categorical_columns": capped["cleaning"]["categorical_columns"],
                "constant_columns_dropped": constant,
                "constant_columns_values_in_all_rows": constant_check,
            },
            "split_rows": f.rows,
            "split_class_counts": {p: dict(c) for p, c in f.classes.items()},
            "split_device_counts": {p: dict(c) for p, c in f.devices.items()},
            "cross_split_feature_overlap": cross,
            "test_share_seen_in_train_by_class": seen_by_class,
            "views": capped["views"],
            "file_hashes": file_hashes,
        }
        (paths["manifests"] / f"{view}_preparation.json").write_text(json.dumps(manifest, indent=2, default=str))
        print(f"{view}: {f.rows}  overlap={cross}", flush=True)

    summary = lineage | {"git_commit": git_commit(), "per_capture": per_capture,
                         "constant_columns_values_in_all_rows": constant_check, "seconds": round(time.time() - t0, 1)}
    (paths["manifests"] / "realistic_dataset_uncapped.json").write_text(json.dumps(summary, indent=2, default=str))
    print(f"done in {summary['seconds']} s")


if __name__ == "__main__":
    main()
