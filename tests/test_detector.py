"""Detector adapter contract checks (no GPU, no model download).

Covers the pure device-resolution logic and the result-parsing path of both
backends by injecting a fake model object. Real YOLO inference is a hardware
path excluded from the unit gate (see the benchmark report's narrow-exception
note); here we validate the owned boundary: that raw ultralytics-style results
are mapped to normalised Detection records correctly.
"""

from __future__ import annotations

import sys
from types import SimpleNamespace

import numpy as np
import pytest

from ava.detector import (
    ConventionalDetector,
    Detection,
    FrameResult,
    PromptedDetector,
    _resolve_device,
)

# --- device resolution -------------------------------------------------------


def test_resolve_device_none_is_cpu() -> None:
    assert _resolve_device(None) == "cpu"


def test_resolve_device_index_is_cuda() -> None:
    assert _resolve_device("0") == "cuda"


def test_resolve_device_uuid_is_cuda() -> None:
    assert _resolve_device("GPU-facd1ddc-c4ab-7ac9-0000-ead909e0ec42") == "cuda"


# --- dataclasses -------------------------------------------------------------


def test_detection_defaults_track_id_none() -> None:
    d = Detection(class_id=0, label="person", confidence=0.9,
                  box=(0.1, 0.2, 0.3, 0.5))
    assert d.track_id is None


def test_frame_result_defaults_empty_detections() -> None:
    fr = FrameResult(index=0, timestamp_s=0.0, width=640, height=480)
    assert fr.detections == []


# --- fake ultralytics result -------------------------------------------------


class _Row:
    """Mimics an ultralytics tensor row: indexable and has tolist()."""

    def __init__(self, values):
        self._values = list(map(float, values))

    def __getitem__(self, i):
        return self._values[i]

    def tolist(self):
        return list(self._values)


class _FakeBoxes:
    def __init__(self, xyxy, cls, conf, ids=None):
        self.xyxy = [_Row(b) for b in xyxy]
        self.cls = list(cls)
        self.conf = list(conf)
        self.id = ids

    def __len__(self):
        return len(self.xyxy)


class _FakeResult:
    def __init__(self, boxes, names):
        self.boxes = boxes
        self.names = names


def _fake_model(boxes, names, track=False):
    """A stand-in for an ultralytics YOLO model returning canned results."""

    class _Model:
        def to(self, device):
            return self

        def track(self, frame, **kw):
            return [_FakeResult(boxes, names)]

        def predict(self, frame, **kw):
            return [_FakeResult(boxes, names)]

        def set_classes(self, prompts):
            self.prompts = list(prompts)

    m = _Model()
    return m


# --- conventional detector: result parsing -----------------------------------


def test_conventional_detect_maps_boxes_to_normalised_detections(tmp_path) -> None:
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None,
                               confidence=0.35, iou=0.5)
    # One box in a 100x200 frame (h=100, w=200): x in [0,100], y in [0,200].
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.9], ids=[7])
    det._model = _fake_model(boxes, {0: "person"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(3, 0.3, frame)

    assert isinstance(result, FrameResult)
    assert result.index == 3
    assert result.timestamp_s == pytest.approx(0.3)
    assert (result.width, result.height) == (200, 100)
    assert len(result.detections) == 1
    d = result.detections[0]
    assert d.class_id == 0
    assert d.label == "person"
    assert d.confidence == pytest.approx(0.9)
    # Normalised: x / w, y / h.
    assert d.box == pytest.approx((10 / 200, 20 / 100, 50 / 200, 100 / 100))
    assert d.track_id == 7


def test_conventional_detect_no_boxes_returns_empty(tmp_path) -> None:
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    boxes = _FakeBoxes(xyxy=[], cls=[], conf=[])
    det._model = _fake_model(boxes, {0: "person"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(0, 0.0, frame)
    assert result.detections == []


def test_conventional_detect_unknown_class_uses_id_label(tmp_path) -> None:
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[9], conf=[0.5])
    det._model = _fake_model(boxes, {0: "person"})  # id 9 not in names

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(0, 0.0, frame)
    assert result.detections[0].label == "9"


def test_conventional_detect_without_track_ids(tmp_path) -> None:
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.9], ids=None)
    det._model = _fake_model(boxes, {0: "person"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(0, 0.0, frame)
    assert result.detections[0].track_id is None


def test_conventional_detect_requires_load(tmp_path) -> None:
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    with pytest.raises(AssertionError):
        det.detect(0, 0.0, np.zeros((10, 10, 3), dtype=np.uint8))


# --- prompted detector: result parsing ---------------------------------------


def test_prompted_detect_maps_boxes_to_detections(tmp_path) -> None:
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["person"])
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.8])
    det._model = _fake_model(boxes, {0: "person"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(1, 0.1, frame)

    assert len(result.detections) == 1
    d = result.detections[0]
    assert d.label == "person"
    assert d.confidence == pytest.approx(0.8)
    assert d.box == pytest.approx((10 / 200, 20 / 100, 50 / 200, 100 / 100))
    # Prompted path does not assign track ids.
    assert d.track_id is None


def test_prompted_detect_no_boxes_returns_empty(tmp_path) -> None:
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["car"])
    boxes = _FakeBoxes(xyxy=[], cls=[], conf=[])
    det._model = _fake_model(boxes, {0: "car"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(0, 0.0, frame)
    assert result.detections == []


def test_prompted_detect_requires_load(tmp_path) -> None:
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["person"])
    with pytest.raises(AssertionError):
        det.detect(0, 0.0, np.zeros((10, 10, 3), dtype=np.uint8))


@pytest.mark.parametrize("prompts", [None, []])
def test_prompted_detector_requires_nonempty_prompts(tmp_path, prompts) -> None:
    with pytest.raises(ValueError, match="at least one prompt"):
        PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=prompts)


def test_prompted_detect_drops_out_of_profile_classes(tmp_path) -> None:
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["person", "car"])
    boxes = _FakeBoxes(xyxy=[(0, 0, 1, 1)] * 6,
                       cls=[-1, 0, 1, 2, 10, -0.5], conf=[0.8] * 6)
    det._model = _fake_model(boxes, {0: "wrong", 1: "wrong", 2: "bag"})

    result = det.detect(0, 0.0, np.zeros((10, 10, 3), dtype=np.uint8))

    assert [(d.class_id, d.label) for d in result.detections] == [(0, "person"), (1, "car")]


