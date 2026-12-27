#!/usr/bin/env python3
"""Numerical replay against the frozen QDuck V2 recovery Python and recorded poses.

No new dynamics runs. Archived poses are not complete actor inputs. See the
summary for the recorded and reconstructed transition times and provenance.
"""

import argparse
from collections import Counter
from contextlib import redirect_stdout
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
import subprocess
import sys

sys.dont_write_bytecode = True
import numpy as np

DT = 0.02
DETECT, HOLD, GETUP, STAND = range(4)
PHASES = ("DETECT", "HOLD", "GETUP", "STAND")
COS45 = np.float32(np.cos(np.deg2rad(45)))
COS15 = np.float32(np.cos(np.deg2rad(15)))
ARCHIVED = {
    "190173": ("anchors", "natural-back-190173.npz"),
    "84273": ("anchors", "rest-front-84273.npz"),
    "631223": ("anchors", "rest-front-631223.npz"),
    "26011": ("sides", "side-26011.npz"),
    "26022": ("sides", "side-26022.npz"),
}
SYNTHETIC = ("front-handoff", "rear-brake", "rear-boundary", "rear-pitch-boundary", "head-contact")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def lines(values):
    return "".join(json.dumps(value, allow_nan=False, separators=(",", ":")) + "\n"
                   for value in values)


def load_reference(runtime, policies):
    spec = importlib.util.spec_from_file_location("qduck_recovery_reference", runtime)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    roles = read(policies / "roles.json")
    for entry in roles["roles"].values():
        path = policies / entry["file"]
        if digest(path) != entry["sha256"]:
            raise ValueError(f"Frozen recovery hash differs: {path}")
    return module.RecoveryPolicy(policies), roles


class Reference:
    """Host side of FirstStand/protocol.py; the frozen module owns actor routing."""

    def __init__(self, policy):
        self.policy = policy
        self.reset()

    def reset(self):
        self.policy.reset()
        self.phase = DETECT
        self.over = self.upright = self.age = self.frame = self.blocked_age = 0
        self.previous = np.zeros(14, dtype=np.float32)
        self.filtered = np.zeros_like(self.previous)
        self.previous_neck = self.blocked_ref = np.float32(0)

    def step(self, observation, forced=None):
        obs = np.asarray(observation, dtype=np.float32).copy()
        if obs.shape != (61,) or not np.isfinite(obs).all():
            raise ValueError("Expected 61 finite observation values")
        g = obs[3:6]
        up = -g[2] / max(np.linalg.norm(g), np.float32(1e-8))
        neck = np.float32(-.5123) - obs[11]
        folded = neck <= -2.5
        quiet = np.abs(obs[25:27]).max() < .15 and np.linalg.norm(obs[:3]) < .25
        blocked = (self.frame > 0 and g[0] >= 0 and quiet
                   and (up <= .882948 or folded) and self.previous_neck - neck >= .349066)
        if blocked:
            if self.blocked_age == 0 or abs(neck - self.blocked_ref) > .05236:
                self.blocked_ref = neck
                self.blocked_age = 1
            else:
                self.blocked_age += 1
        else:
            self.blocked_age = 0
        head = (g[0] > 0 and up <= .882948 and folded) or self.blocked_age >= 51

        self.over = (self.over + 1 if self.phase in (DETECT, STAND) and (up < COS45 or head)
                     else 0)
        self.upright = self.upright + 1 if self.phase == GETUP and up > COS15 and not head else 0
        next_phase = self.phase
        if forced is not None:
            next_phase = PHASES.index(forced)
        elif self.over >= 8:
            next_phase = HOLD
        elif self.phase == HOLD and self.age >= 50:
            next_phase = GETUP
        elif self.phase == GETUP and self.upright >= 50 and self.policy.getup_handoff_ready:
            next_phase = STAND

        if next_phase != self.phase:
            self.age = 0
            self.previous.fill(0)
            self.filtered.fill(0)
        self.phase = next_phase
        obs[34:48] = self.previous
        raw = self.policy.step(obs, self.phase)
        self.previous = np.asarray(raw, dtype=np.float32).copy()
        if self.previous.shape != (14,) or not np.isfinite(self.previous).all():
            raise ValueError("Recovery actor did not produce 14 finite actions")
        if self.phase == HOLD:
            self.previous.fill(0)
        self.filtered = np.float32(.55) * self.previous + np.float32(.45) * self.filtered
        self.previous_neck = np.float32(-.5123) - self.filtered[5]
        self.age += 1
        self.frame += 1
        return {
            "phase": PHASES[self.phase], "role": self.policy.last_role,
            "raw": self.previous.tolist(), "filtered": self.filtered.tolist(),
            "handoff_ready": bool(self.policy.getup_handoff_ready),
        }


