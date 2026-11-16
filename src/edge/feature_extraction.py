"""Edge feature extraction: per-device time-window statistics on real time (ADR §7.2; add-on after final task 1).

For every message, over the same device's messages in the last w seconds (the message itself included), from
timestamps and TCP payload lengths only:
  win{w}_count      messages
  win{w}_iat_mean   mean gap between consecutive messages (s); w when the message is alone in the window
  win{w}_iat_std    spread of those gaps (s)
  win{w}_len_mean   mean TCP payload length (bytes)
  win{w}_len_std    spread of it
  last_iat          seconds since the device's previous message, capped at the longest window
These are derived features (ADR §8 step 7): the edge computes them after verifying a message, outside its
device-signed payload.

Two implementations with one result: `window_features` computes a whole stream at once (training data) and
`WindowExtractor` one message at a time (the edge, live). Both work on integer microseconds and bytes and apply the
same floating-point operations, so they agree exactly.

`replay_offsets` places one time-split window's traffic on a replay timeline:
  overlay   every capture session starts at 0, as in the realistic replay of tasks 1-3;
  timeline  each device's normal sessions run back to back, and the attacked device's attack sessions happen one
            at a time, spread over its normal traffic and separated by more than the longest window. A window then
            holds one attack and the victim's own traffic, as in a real attack, instead of 14 attacks at once.
"""

from __future__ import annotations

import math
from collections import deque

import numpy as np
import pandas as pd

LENGTH = "tcp.len"
STATS = ("count", "iat_mean", "iat_std", "len_mean", "len_std")
WINDOW_STARTS = {"train": ("start_us", "validation_start_us"), "validation": ("validation_start_us", "test_start_us"),
                 "test": ("test_start_us", "end_us")}


def feature_names(windows: list[int]) -> list[str]:
    return [f"win{w}_{s}" for w in sorted(windows) for s in STATS] + ["last_iat"]


def window_features(device: np.ndarray, offset_us: np.ndarray, length: np.ndarray, windows: list[int]) -> pd.DataFrame:
    """Features of every message of a stream given in send order (each device's offsets non-decreasing)."""
    windows = sorted(windows)
    cap_us = windows[-1] * 1_000_000
    out = {name: np.empty(len(device)) for name in feature_names(windows)}
    for d in pd.unique(device):
        rows = np.flatnonzero(device == d)
        t, size = offset_us[rows].astype(np.int64), length[rows].astype(np.int64)
        gap = np.diff(t, prepend=t[0])
        if (gap < 0).any():
            raise ValueError(f"device {d}: offsets go back in time")
        # Gaps inside a window are at most `w` long: clipping keeps the running sums of squares far from overflow.
        clipped = np.minimum(gap, cap_us + 1_000_000)
        g1, g2 = _running(clipped), _running(clipped * clipped)
        s1, s2 = _running(size), _running(size * size)
        i = np.arange(len(t))
        for w in windows:
            first = np.searchsorted(t, t - w * 1_000_000, side="left")
            stats = _stats(i - first + 1, g1[i + 1] - g1[first + 1], g2[i + 1] - g2[first + 1],
                           s1[i + 1] - s1[first], s2[i + 1] - s2[first], w)
            for name, values in zip(STATS, stats, strict=True):
                out[f"win{w}_{name}"][rows] = values
        out["last_iat"][rows] = np.where(i == 0, float(windows[-1]), np.minimum(gap, cap_us).astype(np.float64) / 1e6)
    return pd.DataFrame(out)


def _running(x: np.ndarray) -> np.ndarray:
    total = np.concatenate([[0], np.cumsum(x, dtype=np.int64)])
    if total[-1] >= 2**62:
        raise OverflowError("window sums out of int64 range")
    return total


def _stats(n, gap_sum, gap_sq, size_sum, size_sq, w):
    """win*_ statistics from exact integer sums, as arrays (the scalar twin is WindowExtractor._stats)."""
    pairs = np.maximum(n - 1, 1).astype(np.float64)
    mean_gap = gap_sum.astype(np.float64) / pairs
    var_gap = gap_sq.astype(np.float64) / pairs - mean_gap * mean_gap
    count = n.astype(np.float64)
    mean_size = size_sum.astype(np.float64) / count
    var_size = size_sq.astype(np.float64) / count - mean_size * mean_size
    return (count, np.where(n >= 2, mean_gap / 1e6, float(w)),
            np.where(n >= 2, np.sqrt(np.maximum(var_gap, 0.0)) / 1e6, 0.0),
            mean_size, np.sqrt(np.maximum(var_size, 0.0)))


