#!/usr/bin/env python3
"""Resolve rust-full.yml lane selection and runner classes.

Configuration arrives as environment variables and results are appended to
$GITHUB_OUTPUT. A table of every lane, whether it runs and why not, is
appended to $GITHUB_STEP_SUMMARY. Run with --self-test to execute the unit
tests; ci.yml does.
"""

import json
import os
import sys


HOSTED = {
    "linux": "ubuntu-24.04",
    "linux-arm": "ubuntu-24.04-arm",
    "archive": "ubuntu-22.04-arm",
    "macos": "macos-latest",
    "windows": "windows-latest",
}

# The fourth label is a capability claim. A build box is labelled `build`;
# `d3d11` and `metal` are reserved for machines that genuinely have them, so
# that a mislabelled lane queues rather than failing at runtime.
FLEET = {
    "linux": ["self-hosted", "Linux", "X64", "build"],
    "linux-arm": ["self-hosted", "Linux", "ARM64", "build"],
    # The archive must be built on Ubuntu 22.04 (glibc 2.35), which no fleet
    # build pool guarantees, so the fleet class builds it on the 22.04 larger
    # runner rather than on whatever ARM64 machine answers `build`.
    "archive": "ubuntu-22.04-arm-xlarge",
    "macos": ["self-hosted", "macOS", "ARM64", "build"],
    "windows": ["self-hosted", "Windows", "X64", "build"],
}

LARGER = {
    "linux": "ubuntu-24.04-xlarge",
    "linux-arm": "ubuntu-24.04-arm-xlarge",
    "archive": "ubuntu-22.04-arm-xlarge",
    "macos": "macos-latest-xlarge",
    "windows": "windows-latest-16-cores",
}

# The GPU lane is self-hosted by definition: there is no hosted or billed
# CUDA equivalent to choose between, so no runner-class input governs it.
GPU_RUNNER = ["self-hosted", "Linux", "X64", "CUDA"]

# Events that cannot carry a fork's code. Anything not named here is
# untrusted: an allowlist of events under which to *check* reopens on
# every new event type, and workflow_run and pull_request_target are
# both associated with fork contributions and run with the base repo's
# token and secrets, though not a fork's head -- no checkout here takes
# a ref:. Unlike yocto-build, an untrusted event here degrades to hosted
# runners rather than failing -- there is a hosted fallback, so refusing
# outright would be gratuitous.
TRUSTED_EVENTS = frozenset({"push", "workflow_dispatch", "schedule", "merge_group"})

CLASSES = {"hosted": HOSTED, "fleet": FLEET, "larger": LARGER}
LANE_NAMES = {"host", "hardware", "gpu"}


class LaneError(ValueError):
    pass


def map_class(cls, kind):
    if cls not in CLASSES:
        raise LaneError(f"unknown runner-class '{cls}' (use hosted|fleet|larger)")
    return CLASSES[cls][kind]


def parse_lanes(raw):
    """Parse the comma-separated lane set.

    `all` expands to host+hardware, preserving its prior meaning exactly.
    `gpu` is never implied by `all`: every migrated repository passes `all`,
    and two CUDA machines cannot absorb the whole fleet's Full tier.
    """
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    if not tokens:
        raise LaneError("lanes must not be empty (use all|host|hardware|gpu)")
    lanes = set()
    for token in tokens:
        if token == "all":
            lanes |= {"host", "hardware"}
        elif token in LANE_NAMES:
            lanes.add(token)
        else:
            raise LaneError(f"unknown lane '{token}' (use all|host|hardware|gpu)")
    return lanes


def parse_boards(raw):
    """Parse the comma-separated board entries into matrix entries.

    Each entry is one or more runner labels joined by `+`, all of which the
    runner must carry: `imx95-frdm+ara240` selects FRDM boards fitted with an
    Ara240. `runner` keeps the entry as written, for job and artifact names;
    `labels` is what `runs-on` takes.
    """
    entries = []
    seen = set()
    for entry in (e.strip() for e in (raw or "").split(",")):
        if not entry:
            continue
        labels = [label.strip() for label in entry.split("+")]
        if not all(labels):
            raise LaneError(f"board entry '{entry}' has an empty label")
        runner = "+".join(labels)
        # Labels match case-insensitively and a label set is unordered, so
        # `a+b` and `B+a` select the same runners. A second such entry would
        # schedule the same job again, and an identical one would also upload
        # its artifacts under the same name and fail the run.
        key = frozenset(label.lower() for label in labels)
        if len(key) != len(labels):
            raise LaneError(f"board entry '{runner}' repeats a label")
        if key in seen:
            raise LaneError(f"board entry '{runner}' selects the same labels "
                            "as an earlier entry")
        seen.add(key)
        entries.append({"runner": runner, "labels": ["self-hosted", *labels]})
    return entries


