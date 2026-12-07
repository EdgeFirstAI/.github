#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright 2026 Au-Zone Technologies
# SPDX-License-Identifier: Apache-2.0
"""List the tests a run skipped, with their reasons.

Reads JUnit reports (``*.xml``) and test logs (any other file), from the
files and directories given, and sorts what it finds into:

- tests skipped at run time: a ``WARNING: SKIPPED: <reason>`` line a test
  printed (JUnit ``system-out``/``system-err`` or a log), a pytest skip
  (JUnit ``<skipped type="pytest.skip">``, or a ``SKIPPED [N] file:line:
  reason`` line from ``pytest -rs``);
- tests not run: a libtest ``test <name> ... ignored[, reason]`` line, a
  pytest xfail, a nextest JUnit ``<skipped message="Skipped: test <reason>">``
  (ignored, or filtered out with its filter named), and the part of a nextest
  ``Summary`` skipped count, which mixes ignored and filtered-out tests, that
  the JUnit reports do not name;
- other ``WARNING: <message>`` lines.

It writes a markdown report to stdout and, under GitHub Actions, to the step
summary, with one warning annotation per distinct skip reason and per
distinct warning (each capped), and a notice with the count of ignored tests.
A run with no report to read gets a notice saying so. When JUnit reports and
logs both carry a skip reason or warning, its count is the larger of the two,
so a log that repeats the JUnit output of the same run is not counted twice.

Usage:
  test_report.py [--title TITLE] PATH [PATH ...]
  test_report.py --self-test

The exit status is always 0.
"""

import argparse
import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

SKIP_MARKER = os.environ.get("TEST_REPORT_SKIP_MARKER") or "WARNING: SKIPPED: "
WARNING = re.compile(r"WARNING: (.+)")
LIBTEST_IGNORED = re.compile(r"^test (\S+) \.\.\. ignored(?:, (.*))?$")
NEXTEST_SUMMARY = re.compile(r"^\s*Summary \[.*\] .*?(\d+) skipped")
NEXTEST_NOT_RUN = "Skipped: test "
NEXTEST_IGNORED = "does not match the run-ignored option"
PYTEST_SKIPPED = re.compile(r"^SKIPPED \[(\d+)\] (\S+?:\d+): (.*)$")
ANSI = re.compile(r"\x1b\[[0-9;]*m")
SKIP_CAP = 10
WARNING_CAP = 5
REASON_WIDTH = 300
EXAMPLES = 3


def merged(by_kind):
    out = Counter()
    for counts in by_kind.values():
        for key, n in counts.items():
            out[key] = max(out[key], n)
    return out


class Report:
    def __init__(self):
        self._skipped = {"junit": Counter(), "log": Counter()}
        self._warnings = {"junit": Counter(), "log": Counter()}
        self.skipped_tests = defaultdict(list)
        self.ignored = Counter()
        self.nextest_summary = 0
        self.nextest_named = 0
        self.sources = 0

    @property
    def skipped(self):
        return merged(self._skipped)

    @property
    def warnings(self):
        return merged(self._warnings)

    @property
    def not_run_unnamed(self):
        return max(0, self.nextest_summary - self.nextest_named)

    def not_run(self):
        return sum(self.ignored.values()) + self.not_run_unnamed

    def skip(self, reason, test=None, count=1, kind="log"):
        reason = reason.strip()[:REASON_WIDTH] or "(no reason given)"
        self._skipped[kind][reason] += count
        tests = self.skipped_tests[reason]
        if test and test not in tests and len(tests) < EXAMPLES:
            self.skipped_tests[reason].append(test)

    def ignore(self, reason):
        self.ignored[(reason or "").strip()[:REASON_WIDTH] or "(no reason given)"] += 1

    def text(self, text, test=None):
        kind = "log" if test is None else "junit"
        for line in text.splitlines():
            line = ANSI.sub("", line).rstrip("\r")
            at = line.find(SKIP_MARKER)
            if at >= 0:
                self.skip(line[at + len(SKIP_MARKER):], test, kind=kind)
                continue
            m = WARNING.search(line)
            if m:
                self._warnings[kind][m.group(1).strip()[:REASON_WIDTH]] += 1
                continue
            if test is not None:
                continue
            m = LIBTEST_IGNORED.match(line)
            if m:
                self.ignore(m.group(2))
                continue
            m = NEXTEST_SUMMARY.match(line)
            if m:
                self.nextest_summary += int(m.group(1))
                continue
            m = PYTEST_SKIPPED.match(line)
            if m:
                self.skip(m.group(3), m.group(2), int(m.group(1)))

    def junit(self, path):
        try:
            root = ET.parse(path).getroot()
        except (ET.ParseError, OSError):
            return False
        for case in root.iter("testcase"):
            name = "::".join(p for p in (case.get("classname"), case.get("name")) if p)
            for child in case:
                if child.tag == "skipped":
                    kind = child.get("type") or ""
                    reason = child.get("message") or (child.text or "")
                    if reason.startswith(NEXTEST_NOT_RUN):
                        why = reason[len(NEXTEST_NOT_RUN):].strip()
                        self.nextest_named += 1
                        self.ignore("ignored" if why == NEXTEST_IGNORED else f"filtered out: test {why}")
                    elif "xfail" in kind:
                        self.ignore(f"xfail: {reason}")
                    else:
                        self.skip(reason, name, kind="junit")
                elif child.tag in ("system-out", "system-err") and child.text:
                    self.text(child.text, name)
        return True

    def read(self, arg):
        base = Path(arg)
        if base.is_dir():
            files = sorted(p for p in base.rglob("*") if p.is_file())
        elif base.is_file():
            files = [base]
        else:
            files = []
        for f in files:
            if f.suffix == ".xml":
                self.sources += self.junit(f)
            else:
                self.text(f.read_text(errors="replace"))
                self.sources += 1