def pose_sample(gx=0., gy=0., pitch_rate=0., roll_rate=0., neck=0.):
    obs = np.zeros(61, dtype=np.float32)
    obs[:2] = [roll_rate, pitch_rate]
    obs[3:6] = [gx, gy, -np.sqrt(1. - gx * gx - gy * gy)]
    obs[11] = neck
    return obs


def synthetic(name):
    up = pose_sample()
    if name == "front-handoff":
        # Stay within the upright angle, but exceed gx=.07 so the last eight
        # completed GETUP frames, rather than the upright count, block STAND.
        return ([up] * 3 + [pose_sample(.84)] * 57 + [pose_sample(.16)] * 65
                + [pose_sample(.06)] * 9 + [up] * 4)
    if name == "head-contact":
        # Tilt below 45 degrees, with the original folded-neck proxy active.
        return [up] * 3 + [pose_sample(.50, neck=2.10)] * 57 + [up] * 57
    braking = {"rear-brake": (.6, -1.9), "rear-boundary": (.5, -1.9),
               "rear-pitch-boundary": (.6, -2.)}
    if name in braking:
        roll, pitch = braking[name]
        return ([up] * 3 + [pose_sample(-.84, roll_rate=roll)] * 57
                + [pose_sample(gy=.85)] * 5 + [pose_sample(gy=.55, pitch_rate=pitch)]
                + [up] * 55)
    raise ValueError(f"Unknown synthetic case: {name}")


def check_synthetic_coverage(name, output):
    actual = [(output[i]["phase"], output[i]["role"], output[i]["handoff_ready"])
              for i in range(len(output))]
    if name == "front-handoff":
        expected = {131: ("GETUP", "PARENT", False), 132: ("GETUP", "PARENT", True),
                    133: ("STAND", "STAY", True)}
    elif name == "head-contact":
        expected = {9: ("DETECT", "WALK", True), 10: ("HOLD", "WALK", True)}
    else:
        landed = "expert" if name == "rear-brake" else "base_rear"
        expected = {60: ("GETUP", "base_rear", True), 64: ("GETUP", "base_rear", True),
                    65: ("GETUP", landed, True), 66: ("GETUP", landed, True)}
    for frame, wanted in expected.items():
        if actual[frame] != wanted:
            raise AssertionError(f"{name} frame {frame}: expected {wanted}, got {actual[frame]}")


def read_scene(path, expected_hash):
    import mujoco

    actual_hash = digest(path)
    if actual_hash != expected_hash:
        raise ValueError(f"Scene hash differs from the original recording: {path}")
    model = mujoco.MjModel.from_xml_path(str(path))
    if (model.nq, model.nv) != (21, 20):
        raise ValueError(f"Unexpected qpos or qvel layout: {path}")
    return model, actual_hash