def is_trusted(env):
    """Whether the triggering event cannot carry a fork's code."""
    event = env.get("EVENT") or ""
    if event in TRUSTED_EVENTS:
        return True
    if event == "pull_request":
        return env.get("PR_HEAD_REPO") == env.get("REPO")
    return False


def resolve(env):
    lanes = parse_lanes(env.get("LANES", "all"))
    classes = {
        "linux": env.get("CLASS_LINUX") or "hosted",
        "linux-arm": env.get("CLASS_ARM") or "hosted",
        "macos": env.get("CLASS_MAC") or "hosted",
        "windows": env.get("CLASS_WIN") or "hosted",
    }

    same_repo = is_trusted(env)

    do_host = "host" in lanes
    do_hardware = "hardware" in lanes
    do_gpu = "gpu" in lanes and bool((env.get("GPU_ARGS") or "").strip())

    if not same_repo:
        # A fork PR's pre-command and build scripts are attacker-controlled.
        # Self-hosted capacity must be unreachable from one.
        classes = {kind: "hosted" for kind in classes}
        do_hardware = False
        do_gpu = False

    boards = parse_boards(env.get("BOARDS"))
    if not boards:
        do_hardware = False
    board_matrix = boards if do_hardware else []

    return {
        "linux": map_class(classes["linux"], "linux"),
        "linux_arm": map_class(classes["linux-arm"], "linux-arm"),
        # The on-target archive takes the arm lane's class on Ubuntu 22.04,
        # whose glibc 2.35 every board can load.
        "archive": map_class(classes["linux-arm"], "archive"),
        "macos": map_class(classes["macos"], "macos"),
        "windows": map_class(classes["windows"], "windows"),
        "gpu": GPU_RUNNER,
        "do_host": do_host,
        "do_arm": do_host,
        "do_macos": do_host and (env.get("SKIP_MAC") or "") != "true",
        "do_windows": do_host and (env.get("SKIP_WIN") or "") != "true",
        "do_hardware": do_hardware,
        "do_gpu": do_gpu,
        "do_nightly": (env.get("NIGHTLY") or "false"),
        "same_repo": same_repo,
        "board_matrix": board_matrix,
    }


def _runner(value):
    return ", ".join(value) if isinstance(value, list) else value


def lane_summary(env, result):
    """Return (lane, runs, detail) rows: the runner when it runs, why not otherwise."""
    raw = (env.get("LANES") or "all").strip()
    lanes = parse_lanes(raw)
    untrusted = (f"`{env.get('EVENT') or 'unknown'}` events can carry a fork's code "
                 "and never reach self-hosted runners")
    no_host = f"`lanes: {raw}` selects no host lane"
    rows = [
        ("Linux x86_64", result["do_host"], _runner(result["linux"]) if result["do_host"] else no_host),
        ("Linux aarch64", result["do_arm"], _runner(result["linux_arm"]) if result["do_arm"] else no_host),
    ]
    for name, key, skip, flag in (("macOS", "do_macos", "SKIP_MAC", "skip-macos"),
                                  ("Windows", "do_windows", "SKIP_WIN", "skip-windows")):
        if result[key]:
            detail = _runner(result[key[3:]])
        elif not result["do_host"]:
            detail = no_host
        else:
            detail = f"`{flag}: {env.get(skip)}`"
        rows.append((name, result[key], detail))
    if result["do_gpu"]:
        detail = _runner(result["gpu"])
    elif "gpu" not in lanes:
        detail = f"`lanes: {raw}` selects no gpu lane; `all` never implies it"
    elif not (env.get("GPU_ARGS") or "").strip():
        detail = "`gpu-args` is empty"
    else:
        detail = untrusted
    rows.append(("CUDA GPU", result["do_gpu"], detail))
    if result["do_hardware"]:
        for board in result["board_matrix"]:
            rows.append((f"Board {board['runner']}", True, _runner(board["labels"])))
    else:
        if "hardware" not in lanes:
            detail = f"`lanes: {raw}` selects no hardware lane"
        elif not result["same_repo"]:
            detail = untrusted
        else:
            detail = "`boards` is empty"
        rows.append(("Boards", False, detail))
    if str(result["do_nightly"]).lower() != "true":
        rows.append(("Feature combinations", False, "`nightly: false`"))
    elif not (env.get("HACK_ARGS") or "").strip():
        rows.append(("Feature combinations", False, "`hack-args` is empty"))
    else:
        rows.append(("Feature combinations", True, _runner(result["linux"])))
    return rows


