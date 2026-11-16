"""Where the time-window features help and where they mislead (add-on after final task 1).

Compares the real_time models (packet features) with the real_time_windows models (plus window features) on the
same rows, and writes to experiments/results/realistic_windows/:
  analysis_validation.csv   every model's validation macro-F1, from its provenance record (what selection saw)
  analysis_class_f1.csv     fog and cloud F1 per class, validation and test windows
  analysis_edge.csv         the edge's detection rate per attack class and false-alarm rate per sensor, on validation,
                            test and the overlay test set
  analysis_importance.csv   share of each forest's importance that falls on window features

  python scripts/analyze_window_features.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pandas as pd
from sklearn.metrics import f1_score

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.cloud.model_registry import DeployedModel, layer_dir  # noqa: E402
from src.common.config import load_config, resolve  # noqa: E402
from src.common.schemas import Layer  # noqa: E402
from src.common.storage import read_columns  # noqa: E402
from src.edge.feature_extraction import feature_names  # noqa: E402

VIEWS = {"packet features": "real_time", "plus window features": "real_time_windows"}
SPLITS = resolve(load_config("datasets")["paths"]["splits"])
TEST_SETS = {"validation": SPLITS / "real_time_windows" / "validation.parquet",
             "test": SPLITS / "real_time_windows" / "test.parquet",
             "test, every session from 0": SPLITS / "real_time_windows_overlay" / "test.parquet"}


def models(view: str) -> dict[Layer, DeployedModel]:
    os.environ["BLOCKIOT_VIEW"] = view
    return {layer: DeployedModel(layer) for layer in (Layer.EDGE, Layer.FOG, Layer.CLOUD)}


def main() -> None:
    out = resolve(load_config("base")["paths"]["results"]) / "realistic_windows"
    windows = set(feature_names(load_config("datasets")["edge_iiotset"]["temporal"]["windows_seconds"]))
    validation, class_f1, edge, importance = [], [], [], []
    for label, view in VIEWS.items():
        os.environ["BLOCKIOT_VIEW"] = view
        for layer in (Layer.DEVICE, Layer.EDGE, Layer.FOG, Layer.CLOUD):
            d = layer_dir(layer)
            deployed = json.loads((d / "current.json").read_text())["model_id"]
            for record in sorted(d.glob(f"{layer.name.lower()}-*.json")):
                r = json.loads(record.read_text())
                validation.append({"features": label, "layer": layer.name.lower(), "family": r["family"],
                                   "deployed": r["model_id"] == deployed,
                                   "validation_f1_macro": r["metrics"]["f1_macro"]})
        deployed_models = models(view)
        for part, path in TEST_SETS.items():
            for layer, m in deployed_models.items():
                target = "Attack_label" if layer == Layer.EDGE else "Attack_type"
                data = read_columns(path, [*dict.fromkeys([*m.features, "Attack_type", "Attack_label", "device_id"])])
                pred = m.model.predict(data[m.features])
                if layer == Layer.EDGE:
                    flag = pred.astype(int) == 1
                    attack, normal = data.Attack_label == 1, data.Attack_label == 0
                    by_class = pd.Series(flag[attack]).groupby(data.Attack_type[attack].to_numpy()).mean()
                    by_device = pd.Series(flag[normal]).groupby(data.device_id[normal].to_numpy()).mean()
                    edge += [{"features": label, "set": part, "kind": "detection_rate", "of": k, "value": v}
                             for k, v in by_class.items()]
                    edge += [{"features": label, "set": part, "kind": "false_alarm_rate", "of": k, "value": v}
                             for k, v in by_device.items()]
                    edge += [{"features": label, "set": part, "kind": "detection_rate", "of": "all attacks",
                              "value": flag[attack].mean()},
                             {"features": label, "set": part, "kind": "false_alarm_rate", "of": "all normal traffic",
                              "value": flag[normal].mean()}]
                elif part != "test, every session from 0":
                    classes = sorted(data[target].unique())
                    scores = f1_score(data[target], pred, labels=classes, average=None)
                    class_f1 += [{"features": label, "set": part, "layer": layer.name.lower(), "class": c, "f1": s}
                                 for c, s in zip(classes, scores, strict=True)]
        for layer, m in deployed_models.items():
            clf = m.model[-1]
            if hasattr(clf, "feature_importances_"):
                names = m.model[0].get_feature_names_out()
                share = sum(v for n, v in zip(names, clf.feature_importances_, strict=True) if n in windows)
                importance.append({"features": label, "layer": layer.name.lower(), "family": m.record["family"],
                                   "window_feature_importance_share": share})
    pd.DataFrame(validation).to_csv(out / "analysis_validation.csv", index=False)
    pd.DataFrame(class_f1).to_csv(out / "analysis_class_f1.csv", index=False)
    pd.DataFrame(edge).to_csv(out / "analysis_edge.csv", index=False)
    pd.DataFrame(importance).to_csv(out / "analysis_importance.csv", index=False)
    print(pd.DataFrame(validation).to_string(index=False))
    print(pd.DataFrame(importance).to_string(index=False))


if __name__ == "__main__":
    main()
