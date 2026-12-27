"""Drive the original DoMi walking scene or replay its observations in the Rust port."""

import argparse
from contextlib import ExitStack
import importlib.util
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.dont_write_bytecode = True
import numpy as np

# Verified M2 runtime coordinates, including ID 34 at index 9. The simulator
# HOME uses different physical coordinates, while both graphs expect relative
# positions in the same 14-joint board frame.
M2_HOME = np.array([
    .0782, .0614, 1.2164, .6504, .2347, -.5123, -.4924, .0337, .0874,
    .0123, -.0430, -.0092, -1.4021, -.8237, -.2945,
])
POLICY_SLOTS = np.r_[0:9, 10:15]
POLICY_SIGNS = np.array([1., 1., 1., 1., 1., -1., -1., 1., 1., 1., 1., 1., 1., 1.])


def dump(stream, value):
    stream.write(json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n")


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Reference:
    def __init__(self, module, directory):
        self.module = module
        self.driver = module.MotionDriver(directory)
        self.policy = self.driver.policy
        self.infer_targets = self.policy.targets
        self.command = None
        self.policy.targets = self.capture_command

    @property
    def previous(self):
        return self.driver.previous

    def capture_command(self, observations, requests):
        outputs, self.command = self.infer_targets(observations, requests)
        return outputs, self.command

    def step(self, observation, request):
        policy = self.policy
        mode = int(self.module.directions(request.reshape(1, 3))[0])
        direction = self.module.DIRECTIONS[mode]
        effective = policy.config["modes"][direction]
        if mode == 0 and policy.outgoing[0] is not None:
            outgoing = policy.outgoing[0]
            if policy.remaining[0] or (policy.request_mode[0] > 0 and outgoing.get("stop_dwell_frames", 0)):
                effective = outgoing
        applied = self.driver.step(observation, request)
        return {
            "mode": direction,
            "expert": effective["expert"],
            "command": self.command[0].tolist(),
            "raw": self.driver.previous[0].tolist(),
            "filtered": applied.tolist(),
            "remaining_stop_frames": int(policy.remaining[0]),
        }


class Rust:
    def __init__(self, executable, directory, stack, log):
        config = json.loads((directory / "motion.json").read_text(encoding="utf-8"))
        config["files"] = {key: str(directory / file) for key, file in config["files"].items()}
        self.policy = SimpleNamespace(config=config)
        self.previous = np.zeros((1, 14), dtype=np.float32)
        self.process = subprocess.Popen(
            [str(executable), "--policies", str(directory)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=log, text=True, encoding="utf-8",
        )
        stack.callback(self.close)

    def close(self):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.process.stdout.close()

    def step(self, observation, request, use_sensors=False):
        if use_sensors:
            positions = M2_HOME.copy()
            velocities = np.zeros_like(M2_HOME)
            positions[POLICY_SLOTS] += POLICY_SIGNS * observation[6:20]
            velocities[POLICY_SLOTS] = POLICY_SIGNS * observation[20:34]
            input_fields = {"sensors": {
                "gyro": observation[0:3].tolist(), "gravity": observation[3:6].tolist(),
                "positions_rad": positions.tolist(), "velocities_raw_rad_s": velocities.tolist(),
            }}
        else:
            input_fields = {"observation": observation.tolist()}
        dump(self.process.stdin, {**input_fields, "request": request.tolist()})
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise RuntimeError("Rust runner closed the replay stream; see rust.stderr")
        result = json.loads(line)
        self.previous = np.asarray(result["raw"], dtype=np.float32).reshape(1, 14)
        return result


class RecordedDriver:
    def __init__(self, driver, out, stack):
        self.driver = driver
        self.policy = driver.policy
        self.requests = stack.enter_context((out / "requests.jsonl").open("w", encoding="utf-8"))
        self.frames = stack.enter_context((out / "frames.jsonl").open("w", encoding="utf-8"))
        self.tick = 0

    @property
    def previous(self):
        return self.driver.previous

    def step(self, observation, request):
        observation = np.asarray(observation, dtype=np.float32)
        request = np.asarray(request, dtype=np.float32)
        row = {"observation": observation.tolist(), "request": request.tolist()}
        dump(self.requests, row)
        result = self.driver.step(observation, request)
        corrected = observation.copy()
        corrected[48:51] = result["command"]
        dump(self.frames, {"tick": self.tick, **row, "policy_input": corrected.tolist(), **result})
        self.tick += 1
        if self.tick % 50 == 0:
            self.requests.flush()
            self.frames.flush()
        return np.asarray(result["filtered"], dtype=np.float32)


def closed_loop(args):
    # The reference writes motion.json/npz. Redirect its output to the new test
    # directory while using its original scene, thresholds and control sequence.
    os.environ["QDUCK_V2_MODEL_XML"] = str(args.scene)
    reference = load("training_record_motion", args.demo / "record_motion.py")
    runtime = load("training_motion_runtime", args.policies / "runtime.py")
    with ExitStack() as stack:
        if args.device:
            import protocol
            factory = protocol.ManagerBasedRlEnv
            stack.enter_context(patch.object(
                protocol, "ManagerBasedRlEnv", lambda cfg, device: factory(cfg, device=args.device),
            ))
        if args.runner:
            log = stack.enter_context((args.out / "rust.stderr").open("w", encoding="utf-8"))
            driver = Rust(args.runner, args.policies, stack, log)
        else:
            driver = Reference(runtime, args.policies)
        recorder = RecordedDriver(driver, args.out, stack)
        reference.ROOT = args.out
        reference.PACKAGE = args.policies
        reference.load_module = lambda *_: SimpleNamespace(
            MotionDriver=lambda _: recorder, DIRECTIONS=runtime.DIRECTIONS, TARGETS=runtime.TARGETS,
        )
        reference.main()
        if recorder.tick == 0:
            raise AssertionError("original motion test produced no frames")
    print(f"Closed loop passed on {recorder.tick} frames: {args.out}", flush=True)


def recorded_track(args):
    """Make a comparison fixture from recorded poses when the original input stream is unavailable."""
    from hashlib import sha256
    import mujoco
    from mjlab_microduck.tasks.board_frame import BOARD_J, BOARD_S, HOME, POLICY_JOINTS

    trace_path = args.demo / "motion.npz"
    metadata = json.loads((args.demo / "motion.json").read_text(encoding="utf-8"))
    scene_sha = sha256(args.scene.read_bytes()).hexdigest()
    if scene_sha != metadata["model_sha256"]:
        raise ValueError("recorded motion cannot be matched to this MuJoCo scene")
    with np.load(trace_path) as trace:
        positions = trace["q"].astype(np.float64)
    model = mujoco.MjModel.from_xml_path(str(args.scene))
    if positions.shape[1] != model.nq or abs(metadata["dt_s"] - .02) > 1e-9:
        raise ValueError("unexpected recorded position or sample rate")
    coord = [int(model.joint(name).qposadr[0]) for name in POLICY_JOINTS]
    dof = [int(model.joint(name).dofadr[0]) for name in POLICY_JOINTS]
    runtime = load("training_motion_runtime", args.policies / "runtime.py")
    commands = dict(zip(runtime.DIRECTIONS, runtime.TARGETS))
    requested = np.zeros((len(positions) - 1, 3), dtype=np.float32)
    for clip in metadata["clips"]:
        requested[clip["begin"]:clip["stop_command"]] = commands[clip["id"]]
    indices = list(range(len(requested)))
    if args.compact:
        indices = list(range(4))
        for clip in metadata["clips"]:
            if clip["id"] == "balance":
                indices.extend(range(clip["begin"], clip["begin"] + 6))
                continue
            stop = clip["stop_command"]
            follow = 16 if clip["id"] == "forward" else 3
            indices.extend(range(max(clip["begin"], stop - 6), stop + follow))

    # Saved poses carry neither instantaneous velocities nor the exact sensor
    # histories. Differentiate every 20 ms in MuJoCo's tangent coordinates.
    velocities = np.zeros((len(positions), model.nv))
    for tick in range(1, len(positions)):
        mujoco.mj_differentiatePos(model, velocities[tick], .02,
                                  positions[tick - 1], positions[tick])
    rotation = np.empty(9)
    with ExitStack() as stack:
        driver = Reference(runtime, args.policies)
        hashes = {name: sha256(Path(file).read_bytes()).hexdigest()
                  for name, file in driver.policy.config["files"].items()}
        if hashes != metadata["policy_sha256"]:
            raise ValueError("policies do not match the recording")
        recorder = RecordedDriver(driver, args.out, stack)
        for tick in indices:
            request = requested[tick]
            coords = positions[tick]
            mujoco.mju_quat2Mat(rotation, coords[3:7])
            observation = np.zeros(61, dtype=np.float32)
            observation[0:3] = velocities[tick, 3:6]
            observation[3:6] = -rotation[6:9]
            observation[6:20] = BOARD_J * (coords[coord] - HOME)
            observation[20:34] = BOARD_J * BOARD_S * velocities[tick, dof]
            observation[34:48] = recorder.previous[0]
            observation[48:51] = request
            recorder.step(observation, request)

    with (args.out / "provenance.json").open("w", encoding="utf-8") as stream:
        dump(stream, {
            "frames": len(indices),
            "scene_sha256": scene_sha,
            "recorded_qpos_sha256": sha256(trace_path.read_bytes()).hexdigest(),
            "policy_sha256": hashes,
            "exact_original_actor_observations": False,
            "velocity_source": "backward MuJoCo position differences over 20 ms, zero at first frame",
            "position_source": "recorded simulation joint positions with the training HOME and signs",
            "gravity_source": "recorded free-joint quaternion",
            "history_source": "recomputed ONNX actions, no recorded encoder bias or IMU noise",
            "purpose": "numerical replay of identical input through Python and Rust, not a physics run",
            "source_ticks": indices if args.compact else None,
        })
    print(f"Recorded-track replay fixture: {len(indices)} frames, {args.out}", flush=True)


def compare(args):
    maxima = {key: 0.0 for key in ("command", "raw", "filtered")}
    if args.sensors:
        maxima.update(policy_observation=0.0, targets_rad=0.0)
    largest = {}
    mismatches = []
    count = 0
    with ExitStack() as stack:
        if args.actual:
            replay = stack.enter_context(args.actual.open(encoding="utf-8"))
        else:
            log = stack.enter_context((args.out / "rust.stderr").open("w", encoding="utf-8"))
            runtime = Rust(args.runner, args.policies, stack, log)
        expected = stack.enter_context((args.reference / "frames.jsonl").open(encoding="utf-8"))
        requests = stack.enter_context((args.reference / "requests.jsonl").open(encoding="utf-8"))
        actual = stack.enter_context((args.out / "frames.jsonl").open("w", encoding="utf-8"))
        for tick, (want, request) in enumerate(itertools.zip_longest(expected, requests)):
            if want is None or request is None:
                raise AssertionError("frame and request count differ")
            want, request = json.loads(want), json.loads(request)
            if args.actual:
                line = replay.readline()
                if not line:
                    raise AssertionError(f"actual replay stops before reference tick {tick}")
                got = json.loads(line)
            else:
                got = runtime.step(np.asarray(request["observation"]), np.asarray(request["request"]), args.sensors)
            dump(actual, {"tick": tick, **got})
            for key in ("mode", "expert", "remaining_stop_frames"):
                if got[key] != want[key]:
                    mismatches.append({"tick": tick, "field": key, "expected": want[key], "actual": got[key]})
            if args.sensors:
                targets = M2_HOME.copy()
                targets[POLICY_SLOTS] += POLICY_SIGNS * want["filtered"]
                want["targets_rad"] = targets
                want["policy_observation"] = want["policy_input"]
            for key in maxima:
                a, b = np.asarray(want[key]), np.asarray(got[key])
                if a.shape != b.shape or not np.isfinite(b).all():
                    raise AssertionError(f"invalid {key} at tick {tick}")
                error = float(np.max(np.abs(a - b)))
                if error > maxima[key]:
                    maxima[key], largest[key] = error, tick
            count += 1
        if args.actual and replay.read(1):
            raise AssertionError("actual replay has more frames than the reference")

    summary = {"frames": count, "tolerance": args.atol, "max_abs": maxima,
               "max_error_frame": largest, "discrete_mismatches": mismatches}
    with (args.out / "comparison.json").open("w", encoding="utf-8") as stream:
        dump(stream, summary)
    print(json.dumps(summary), flush=True)
    if not count or mismatches or max(maxima.values()) > args.atol:
        raise AssertionError("Rust replay did not match the training reference")


def main():
    workspace = Path(__file__).resolve().parents[2]
    external = workspace.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("closed-loop", "recorded-track", "compare"))
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--policies", type=Path, default=external / "QDuck-V2-Recovery-20261209-Capture/verified-motion/policies")
    parser.add_argument("--demo", type=Path, default=external / "DoMi-V2-Complete-Demo-20261209")
    parser.add_argument("--scene", type=Path, default=external / "DoMi-V2-FullAssembly-20261209/model/DoMi.xml")
    parser.add_argument("--runner", type=Path)
    parser.add_argument("--device", choices=("cpu", "cuda:0"), help="override only the original physics device")
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--actual", type=Path, help="already captured Rust JSONL, for example from isolated ARM64 replay")
    parser.add_argument("--sensors", action="store_true", help="replay input through the 15-joint runtime observation adapter")
    parser.add_argument("--compact", action="store_true", help="keep short sections covering all six inputs and stop dwell")
    parser.add_argument("--atol", type=float, default=2e-6)
    args = parser.parse_args()
    if args.mode == "compare" and (bool(args.runner) == bool(args.actual) or not args.reference):
        parser.error("compare requires --reference and exactly one of --runner or --actual")
    for key in ("out", "policies", "demo", "scene", "runner", "reference", "actual"):
        if getattr(args, key) is not None:
            setattr(args, key, getattr(args, key).resolve())
    args.out.mkdir(parents=True, exist_ok=False)
    {"closed-loop": closed_loop, "recorded-track": recorded_track, "compare": compare}[args.mode](args)


if __name__ == "__main__":
    main()