def cell(text):
    return text.replace("|", "\\|").replace("\n", " ")


def markdown(report, title, paths):
    heading = f"### Skipped tests: {title}" if title else "### Skipped tests"
    if not report.sources:
        return f"{heading}\n\nNo test report found in: {', '.join(paths) or '(none given)'}.\n"
    skipped = sum(report.skipped.values())
    not_run = report.not_run()
    warned = sum(report.warnings.values())
    lines = [
        heading,
        "",
        f"{skipped} skipped at run time ({len(report.skipped)} distinct reasons), "
        f"{not_run} not run (ignored or filtered out), {warned} other warnings.",
    ]
    if report.skipped:
        lines += ["", "#### Skipped at run time", "", "| Count | Reason | Tests |", "|---:|---|---|"]
        for reason, n in report.skipped.most_common():
            tests = ", ".join(f"`{t}`" for t in report.skipped_tests.get(reason, []))
            lines.append(f"| {n} | {cell(reason)} | {cell(tests)} |")
    if not_run:
        lines += ["", "#### Not run", "", "| Count | Reason |", "|---:|---|"]
        for reason, n in report.ignored.most_common():
            lines.append(f"| {n} | {cell(reason)} |")
        if report.not_run_unnamed:
            lines.append(f"| {report.not_run_unnamed} | ignored or filtered out (nextest summary) |")
    if report.warnings:
        lines += ["", "#### Other warnings", "", "| Count | Warning |", "|---:|---|"]
        for message, n in report.warnings.most_common():
            lines.append(f"| {n} | {cell(message)} |")
    return "\n".join(lines) + "\n"


def escape(value, prop=False):
    value = value.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    if prop:
        value = value.replace(":", "%3A").replace(",", "%2C")
    return value


def annotations(report, title, paths):
    label = f"{title}: " if title else ""
    if not report.sources:
        where = ", ".join(paths) or "(none given)"
        return [f"::notice title={escape(label + 'no test report', True)}::"
                f"{escape(f'No test report found in {where}; skipped tests cannot be listed.')}"]
    out = []
    for reason, n in report.skipped.most_common(SKIP_CAP):
        suffix = f" (x{n})" if n > 1 else ""
        out.append(f"::warning title={escape(label + 'test skipped', True)}::{escape(reason + suffix)}")
    rest = len(report.skipped) - SKIP_CAP
    if rest > 0:
        out.append(f"::warning title={escape(label + 'tests skipped', True)}::"
                   f"{rest} more distinct skip reasons in the step summary")
    for message, n in report.warnings.most_common(WARNING_CAP):
        suffix = f" (x{n})" if n > 1 else ""
        out.append(f"::warning title={escape(label + 'test warning', True)}::{escape(message + suffix)}")
    rest = len(report.warnings) - WARNING_CAP
    if rest > 0:
        out.append(f"::warning title={escape(label + 'test warnings', True)}::"
                   f"{rest} more distinct warnings in the step summary")
    not_run = report.not_run()
    if not_run:
        out.append(f"::notice title={escape(label + 'tests not run', True)}::"
                   f"{not_run} tests not run (ignored or filtered out); reasons in the step summary")
    return out


