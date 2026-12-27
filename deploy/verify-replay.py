#!/usr/bin/env python3
"""Validate replay shape and report model inference times from the ARM64 binary."""
import argparse
from collections import Counter
import json
from math import ceil, floor, isfinite, tau
from pathlib import Path


def vector(item, length):
    return (isinstance(item, list) and len(item) == length
            and all(type(value) in (int, float) and isfinite(value) for value in item))


JOINTS = (20, 21, 22, 23, 24, 30, 31, 32, 33, 34, 10, 11, 12, 13, 14)
# SCS logical encoder baseline, in JOINT_IDS order from duck-control/src/model.rs.
NOMINAL = (0.0782, 0.0614, 1.2164, 0.6504, 0.2347, -0.5123, -0.4924,
           0.0337, 0.0874, 0.0123, -0.0430, -0.0092, -1.4021, -0.8237, -0.2945)


class EncoderLimits:
    def __init__(self, calibration):
        self.entries = []
        self.pending = set(calibration.get("limits_pending", ()))
        for id, nominal in zip(JOINTS, NOMINAL, strict=True):
            key = str(id)
            zero, sign = calibration["zero"][key], calibration["sign"][key]
            lower, upper = calibration["lim"][key]
            if sign not in (-1, 1) or not 0 <= lower < upper <= 4095 or not lower <= zero <= upper:
                raise SystemExit(f"Invalid saved calibration for servo {id}")
            self.entries.append((id, nominal, zero, sign, lower, upper))
        self.below = Counter()
        self.above = Counter()

    def check(self, targets):
        for (id, nominal, zero, sign, lower, upper), angle in zip(self.entries, targets, strict=True):
            count = zero + sign * (angle - nominal) / (tau / 4096)
            rounded = floor(count + 0.5) if count >= 0 else ceil(count - 0.5)
            if rounded < lower:
                self.below[id] += 1
            if rounded > upper:
                self.above[id] += 1


def verify(frames_in, frames_out, limits):
    experts, latency = set(), []
    for index, (sample, result) in enumerate(zip(frames_in, frames_out, strict=True), 1):
        if sample.get("reset") is True:
            if result.get("reset") is not True:
                raise SystemExit(f"Missing reset acknowledgement at frame {index}")
            continue
        if not (vector(sample.get("observation"), 61) and vector(sample.get("request"), 3)
                and vector(result.get("raw"), 14) and vector(result.get("filtered"), 14)
                and vector(result.get("command"), 3)):
            raise SystemExit(f"Invalid observation or action shape at frame {index}")
        expert = result.get("expert")
        if expert not in {"line-5879", "robust-5500", "stand"}:
            raise SystemExit(f"Unknown expert at frame {index}")
        experts.add(expert)
        elapsed = result.get("inference_ms")
        if type(elapsed) not in (int, float) or not isfinite(elapsed) or elapsed < 0:
            raise SystemExit(f"Missing or invalid inference timing at frame {index}")
        if limits is not None:
            target = result.get("targets_rad")
            if not vector(target, len(JOINTS)):
                raise SystemExit(f"Missing 15-joint pre-safety targets at frame {index}")
            limits.check(target)
        latency.append(elapsed)
    if len(experts) != 3 or not latency:
        raise SystemExit("All three walking experts must be exercised")
    latency.sort()
    print(f"frames={len(latency)} experts={','.join(sorted(experts))} "
          f"inference_ms_p50={latency[ceil(len(latency)/2)-1]:.3f} "
          f"p95={latency[ceil(len(latency)*0.95)-1]:.3f} max={latency[-1]:.3f} "
          f"over_20ms={sum(elapsed > 20 for elapsed in latency)}")
    if limits is not None:
        below = ','.join(f'{id}:{count}' for id, count in sorted(limits.below.items())) or 'none'
        above = ','.join(f'{id}:{count}' for id, count in sorted(limits.above.items())) or 'none'
        print(f"pre_safety_limit_check pending={len(limits.pending & set(JOINTS))}/{len(JOINTS)} "
              f"crossed_samples={sum(limits.below.values()) + sum(limits.above.values())} "
              f"below_by_servo={below} above_by_servo={above}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--calibration", type=Path)
    args = parser.parse_args()
    limits = EncoderLimits(json.loads(args.calibration.read_bytes())) if args.calibration else None
    with args.input.open() as request, args.output.open() as response:
        verify(map(json.loads, request), map(json.loads, response), limits)


if __name__ == "__main__":
    main()
