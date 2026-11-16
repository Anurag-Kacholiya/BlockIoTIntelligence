"""Time-window features (add-on after final task 1), live: the edge computes them for every verified message exactly
as the batch extractor does for the same stream, and the fog and cloud models use them. Needs dataset v2 and the
real_time_windows models (scripts/build_window_features.py, then train_models.py on that view)."""

import numpy as np
import pytest

from src.common.config import load_config, resolve

SPLITS = resolve(load_config("datasets")["paths"]["splits"])
READY = (SPLITS / "real" / "session_cuts.parquet").exists() \
    and resolve("models/real_time_windows/cloud/current.json").exists()

pytestmark = [pytest.mark.dataset,
              pytest.mark.skipif(not READY, reason="needs dataset v2 and the real_time_windows models")]


@pytest.fixture(autouse=True)
def windows_view(monkeypatch):
    monkeypatch.setenv("BLOCKIOT_VIEW", "real_time_windows")


def test_the_edge_computes_exactly_the_batch_features_and_every_layer_uses_them():
    from src.common.storage import read_parquet
    from src.device.simulator import RealtimeReplay
    from src.edge.feature_extraction import LENGTH, feature_names, replay_offsets, window_features
    from src.edge.service import EdgeNode
    from src.fog.service import FogNode
    from src.pipeline import load_replay_rows

    windows = load_config("datasets")["edge_iiotset"]["temporal"]["windows_seconds"]
    rows, _ = load_replay_rows(4000)
    cuts = read_parquet(SPLITS / "real" / "session_cuts.parquet")
    seed = load_config("datasets")["realistic"]["window_features"]["seed"]
    offsets = replay_offsets(rows, cuts, "test", "timeline", seed)
    sim = RealtimeReplay(rows, offsets_us=offsets)
    edge, fog = EdgeNode("edge-00"), FogNode("fog-00")
    assert edge.windows is not None and set(feature_names(windows)) <= set(fog.model.features)
    live = []
    for batch in sim.batches(256):
        out = edge.process(batch)
        fog.process([out])                                        # the fog model reads the edge's derived features
        live += [[e["derived"][n] for n in feature_names(windows)] for e in out]
    expected = window_features(sim.device_of, (sim.offsets * 1e6).round().astype(np.int64),
                               sim.rows[LENGTH].to_numpy(), windows)
    assert len(live) == len(sim) and np.array_equal(np.asarray(live), expected.to_numpy())


def test_the_pipeline_runs_the_timeline_replay_with_window_models():
    from src.pipeline import run

    r = run(experiment="test_window_features", replay="realistic", n_rows=3000, layout="timeline", log=lambda *a: None)
    assert r["events_processed"] == r["events_in"] == 3000 and r["replay"]["layout"] == "timeline"
    assert {m["layer"] for m in r["accuracy"]} == {"device", "edge", "fog", "cloud"}


def test_models_without_window_features_need_no_extractor(monkeypatch):
    from src.edge.service import EdgeNode

    monkeypatch.setenv("BLOCKIOT_VIEW", "real_time")
    assert EdgeNode("edge-00").windows is None