def _self_test():
    import tempfile

    failures = []

    def check(label, got, want):
        if got != want:
            failures.append(f"{label}: got {got!r}, want {want!r}")

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "junit.xml").write_text(
            '<testsuites><testsuite name="s">'
            '<testcase classname="crate::bin" name="a"><system-err>'
            'WARNING: SKIPPED: no DMA heap\nWARNING: SKIPPED: no DMA heap\nWARNING: slow path'
            '</system-err></testcase>'
            '<testcase classname="tests.t" name="b"><skipped type="pytest.skip" message="no GPU"/></testcase>'
            '<testcase classname="tests.t" name="c"><skipped type="pytest.xfail" message="known"/></testcase>'
            '</testsuite></testsuites>')
        (tmp / "board.txt").write_text(
            "WARNING: SKIPPED: no G2D\n"
            "test x ... ignored, slow\n"
            "test y ... ignored\n"
            "\x1b[32;1m     Summary\x1b[0m [ 1.0s] 3 tests run: 3 passed, 4 skipped\n"
            "SKIPPED [2] tests/test_t.py:9: no heap\n")
        (tmp / "broken.xml").write_text("<testsuites>")
        (tmp / "nextest.xml").write_text(
            '<testsuites><testsuite name="crate">'
            '<testcase classname="crate" name="i"><skipped message="Skipped: test does not match the run-ignored option"/></testcase>'
            '<testcase classname="crate" name="f"><skipped message="Skipped: test does not match the provided expression filters"/></testcase>'
            '</testsuite></testsuites>')
        (tmp / "nextest.log").write_text("     Summary [ 1.0s] 3 tests run: 3 passed, 3 skipped\n")
        (tmp / "same-run.log").write_text(
            "WARNING: SKIPPED: no DMA heap\nWARNING: SKIPPED: no DMA heap\nWARNING: slow path\n")
        (tmp / "other-run.log").write_text(
            "WARNING: SKIPPED: no DMA heap\nWARNING: SKIPPED: no DMA heap\nWARNING: SKIPPED: no DMA heap\n")
        r = Report()
        r.read(str(tmp / "junit.xml"))
        check("junit runtime skip counts per line", r.skipped["no DMA heap"], 2)
        check("junit skip lists the test once", r.skipped_tests["no DMA heap"], ["crate::bin::a"])
        check("pytest skip", r.skipped["no GPU"], 1)
        check("xfail is not run", r.ignored["xfail: known"], 1)
        check("other warning", r.warnings["slow path"], 1)
        r = Report()
        r.read(str(tmp / "junit.xml"))
        r.read(str(tmp / "same-run.log"))
        check("a log repeating JUnit is not counted twice", r.skipped["no DMA heap"], 2)
        check("a warning in both is not counted twice", r.warnings["slow path"], 1)
        r = Report()
        r.read(str(tmp / "junit.xml"))
        r.read(str(tmp / "other-run.log"))
        check("the larger count of JUnit and logs wins", r.skipped["no DMA heap"], 3)
        r = Report()
        r.read(str(tmp / "board.txt"))
        check("log runtime skip", r.skipped["no G2D"], 1)
        check("libtest ignore reason", r.ignored["slow"], 1)
        check("libtest ignore without reason", r.ignored["(no reason given)"], 1)
        check("nextest summary skipped count", r.not_run_unnamed, 4)
        check("pytest -rs line", r.skipped["no heap"], 2)
        r = Report()
        r.read(str(tmp / "nextest.xml"))
        r.read(str(tmp / "nextest.log"))
        check("nextest ignored is not a run-time skip", sum(r.skipped.values()), 0)
        check("nextest ignored", r.ignored["ignored"], 1)
        check("nextest filtered out", r.ignored["filtered out: test does not match the provided expression filters"], 1)
        check("summary counts only what JUnit does not name", r.not_run_unnamed, 1)
        check("not run total", r.not_run(), 3)
        check("not run raises no warning", any(a.startswith("::warning") for a in annotations(r, "", [])), False)
        r = Report()
        r.read(str(tmp / "broken.xml"))
        r.read(str(tmp / "missing"))
        check("unreadable reports are not sources", r.sources, 0)
        check("no report says so", "No test report found" in markdown(r, "t", ["x"]), True)
        check("no report raises a notice", annotations(r, "t", ["x"])[0].startswith("::notice"), True)
    r = Report()
    r.sources = 1
    for i in range(SKIP_CAP + 3):
        r.skip(f"reason {i}")
    notes = annotations(r, "a:b", [])
    check("skip annotations are capped", sum(n.startswith("::warning") for n in notes), SKIP_CAP + 1)
    check("title properties are escaped", notes[0].startswith("::warning title=a%3Ab%3A test skipped::"), True)
    check("pipes are escaped in cells", cell("a|b"), "a\\|b")
    for f in failures:
        print(f"FAIL {f}", file=sys.stderr)
    print(f"test_report self-test: {len(failures)} failure(s)", file=sys.stderr)
    return 1 if failures else 0


def main(argv):
    if "--self-test" in argv:
        return _self_test()
    parser = argparse.ArgumentParser(add_help=True)
    parser.add_argument("--title", default="")
    parser.add_argument("paths", nargs="*")
    args = parser.parse_args(argv)
    report = Report()
    for path in args.paths:
        report.read(path)
    text = markdown(report, args.title, args.paths)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        for line in annotations(report, args.title, args.paths):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
