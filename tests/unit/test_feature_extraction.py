"""Time-window features (add-on after final task 1): the live extractor equals the batch one exactly; windows are
causal and per device; the timeline layout keeps attacks apart."""

import numpy as np
import pandas as pd
import pytest

from src.edge.feature_extraction import WindowExtractor, feature_names, replay_offsets, window_features

WINDOWS = [1, 5, 30, 60]


def _stream(n=4000, seed=0):
    """Three devices with bursts, ties, idle gaps longer than the longest window, and payload sizes 0-1460."""
    rng = np.random.default_rng(seed)
    gaps = np.where(rng.random(n) < 0.02, rng.integers(61_000_000, 200_000_000, n), rng.integers(0, 400_000, n))
    gaps[rng.random(n) < 0.1] = 0                                    # equal timestamps
    t = np.cumsum(gaps)
    device = rng.choice(["a", "b", "c"], size=n)
    size = rng.choice([0, 1, 52, 1460], size=n)
    return device, t, size


def _live(device, t, size):
    ex = WindowExtractor(WINDOWS)
    return pd.DataFrame([ex.observe(d, int(o), int(s)) for d, o, s in zip(device, t, size, strict=True)])


def test_live_and_batch_extractors_agree_exactly():
    device, t, size = _stream()
    batch, live = window_features(device, t, size, WINDOWS), _live(device, t, size)
    assert list(batch.columns) == list(live.columns) == feature_names(WINDOWS)
    assert np.array_equal(batch.to_numpy(), live.to_numpy())


def test_window_statistics_by_hand():
    t = np.array([0, 500_000, 1_000_000, 3_000_000])                 # 0, 0.5, 1 and 3 s
    f = window_features(np.array(["a"] * 4), t, np.array([10, 20, 30, 40]), WINDOWS)
    assert f.win1_count.tolist() == [1, 2, 3, 1]                       # [t - 1 s, t], the message itself included
    assert f.win5_count.tolist() == [1, 2, 3, 4]
    assert f.win1_iat_mean.tolist() == [1.0, 0.5, 0.5, 1.0]            # alone in its window: the window length
    assert f.win5_iat_mean.iloc[3] == 1.0 and f.win5_iat_std.iloc[3] == pytest.approx(np.std([0.5, 0.5, 2.0]))
    assert f.win5_len_mean.iloc[3] == 25 and f.win5_len_std.iloc[3] == pytest.approx(np.std([10, 20, 30, 40]))
    assert f.last_iat.tolist() == [60.0, 0.5, 0.5, 2.0]


def test_windows_are_per_device_and_causal():
    device, t, size = _stream(seed=1)
    full = window_features(device, t, size, WINDOWS)
    only_a = window_features(device[device == "a"], t[device == "a"], size[device == "a"], WINDOWS)
    assert np.array_equal(full[device == "a"].to_numpy(), only_a.to_numpy())       # other devices never count
    head = window_features(device[:1000], t[:1000], size[:1000], WINDOWS)
    assert np.array_equal(full.iloc[:1000].to_numpy(), head.to_numpy())             # later messages never count


def test_time_going_back_is_refused():
    with pytest.raises(ValueError):
        window_features(np.array(["a", "a"]), np.array([5, 4]), np.array([0, 0]), WINDOWS)
    ex = WindowExtractor(WINDOWS)
    ex.observe("a", 5, 0)
    with pytest.raises(ValueError):
        ex.observe("a", 4, 0)


def _cuts():
    """Window cut points for the attacked device's normal capture (two sessions) and three attack captures."""
    rows = [("temperature_humidity", 0, 0, 7_000_000_000), ("temperature_humidity", 1, 10**13, 3_000_000_000),
            ("xss", 0, 2 * 10**13, 900_000_000), ("ddos_udp", 0, 3 * 10**13, 60_000_000),
            ("backdoor", 0, 4 * 10**13, 400_000_000), ("distance", 0, 5 * 10**13, 200_000_000)]
    return pd.DataFrame([{"capture": c, "session": s, "start_us": a, "validation_start_us": a + d,
                          "test_start_us": a + 2 * d, "end_us": a + 3 * d} for c, s, a, d in rows])


def _packets(cuts, window="test", per_segment=50):
    lo, hi = {"train": ("start_us", "validation_start_us"), "test": ("test_start_us", "end_us")}[window]
    return pd.concat([pd.DataFrame({"capture": c.capture, "session": c.session,
                                    "ts_us": np.linspace(getattr(c, lo), getattr(c, hi), per_segment).astype(np.int64)})
                      for c in cuts.itertuples()], ignore_index=True)


def test_overlay_starts_every_session_at_zero():
    cuts = _cuts()
    p = _packets(cuts)
    off = replay_offsets(p, cuts, "test", "overlay", seed=42)
    assert (pd.Series(off).groupby([p.capture, p.session]).min() == 0).all()


def test_timeline_runs_normal_sessions_back_to_back_and_attacks_one_at_a_time():
    cuts = _cuts()
    p = _packets(cuts)
    off = replay_offsets(p, cuts, "test", "timeline", seed=42)
    span = p.assign(off=off).groupby(["capture", "session"]).off.agg(["min", "max"])
    th = span.loc["temperature_humidity"]
    assert th.loc[0, "min"] == 0 and th.loc[1, "min"] == th.loc[0, "max"] + 61_000_000   # back to back, 61 s apart
    attacks = span.loc[["xss", "ddos_udp", "backdoor"]].sort_values("min")
    assert (attacks["min"].to_numpy()[1:] - attacks["max"].to_numpy()[:-1] > 60_000_000).all()   # never two at once
    assert attacks["min"].min() > 0 and attacks["max"].max() < th.loc[1, "max"]           # over the victim's traffic
    assert span.loc["distance"].loc[0, "min"] == 0                                         # other devices unchanged
    again = replay_offsets(p.iloc[::-1].reset_index(drop=True), cuts, "test", "timeline", seed=42)
    assert np.array_equal(again[::-1], off)                                                # placement ignores order
    assert not np.array_equal(replay_offsets(p, cuts, "test", "timeline", seed=43), off)   # the seed sets the order