class Recordings:
    def __init__(self, root):
        self.capture = root / "QDuck-V2-Recovery-20261209-Capture"
        self.demo = root / "DoMi-V2-Complete-Demo-20261209"
        self.walking = root / "Quectel-Pi-M2-3576" / "QDuck-V2-Walking"
        self.frozen = read(self.capture / "ready-frozen.json")
        self.side_meta = read(self.demo / "side.json")
        self.scenes = {}
        # Use the original training conversion, not the adjusted M2 HOME values.
        sys.path.insert(0, str(self.walking / "seed-tree" / "src"))
        with redirect_stdout(sys.stderr):
            from mjlab_microduck.tasks.board_frame import BOARD_J, BOARD_S, HOME, POLICY_JOINTS
        self.j, self.js, self.home, self.joints = BOARD_J, BOARD_J * BOARD_S, HOME, POLICY_JOINTS

    def scene(self, kind):
        if kind not in self.scenes:
            if kind == "anchors":
                path = self.walking / "model" / "robot_qduck_v2_walk.xml"
                expected = self.frozen["sha256"]["QDUCK_V2_MODEL_XML"]
            else:
                path = self.demo.parent / "DoMi-V2-SitStand-20261209-FootLoad" / "model" / "DoMi-contact-10ms.xml"
                expected = self.side_meta["model_sha256"]
            self.scenes[kind] = read_scene(path, expected)
        return self.scenes[kind]

    def case(self, name):
        import mujoco

        kind, filename = ARCHIVED[name]
        model, scene_hash = self.scene(kind)
        if kind == "anchors":
            path = self.capture / "ready-v1-all72" / filename
            with np.load(path, allow_pickle=False) as saved:
                q, trace, first_velocity = saved["qpos"], saved["trace"], saved["v0"]
                fields = saved["fields"].tolist()
                if not np.array_equal(q[0], saved["q0"]):
                    raise ValueError(f"Opening pose does not match the recorded reset: {path}")
            reference = read(self.capture / "verified-recovery" / f"{name}-current-motion.json")
            metrics = {key: reference[key] for key in (
                "first_support", "first_handoff", "stop", "peak_forward_m_s", "max_travel_m",
                "forward_above_025_s")}
        else:
            path = self.demo / filename
            with np.load(path, allow_pickle=False) as saved:
                q, trace = saved["q"], saved["trace"]
            fields = self.side_meta["fields"]
            trial = next(trial for trial in self.side_meta["trials"] if trial["seed"] == int(name))
            metrics = {key: trial[key] for key in (
                "side_contact", "contact_side_projection", "first_handoff_s",
                "handoff_speed_m_s", "success")}
            first_velocity = np.zeros(model.nv)
            first_velocity[[0, 1, 3, 4]] = [trial["trial"][f"impulse_{axis}"]
                                            for axis in ("vx", "vy", "wx", "wy")]
            if self.side_meta["dt_s"] != DT:
                raise ValueError("Expected 50 Hz side recording")
        if q.shape != (len(trace), model.nq) or len(q) < 2:
            raise ValueError(f"Unexpected pose recording: {path}")

        coordinates = [int(model.joint(name).qposadr[0]) for name in self.joints]
        dofs = [int(model.joint(name).dofadr[0]) for name in self.joints]
        observations = np.zeros((len(q) - 1, 61), dtype=np.float32)
        v, rotation = np.empty(model.nv), np.empty(9)
        gyro_pitch = trace[:, fields.index("gyro_pitch")]
        for index, obs in enumerate(observations):
            if index == 0:
                v[:] = first_velocity
            else:
                mujoco.mj_differentiatePos(model, v, DT, q[index - 1].astype(np.float64),
                                          q[index].astype(np.float64))
            pose = q[index].astype(np.float64)
            mujoco.mju_quat2Mat(rotation, pose[3:7])
            obs[:3] = v[3:6]
            obs[1] = gyro_pitch[index]  # This one actor sensor channel was recorded exactly.
            obs[3:6] = -rotation[6:9]
            obs[6:20] = self.j * (pose[coordinates] - self.home)
            obs[20:34] = self.js * v[dofs]
        phases = [PHASES[int(phase)] for phase in trace[:-1, fields.index("phase")]]
        return observations, phases, {
            "source": str(path), "sha256": digest(path), "scene_sha256": scene_hash,
            "exact_original_actor_observation": False,
            "observation": ("recorded qpos for gravity and positions; recorded actor pitch gyro; "
                            "other velocities from backward MuJoCo differences; zero navigation; "
                            "no saved observation noise, bias, or actuator history"),
            "recorded_physics_only": metrics,
        }