def summary_markdown(rows):
    lines = ["### Lanes", "", "| Lane | Runs | Runner, or why it is skipped |", "|---|---|---|"]
    for lane, runs, detail in rows:
        lines.append(f"| {lane} | {'yes' if runs else '**skipped**'} | {detail} |")
    return "\n".join(lines) + "\n"


def _emit(result, stream):
    for key, value in result.items():
        if key in ("linux", "linux_arm", "archive", "macos", "windows", "gpu"):
            stream.write(f"{key}={json.dumps(value)}\n")
        elif key == "board_matrix":
            stream.write(f"board_matrix<<EOF\n{json.dumps(value)}\nEOF\n")
        elif isinstance(value, bool):
            stream.write(f"{key}={'true' if value else 'false'}\n")
        else:
            stream.write(f"{key}={value}\n")


def main():
    try:
        result = resolve(os.environ)
    except LaneError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            _emit(result, handle)
    else:
        _emit(result, sys.stdout)
    summary = summary_markdown(lane_summary(os.environ, result))
    print(summary)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(summary + "\n")
    return 0


def _self_test() -> int:
    failures = []

    def check(label, got, want):
        if got != want:
            failures.append(f"{label}: got {got!r}, want {want!r}")

    def check_raises(label, fn):
        try:
            fn()
        except LaneError:
            return
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{label}: raised {type(exc).__name__}, want LaneError")
            return
        failures.append(f"{label}: did not raise")

    # `all` keeps its exact prior meaning and never implies gpu.
    check("all", parse_lanes("all"), {"host", "hardware"})
    check("host", parse_lanes("host"), {"host"})
    check("hardware", parse_lanes("hardware"), {"hardware"})
    check("gpu alone", parse_lanes("gpu"), {"gpu"})
    check("host,gpu", parse_lanes("host,gpu"), {"host", "gpu"})
    check("all,gpu", parse_lanes("all,gpu"), {"host", "hardware", "gpu"})
    check("whitespace", parse_lanes(" host , gpu "), {"host", "gpu"})
    check_raises("unknown lane", lambda: parse_lanes("bogus"))
    check_raises("empty lanes", lambda: parse_lanes("   "))

    # The windows and macos fleet tuples claim build capability, not graphics.
    check("fleet windows", map_class("fleet", "windows"),
          ["self-hosted", "Windows", "X64", "build"])
    check("fleet macos", map_class("fleet", "macos"),
          ["self-hosted", "macOS", "ARM64", "build"])
    check("hosted linux", map_class("hosted", "linux"), "ubuntu-24.04")
    check("larger linux", map_class("larger", "linux"), "ubuntu-24.04-xlarge")
    check("larger archive", map_class("larger", "archive"), "ubuntu-22.04-arm-xlarge")
    check("hosted archive", map_class("hosted", "archive"), "ubuntu-22.04-arm")
    check("fleet archive", map_class("fleet", "archive"), "ubuntu-22.04-arm-xlarge")
    for cls in CLASSES:
        check(f"{cls} archive is Ubuntu 22.04",
              map_class(cls, "archive").startswith("ubuntu-22.04-"), True)
    check_raises("unknown class", lambda: map_class("bogus", "linux"))

    base = {
        "LANES": "all", "BOARDS": "imx8mp-evk", "CLASS_LINUX": "fleet",
        "CLASS_ARM": "fleet", "CLASS_MAC": "hosted", "CLASS_WIN": "hosted",
        "EVENT": "push", "REPO": "EdgeFirstAI/hal", "GPU_ARGS": "",
    }

    r = resolve(base)
    check("same-repo hardware", r["do_hardware"], True)
    check("board matrix", r["board_matrix"],
          [{"runner": "imx8mp-evk", "labels": ["self-hosted", "imx8mp-evk"]}])

    # A `+` entry is a label set; each comma-separated entry is one job.
    check("label set", parse_boards("imx95-frdm+ara240, rpi5"),
          [{"runner": "imx95-frdm+ara240",
            "labels": ["self-hosted", "imx95-frdm", "ara240"]},
           {"runner": "rpi5", "labels": ["self-hosted", "rpi5"]}])
    check("label set whitespace", parse_boards(" orin-nano + camera ,"),
          [{"runner": "orin-nano+camera",
            "labels": ["self-hosted", "orin-nano", "camera"]}])
    check("no boards parsed", parse_boards(" , "), [])
    check("no boards none", parse_boards(None), [])
    check_raises("trailing plus", lambda: parse_boards("imx95-evk+"))
    check_raises("leading plus", lambda: parse_boards("+imx95-evk"))
    check_raises("double plus", lambda: parse_boards("imx95-evk++camera"))
    check_raises("duplicate entry", lambda: parse_boards("rpi5, rpi5"))
    check_raises("duplicate entry differing case",
                 lambda: parse_boards("rpi5, RPI5"))
    check_raises("duplicate label set in another order",
                 lambda: parse_boards("imx95-frdm+ara240, ara240+imx95-frdm"))
    check_raises("duplicate label set in another order and case",
                 lambda: parse_boards("imx95-frdm+ara240, ARA240+imx95-frdm"))
    check_raises("label repeated within an entry",
                 lambda: parse_boards("rpi5+rpi5"))
    check("overlapping but different label sets are both kept",
          [e["runner"] for e in parse_boards("imx95-frdm, imx95-frdm+ara240")],
          ["imx95-frdm", "imx95-frdm+ara240"])
    check("label set in resolve",
          resolve({**base, "BOARDS": "imx95-frdm+ara240"})["board_matrix"],
          [{"runner": "imx95-frdm+ara240",
            "labels": ["self-hosted", "imx95-frdm", "ara240"]}])
    check_raises("bad board entry in resolve",
                 lambda: resolve({**base, "BOARDS": "a+"}))
    check("all never implies gpu", r["do_gpu"], False)

    # Requested but unconfigured: exercises the gpu-args guard itself rather
    # than passing because `all` happens not to contain gpu.
    check("gpu requested without gpu-args",
          resolve({**base, "LANES": "all,gpu"})["do_gpu"], False)
    check("gpu requested with blank gpu-args",
          resolve({**base, "LANES": "gpu", "GPU_ARGS": "   "})["do_gpu"], False)

    r = resolve({**base, "LANES": "all,gpu", "GPU_ARGS": "--features cuda"})
    check("gpu enabled", r["do_gpu"], True)
    check("gpu runner", r["gpu"], ["self-hosted", "Linux", "X64", "CUDA"])

    # A fork PR loses every self-hosted lane and every non-hosted class.
    fork = {**base, "LANES": "all,gpu", "GPU_ARGS": "--features cuda",
            "EVENT": "pull_request", "PR_HEAD_REPO": "someone/hal"}
    r = resolve(fork)
    check("fork hardware off", r["do_hardware"], False)
    check("fork gpu off", r["do_gpu"], False)
    check("fork class downgraded", r["linux"], "ubuntu-24.04")
    check("fork board matrix empty", r["board_matrix"], [])

    # No boards named means no hardware lane even when requested.
    r = resolve({**base, "BOARDS": ""})
    check("no boards", r["do_hardware"], False)

    # do_arm follows host only: the board archive has its own job.
    check("arm follows host", resolve({**base, "LANES": "host"})["do_arm"], True)
    check("arm off for hardware only",
          resolve({**base, "LANES": "hardware"})["do_arm"], False)
    check("arm off for gpu only",
          resolve({**base, "LANES": "gpu", "GPU_ARGS": "-x"})["do_arm"], False)

    # do_macos and do_windows are gated by host lane and skip flags.
    r = resolve({**base, "LANES": "host"})
    check("do_macos enabled", r["do_macos"], True)
    check("do_windows enabled", r["do_windows"], True)
    check("do_macos skipped", resolve({**base, "LANES": "host", "SKIP_MAC": "true"})["do_macos"], False)
    check("do_windows skipped", resolve({**base, "LANES": "host", "SKIP_WIN": "true"})["do_windows"], False)
    check("do_macos off when no host", resolve({**base, "LANES": "hardware"})["do_macos"], False)
    check("do_windows off when no host", resolve({**base, "LANES": "hardware"})["do_windows"], False)

    # Fork PR downgrade applies to all four runner classes, not just linux.
    fork = {**base, "LANES": "all,gpu", "GPU_ARGS": "--features cuda",
            "EVENT": "pull_request", "PR_HEAD_REPO": "someone/hal"}
    r = resolve(fork)
    check("fork linux downgraded", r["linux"], "ubuntu-24.04")
    check("fork linux_arm downgraded", r["linux_arm"], "ubuntu-24.04-arm")
    check("fork archive downgraded", r["archive"], "ubuntu-22.04-arm")
    check("fork macos downgraded", r["macos"], "macos-latest")
    check("fork windows downgraded", r["windows"], "windows-latest")

    # pull_request_target from a fork repo is treated same as fork pull_request.
    fork_target = {**base, "LANES": "all,gpu", "GPU_ARGS": "--features cuda",
                   "EVENT": "pull_request_target", "PR_HEAD_REPO": "someone/hal"}
    r = resolve(fork_target)
    check("pull_request_target fork hardware off", r["do_hardware"], False)
    check("pull_request_target fork gpu off", r["do_gpu"], False)
    check("pull_request_target fork linux downgraded", r["linux"], "ubuntu-24.04")

    # workflow_run runs under the base repo's trust, not a fork's head (no
    # checkout here takes a ref:). Untrusted like any unnamed event:
    # hardware and gpu off, every class hosted.
    workflow_run = {**base, "LANES": "all,gpu", "GPU_ARGS": "--features cuda",
                     "EVENT": "workflow_run"}
    r = resolve(workflow_run)
    check("workflow_run same_repo", r["same_repo"], False)
    check("workflow_run hardware off", r["do_hardware"], False)
    check("workflow_run gpu off", r["do_gpu"], False)
    check("workflow_run linux hosted", r["linux"], "ubuntu-24.04")
    check("workflow_run linux_arm hosted", r["linux_arm"], "ubuntu-24.04-arm")
    check("workflow_run macos hosted", r["macos"], "macos-latest")
    check("workflow_run windows hosted", r["windows"], "windows-latest")

    # Trusted events never carry a fork's code and are always same-repo.
    for trusted_event in ("merge_group", "push", "schedule", "workflow_dispatch"):
        check(f"{trusted_event} same_repo",
              resolve({**base, "EVENT": trusted_event})["same_repo"], True)

    # A same-repo pull_request is trusted; a fork pull_request is not.
    check("same-repo pull_request same_repo",
          resolve({**base, "EVENT": "pull_request",
                   "PR_HEAD_REPO": base["REPO"]})["same_repo"], True)
    check("fork pull_request same_repo",
          resolve({**base, "EVENT": "pull_request",
                   "PR_HEAD_REPO": "someone/hal"})["same_repo"], False)

    def why(env, lane):
        rows = lane_summary(env, resolve(env))
        return next((runs, detail) for name, runs, detail in rows if name == lane)

    check("summary linux runs", why(base, "Linux x86_64"), (True, "self-hosted, Linux, X64, build"))
    check("summary board runs", why(base, "Board imx8mp-evk"),
          (True, "self-hosted, imx8mp-evk"))
    check("summary skip-macos", why({**base, "SKIP_MAC": "true"}, "macOS"),
          (False, "`skip-macos: true`"))
    check("summary hardware-only host", why({**base, "LANES": "hardware"}, "Linux x86_64"),
          (False, "`lanes: hardware` selects no host lane"))
    check("summary hardware-only macos", why({**base, "LANES": "hardware"}, "macOS"),
          (False, "`lanes: hardware` selects no host lane"))
    check("summary no gpu lane", why(base, "CUDA GPU"),
          (False, "`lanes: all` selects no gpu lane; `all` never implies it"))
    check("summary gpu without args", why({**base, "LANES": "gpu"}, "CUDA GPU"),
          (False, "`gpu-args` is empty"))
    check("summary host-only boards", why({**base, "LANES": "host"}, "Boards"),
          (False, "`lanes: host` selects no hardware lane"))
    check("summary no boards", why({**base, "BOARDS": ""}, "Boards"),
          (False, "`boards` is empty"))
    fork = {**base, "EVENT": "pull_request", "PR_HEAD_REPO": "someone/hal"}
    check("summary fork boards", why(fork, "Boards")[0], False)
    check("summary fork boards reason", "fork" in why(fork, "Boards")[1], True)
    check("summary fork gpu reason",
          "fork" in why({**fork, "LANES": "all,gpu", "GPU_ARGS": "-x"}, "CUDA GPU")[1], True)
    check("summary nightly off", why(base, "Feature combinations"), (False, "`nightly: false`"))
    nightly = dict(base, NIGHTLY="true")
    check("summary hack-args empty", why(nightly, "Feature combinations"), (False, "`hack-args` is empty"))
    hack = dict(nightly, HACK_ARGS="--each-feature")
    check("summary hack-args set", why(hack, "Feature combinations")[0], True)
    check("summary table marks skips",
          "| macOS | **skipped** |" in summary_markdown(lane_summary(
              {**base, "SKIP_MAC": "true"}, resolve({**base, "SKIP_MAC": "true"}))), True)

    for f in failures:
        print(f"FAIL {f}", file=sys.stderr)
    print(f"resolve_lanes self-test: {len(failures)} failure(s)", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    if "--self-test" in sys.argv:
        sys.exit(_self_test())
    sys.exit(main())
