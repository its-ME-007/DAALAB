"""Binary / JSON chunk wire format (common/wire.py)."""

import numpy as np
import pytest

from common import wire


def _sample():
    return {"a": wire.nd(np.arange(6, dtype=np.float32).reshape(2, 3)), "n": 3, "s": "x",
            "nested": [{"b": wire.nd(np.ones(4, dtype=np.float64))}, 1.5], "empty": wire.nd(np.zeros((0, 4), np.float32))}


def test_binary_roundtrip():
    out = wire.unpack(wire.pack(_sample()))
    assert np.array_equal(out["a"], np.arange(6, dtype=np.float32).reshape(2, 3))
    assert out["nested"][0]["b"].dtype == np.float64 and out["nested"][1] == 1.5
    assert out["empty"].shape == (0, 4) and out["n"] == 3 and out["s"] == "x"


def test_json_fallback_roundtrip():
    import json

    j = json.loads(json.dumps(wire.to_jsonable(_sample())))
    assert np.array_equal(wire.as_array(j["a"]), np.arange(6, dtype=np.float32).reshape(2, 3))
    assert wire.as_array(j["nested"][0]["b"]).dtype == np.float64


def test_binary_is_smaller_than_json():
    import json

    obj = {"x": wire.nd(np.random.default_rng(0).standard_normal((256, 256)).astype(np.float32))}
    assert len(wire.pack(obj)) < 0.8 * len(json.dumps(wire.to_jsonable(obj)))


def test_corrupt_frames_rejected():
    frame = wire.pack(_sample())
    with pytest.raises(ValueError):
        wire.unpack(frame[:-3])
    with pytest.raises(ValueError):
        wire.unpack(b"nope" + frame)