def switches(phases):
    return [(i, phase) for i, phase in enumerate(phases) if i == 0 or phase != phases[i - 1]]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive-root", type=Path, required=True,
                        help="Directory containing the original recovery and demo projects")
    parser.add_argument("--policies", type=Path, help="Frozen recovery model directory")
    parser.add_argument("--case", action="append", choices=(*ARCHIVED, *SYNTHETIC))
    parser.add_argument("--mode", choices=("automatic", "recorded-phase"), default="automatic")
    parser.add_argument("--emit", choices=("requests", "expected", "summary"), default="summary")
    parser.add_argument("--runner", type=Path, help="Optional Rust domi-walk-replay executable")
    parser.add_argument("--atol", type=float, default=2e-6)
    args = parser.parse_args()
    root = args.archive_root.resolve()
    frozen = root / "QDuck-V2-Recovery-20261209-Capture" / "verified-recovery" / "policies"
    policies = (args.policies or frozen).resolve()
    bundled = policies / "recovery"
    python_policies = bundled if (bundled / "roles.json").is_file() else policies
    if read(python_policies / "roles.json") != read(frozen / "roles.json"):
        raise ValueError("Recovery roles differ from the frozen reference")
    with redirect_stdout(sys.stderr):
        policy, roles = load_reference(frozen / "runtime.py", python_policies)
    reference = Reference(policy)
    cases = args.case or (list(ARCHIVED) if args.mode == "recorded-phase" else [*ARCHIVED, *SYNTHETIC])
    recordings = Recordings(root) if any(name in ARCHIVED for name in cases) else None
    requests, expected, locations, summary = [], [], [], []
    for name in cases:
        reference.reset()
        if name in ARCHIVED:
            observations, recorded, detail = recordings.case(name)
        elif args.mode == "recorded-phase":
            parser.error("recorded-phase is only valid for archived cases")
        else:
            observations, recorded, detail = synthetic(name), None, {"source": "synthetic boundary"}
        requests.append({"reset": True})
        expected.append({"reset": True})
        locations.append((name, "reset"))
        output = []
        for i, obs in enumerate(observations):
            req = {"observation": obs.tolist()}
            if args.mode == "recorded-phase":
                req["phase"] = recorded[i]
            requests.append(req)
            output.append(reference.step(obs, req.get("phase")))
            locations.append((name, i))
        if recorded is None:
            check_synthetic_coverage(name, output)
        expected.extend(output)
        detail.update({
            "case": name, "frames": len(output),
            "phases": switches([row["phase"] for row in output]),
            "role_counts": dict(Counter(row["role"] for row in output)),
        })
        if recorded is not None:
            detail["archived_phases"] = switches(recorded)
            detail["phase_mismatches_to_archived_sensor_run"] = sum(
                row["phase"] != phase for row, phase in zip(output, recorded))
        summary.append(detail)

    result = {"mode": args.mode, "cases": summary, "model_sha256": {
        name: data["sha256"] for name, data in roles["roles"].items()}}
    if args.runner:
        result["comparison"] = compare(args.runner, policies, requests, expected, locations, args.atol)
    if args.emit == "requests":
        sys.stdout.write(lines(requests))
    elif args.emit == "expected":
        sys.stdout.write(lines(expected))
    else:
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))


def compare(runner, policies, requests, expected, locations, atol):
    completed = subprocess.run([str(runner.resolve()), "--policies", str(policies), "--recovery"],
                               input=lines(requests), stdout=subprocess.PIPE, check=True,
                               encoding="utf-8")
    observed = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
    if len(observed) != len(expected):
        raise ValueError(f"Rust returned {len(observed)} records for {len(expected)} requests")
    maxima = {"raw": 0., "filtered": 0.}
    for location, actual, wanted in zip(locations, observed, expected):
        if "reset" in wanted:
            if actual.get("reset") is not True:
                raise AssertionError(f"{location}: Rust did not reset: {actual}")
            continue
        for key in ("phase", "role", "handoff_ready"):
            if actual.get(key) != wanted[key]:
                raise AssertionError(f"{location} {key}: Rust {actual.get(key)!r}, Python {wanted[key]!r}")
        for key in maxima:
            vector = np.asarray(actual[key], dtype=np.float64)
            if vector.shape != (14,) or not np.isfinite(vector).all():
                raise AssertionError(f"{location}: invalid Rust {key}")
            error = float(np.max(np.abs(vector - wanted[key])))
            maxima[key] = max(maxima[key], error)
            if error > atol:
                raise AssertionError(f"{location} {key}: abs error {error:.8g} exceeds {atol:.8g}")
    return {"frames": sum("reset" not in row for row in expected), "abs_error_max": maxima,
            "tolerance": atol}


if __name__ == "__main__":
    main()