def test_prompted_detector_preserves_original_prompt_profile(tmp_path) -> None:
    prompts = ["person", "car"]
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=prompts)
    prompts[0] = "bag"
    prompts.append("bike")
    boxes = _FakeBoxes(xyxy=[(0, 0, 1, 1)] * 2, cls=[0, 2], conf=[0.8, 0.8])
    det._model = _fake_model(boxes, {0: "bag", 2: "bike"})

    result = det.detect(0, 0.0, np.zeros((10, 10, 3), dtype=np.uint8))

    assert [(d.class_id, d.label) for d in result.detections] == [(0, "person")]


def test_prompted_load_binds_a_copy_of_the_prompt_profile(tmp_path, monkeypatch) -> None:
    bound = []

    class Model:
        def to(self, device):
            pass

        def set_classes(self, prompts):
            bound.extend(prompts)
            prompts.clear()

    monkeypatch.setitem(sys.modules, "ultralytics", SimpleNamespace(YOLO=lambda _: Model()))
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["person", "car"])

    det.load()

    assert bound == ["person", "car"]
    assert det.prompts == ("person", "car")


# --- loaded-model guard: the assert passes when a model is present -----------


def test_conventional_detect_loaded_model_passes_guard(tmp_path) -> None:
    # A loaded (fake) model satisfies the load-required guard; detect proceeds.
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.9], ids=[3])
    det._model = _fake_model(boxes, {0: "person"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(0, 0.0, frame)
    assert len(result.detections) == 1


def test_prompted_detect_loaded_model_passes_guard(tmp_path) -> None:
    # A loaded (fake) model satisfies the load-required guard; detect proceeds.
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["person"])
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.8])
    det._model = _fake_model(boxes, {0: "person"})

    frame = np.zeros((100, 200, 3), dtype=np.uint8)
    result = det.detect(0, 0.0, frame)
    assert len(result.detections) == 1


# --- tracker reset (per-camera isolation) ------------------------------------


class _FakeTracker:
    """Stands in for a ByteTrack instance that exposes reset()."""

    def __init__(self):
        self.reset_calls = 0

    def reset(self):
        self.reset_calls += 1


def test_conventional_reset_tracker_clears_persistent_trackers(tmp_path) -> None:
    # A loaded model caches one predictor holding the persistent tracker.
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.9], ids=[3])
    model = _fake_model(boxes, {0: "person"})
    tracker = _FakeTracker()
    model.predictor = type("P", (), {"trackers": [tracker]})()
    det._model = model

    det.reset_tracker()

    assert tracker.reset_calls == 1


def test_conventional_reset_tracker_noop_without_model(tmp_path) -> None:
    # Before load() there is no predictor to reset; the call must not raise.
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)

    det.reset_tracker()  # must not raise


def test_conventional_reset_tracker_noop_without_predictor(tmp_path) -> None:
    # A model that has never run track() holds no predictor yet.
    det = ConventionalDetector(tmp_path / "yolo26n.pt", device=None)
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.9], ids=[3])
    det._model = _fake_model(boxes, {0: "person"})

    det.reset_tracker()  # must not raise


def test_prompted_reset_tracker_is_noop(tmp_path) -> None:
    # The prompted path assigns no track IDs; reset is a harmless no-op.
    det = PromptedDetector(tmp_path / "yoloe.pt", device=None, prompts=["person"])
    boxes = _FakeBoxes(xyxy=[(10, 20, 50, 100)], cls=[0], conf=[0.8])
    det._model = _fake_model(boxes, {0: "person"})

    det.reset_tracker()  # must not raise
