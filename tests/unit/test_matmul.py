"""P7: matrix multiplication workload runs through the same interface."""

import numpy as np

from workloads import get_workload
from workloads.matmul import BlockedMatmul, decode, encode, sequential_matmul


def test_encode_roundtrip():
    a = np.arange(12, dtype=np.float32).reshape(3, 4)
    assert np.array_equal(decode(encode(a)), a)


def test_split_merge_correct():
    w = get_workload("matmul")
    params = {"n": 96, "seed": 3}
    shared = w.shared(params)
    chunks = w.split(params, [10, 0, 50, 36])
    parts = [w.run_chunk(c, "cpu", 1, shared) for c in chunks]
    r = w.merge(params, parts)
    assert r["complete"] and r["correct"]
    assert abs(r["checksum"] - sequential_matmul(96, 3)["checksum"]) < 1e-2


def test_missing_rows_detected():
    w = BlockedMatmul()
    params = {"n": 32}
    chunks = w.split(params, [16, 16])
    r = w.merge(params, [w.run_chunk(chunks[0], shared=w.shared(params))])
    assert not r["complete"] and not r["correct"]


def test_corrupted_result_detected():
    w = BlockedMatmul()
    params = {"n": 64}
    part = w.run_chunk(w.split(params, [64])[0], shared=w.shared(params))
    c = decode(part["c_rows"]).copy()
    c[5, 5] += 10.0
    part["c_rows"] = encode(c)
    assert not w.merge(params, [part])["correct"]