class _Window:
    __slots__ = ("w", "w_us", "q", "gap_sum", "gap_sq", "size_sum", "size_sq")

    def __init__(self, w: int):
        self.w, self.w_us, self.q = w, w * 1_000_000, deque()
        self.gap_sum = self.gap_sq = self.size_sum = self.size_sq = 0

    def add(self, t: int, size: int) -> None:
        q = self.q
        if q:
            g = t - q[-1][0]
            self.gap_sum += g
            self.gap_sq += g * g
        q.append((t, size))
        self.size_sum += size
        self.size_sq += size * size
        while t - q[0][0] > self.w_us:
            t0, s0 = q.popleft()
            self.size_sum -= s0
            self.size_sq -= s0 * s0
            g = q[0][0] - t0
            self.gap_sum -= g
            self.gap_sq -= g * g


class WindowExtractor:
    """The edge's live extractor: call observe() for each verified message of its devices, in arrival order."""

    def __init__(self, windows: list[int]):
        self.windows = sorted(windows)
        self.cap_us = self.windows[-1] * 1_000_000
        self.state: dict[str, list[_Window]] = {}
        self.last: dict[str, int] = {}

    def observe(self, device_id: str, offset_us: int, size: int) -> dict[str, float]:
        state = self.state.get(device_id)
        if state is None:
            state = self.state[device_id] = [_Window(w) for w in self.windows]
        features = {}
        for win in state:
            win.add(offset_us, size)
            stats = self._stats(len(win.q), win.gap_sum, win.gap_sq, win.size_sum, win.size_sq, win.w)
            features |= {f"win{win.w}_{name}": value for name, value in zip(STATS, stats, strict=True)}
        last = self.last.get(device_id)
        if last is not None and offset_us < last:
            raise ValueError(f"device {device_id}: offsets go back in time")
        gap = self.cap_us if last is None else min(offset_us - last, self.cap_us)
        features["last_iat"] = float(gap) / 1e6
        self.last[device_id] = offset_us
        return features

    @staticmethod
    def _stats(n: int, gap_sum: int, gap_sq: int, size_sum: int, size_sq: int, w: int) -> tuple[float, ...]:
        pairs = float(max(n - 1, 1))
        mean_gap = float(gap_sum) / pairs
        var_gap = float(gap_sq) / pairs - mean_gap * mean_gap
        count = float(n)
        mean_size = float(size_sum) / count
        var_size = float(size_sq) / count - mean_size * mean_size
        return (count, mean_gap / 1e6 if n >= 2 else float(w), math.sqrt(max(var_gap, 0.0)) / 1e6 if n >= 2 else 0.0,
                mean_size, math.sqrt(max(var_size, 0.0)))


def replay_offsets(packets: pd.DataFrame, cuts: pd.DataFrame, window: str, layout: str, seed: int) -> np.ndarray:
    """Replay offset (µs) of every packet of one time-split window (columns capture, session, ts_us).

    Segments are the window's (capture, session) parts, bounded by the session cut points, and each belongs to its
    capture's device and kind (configs/datasets.yaml). So a packet's place never depends on which other packets of
    the window are replayed. Under `timeline`, segments of one device are separated by more than the longest
    window (edge_iiotset.temporal.windows_seconds)."""
    from src.common.config import load_config
    from src.data.preparation.devices import capture_to_device
    from src.data.preparation.realistic import captures

    lo, hi = WINDOW_STARTS[window]
    kind = {c: spec["kind"] for c, spec in captures().items()}
    seg = pd.DataFrame({"capture": cuts.capture, "session": cuts.session, "seg_start": cuts[lo],
                        "seg_len": cuts[hi] - cuts[lo], "position": 0})
    seg["device_id"] = seg.capture.map(capture_to_device())
    if layout == "timeline":
        gap = (max(load_config("datasets")["edge_iiotset"]["temporal"]["windows_seconds"]) + 1) * 1_000_000
        rng = np.random.default_rng([seed, list(WINDOW_STARTS).index(window)])
        for _, dev in seg.groupby("device_id", sort=True):
            normal = dev[dev.capture.map(kind) == "normal"].sort_values(["capture", "session"])
            starts = np.concatenate([[0], np.cumsum(normal.seg_len.to_numpy() + gap)[:-1]])
            seg.loc[normal.index, "position"] = starts
            attack = dev[dev.capture.map(kind) == "attack"].sort_values(["capture", "session"])
            if len(attack):
                attack = attack.iloc[rng.permutation(len(attack))]
                span = normal.seg_len.sum() + gap * max(len(normal) - 1, 0)
                slack = max(gap, (span - attack.seg_len.sum()) // (len(attack) + 1))
                seg.loc[attack.index, "position"] = slack + np.concatenate(
                    [[0], np.cumsum(attack.seg_len.to_numpy() + slack)[:-1]])
    elif layout != "overlay":
        raise ValueError(f"layout {layout!r}: overlay or timeline")
    m = packets[["capture", "session"]].merge(seg, on=["capture", "session"], how="left", validate="many_to_one")
    return (m.position.to_numpy(dtype=np.int64) + packets.ts_us.to_numpy(dtype=np.int64)
            - m.seg_start.to_numpy(dtype=np.int64))
