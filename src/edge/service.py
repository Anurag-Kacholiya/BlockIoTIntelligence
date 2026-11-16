"""Edge Intelligence: gate, preprocess + binary attack inference, forward to fog (ADR §4.2, §7.4, Phase 4).

Preprocessing (scaling/encoding, fitted on train only) is inside the registered model pipeline, so
the edge applies exactly the transformation the model was trained with. When the deployed models use time-window
features (src/edge/feature_extraction.py), the edge computes them for every verified message, in arrival order, and
attaches them as event["derived"] for its own model and the fog's and cloud's.
"""

from __future__ import annotations

from datetime import timedelta

from src.cloud.model_registry import DeployedModel
from src.common.config import load_config
from src.common.schemas import Layer
from src.device.simulator import REPLAY_EPOCH
from src.edge.feature_extraction import LENGTH, WindowExtractor, feature_names
from src.edge.ingest import IngestGate


class EdgeNode:
    layer = Layer.EDGE

    def __init__(self, edge_id: str, ledger=None, validate_schema: bool = True):
        self.edge_id = edge_id
        self.model = DeployedModel(Layer.EDGE)
        windows = load_config("datasets")["edge_iiotset"]["temporal"]["windows_seconds"]
        self.windows = WindowExtractor(windows) if set(feature_names(windows)) & set(self.model.features) else None
        self.gate = IngestGate(validate_schema)
        self.ledger = ledger
        self.rejected: list[tuple[str, str]] = []   # (event_id, reason)

    def process(self, events: list[dict]) -> list[dict]:
        accepted = []
        for event in events:
            reason = self.gate.check(event)
            if reason is None and self.ledger is not None:
                reason = self.ledger.verify_event(event)
            if reason is None:
                self.gate.commit(event)
                accepted.append(event)
            else:
                self.rejected.append((event["event_id"], reason))

        if self.windows is not None:
            for event in accepted:
                event["derived"] = self.windows.observe(event["device_id"], offset_us(event),
                                                        int(event["values"][LENGTH]))
        predictions, confidence, attack_prob = self.model.predict(accepted)
        for event, pred, conf, p_attack in zip(accepted, predictions, confidence, attack_prob, strict=True):
            event["edge_id"] = self.edge_id
            event["edge_inference"] = {"model_id": self.model.model_id, "prediction": int(pred), "score": conf,
                                       "attack_probability": p_attack}
        if self.ledger is not None:
            self.ledger.commit_processed(accepted)
        return accepted


def offset_us(event: dict) -> int:
    """A message's replay time in whole microseconds, as the window statistics use it."""
    return (event["timestamp"] - REPLAY_EPOCH) // timedelta(microseconds=1)
