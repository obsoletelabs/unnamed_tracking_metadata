"""Execute every PromQL expression of the observability guide against a real Prometheus (#69-#76).

    uv run python -m tools.promql_live_check --prometheus http://127.0.0.1:9090 [--promtool promtool] [--json out.json]

Run it against a Prometheus that scrapes one or two Atlas nodes with metrics enabled (see the guide, "Enable telemetry").
It pulls the expressions out of `docs/guide/observability.md` (the `promql` blocks, the alert rules in the `yaml`
blocks and every panel target in the `json` dashboards, with the `$instance` variable set to "all"), runs `promtool
check rules` on each rule block, then runs every expression as an instant query and as a range query over the last
`--minutes` and classifies it: `data`, `empty` (valid, no series: the selectors that matched nothing are listed, so a
renamed label shows apart from traffic that never happened) or `error` (Prometheus rejected it). It finishes with the
series count of every `atlas_*` family, per scraped instance, against the 2 500-series family budget. The exit status is
1 when any expression or rule file is rejected; `empty` is a finding to explain, not a failure.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
DOC = ROOT / "docs" / "guide" / "observability.md"
FAMILY_BUDGET = 2_500
THRESHOLD = re.compile(r"\s*(?:==|>=|<=|>|<)\s*[0-9][0-9.]*(?:\s*\*\s*[0-9]+)?(?=\)|\s|$)")
RULE = re.compile(r"- alert: (\w+)\n(?:\s+#.*\n)*\s+expr: (.+)")
SELECTOR = re.compile(r'\b(atlas_[a-z0-9_]+|up)(\{(?:[^{}"]|"(?:[^"\\]|\\.)*")*\})?')


def blocks(text: str, lang: str) -> list[str]:
    return re.findall(rf"```{lang}\n(.*?)```", text, re.S)


def promql_statements(block: str) -> list[str]:
    """One expression per statement: a line that is not a comment, plus the indented lines that continue it."""
    out: list[str] = []
    for raw in block.splitlines():
        line = re.sub(r"\s+#\s.*$", "", raw).rstrip()  # a trailing comment (none of the expressions has a ` # ` in a string)
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if raw[:1].isspace() and out:
            out[-1] += " " + line.strip()
        else:
            out.append(line.strip())
    return out


def extract(text: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """(kind, name, expr) for every expression, and the rule-file blocks."""
    items: list[tuple[str, str, str]] = []
    rule_files: list[str] = []
    for block in blocks(text, "promql"):
        items += [("query", "", e) for e in promql_statements(block)]
    for block in blocks(text, "yaml"):
        if block.lstrip().startswith("groups:"):
            rule_files.append(block)
            # every rule is `- alert: Name`, optional comment lines, then a one-line `expr:`
            items += [("alert", name, expr.strip()) for name, expr in RULE.findall(block)]
    for block in blocks(text, "json"):
        dash = json.loads(block)
        for var in dash.get("templating", {}).get("list", []):
            m = re.fullmatch(r"label_values\((.+), (\w+)\)", var["query"])  # Grafana's variable query, as a series query
            if m:
                items.append(("variable", f"{dash['title']}: {var['name']}", m.group(1)))
        for panel in dash["panels"]:
            items += [("panel", f"{dash['title']}: {panel['title']}", t["expr"].replace("$instance", ".+"))
                      for t in panel["targets"]]
    return items, rule_files


class Prom:
    def __init__(self, url: str):
        self.http = httpx.Client(base_url=url, timeout=60, trust_env=False)

    def get(self, path: str, **params) -> dict:
        return self.http.get(path, params=params).json()

    def instant(self, expr: str) -> dict:
        return self.get("/api/v1/query", query=expr)

    def range(self, expr: str, minutes: int) -> dict:
        end = time.time()
        return self.get("/api/v1/query_range", query=expr, start=end - minutes * 60, end=end, step=15)


def classify(body: dict) -> tuple[str, int, str]:
    """(`data`, `nan`, `empty` or `error`, number of series, why)."""
    if body.get("status") != "success":
        return "error", 0, f"{body.get('errorType')}: {body.get('error')}"
    data = body["data"]
    if data["resultType"] in ("scalar", "string"):
        return "data", 1, ""
    last = [(r.get("value") or r["values"][-1])[1] for r in data["result"]]
    if last and all(v in ("NaN", "+Inf", "-Inf") for v in last):
        return "nan", len(last), "every value is NaN or Inf (a division by zero)"
    return ("data" if last else "empty"), len(last), ""


def empty_selectors(prom: Prom, expr: str) -> list[str]:
    """Selectors of the expression that match no series on their own: a label value that never occurs, or a family
    that was never recorded."""
    found = (m.group(0) for m in SELECTOR.finditer(expr))
    return list(dict.fromkeys(sel for sel in found if not prom.instant(sel).get("data", {}).get("result")))


def check_rules(promtool: str, rule_files: list[str]) -> list[tuple[str, bool, str]]:
    results = []
    with tempfile.TemporaryDirectory() as tmp:
        for i, block in enumerate(rule_files, 1):
            path = Path(tmp) / f"rules{i}.yml"
            path.write_text(block, encoding="utf-8")
            done = subprocess.run([promtool, "check", "rules", str(path)], capture_output=True, text=True)
            text = (done.stdout + done.stderr).strip().replace(str(path), path.name)
            results.append((f"rule block {i}", done.returncode == 0, text))
    return results


def run_one(prom: Prom, kind: str, expr: str, minutes: int) -> tuple[str, int, str, str]:
    """(instant state, series, range state, explanation of an empty or failed result)."""
    if kind == "variable":  # label_values(metric, label) is Grafana's; the series API gives its answer
        found = prom.get("/api/v1/series", **{"match[]": expr}).get("data", [])
        state = "data" if found else "empty"
        return state, len(found), state, ""
    state, n, why = classify(prom.instant(expr))
    range_state = classify(prom.range(expr, minutes))[0]
    if state == "empty":
        missing = empty_selectors(prom, expr)
        why = "no series for: " + ", ".join(missing) if missing else "every selector matches; the operators drop all series"
        bare = THRESHOLD.sub("", expr)  # an alert that is not firing is empty by design: does it still select data?
        if kind == "alert" and not missing and bare != expr:
            why = f"threshold not met; without the comparison: {classify(prom.instant(bare))[0]}"
    return state, n, range_state, why


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--prometheus", default="http://127.0.0.1:9090")
    parser.add_argument("--promtool", default="promtool")
    parser.add_argument("--doc", type=Path, default=DOC)
    parser.add_argument("--minutes", type=int, default=10, help="range of the range queries")
    parser.add_argument("--json", type=Path, help="write the full result here")
    args = parser.parse_args()
    items, rule_files = extract(args.doc.read_text(encoding="utf-8"))
    prom = Prom(args.prometheus)
    failed = False
    for label, ok, output in check_rules(args.promtool, rule_files):
        print(f"promtool check rules, {label}: {'ok' if ok else 'FAILED'}\n  " + output.replace("\n", "\n  "))
        failed |= not ok
    rows = []
    for kind, name, expr in items:
        state, n, range_state, why = run_one(prom, kind, expr, args.minutes)
        failed |= "error" in (state, range_state)
        rows.append({"kind": kind, "name": name, "expr": expr, "instant": state, "series": n, "range": range_state,
                     "detail": why})
    print(f"\n{'kind':8} {'instant':8} {'range':7} {'n':>4}  expression")
    for r in rows:
        label = f"{r['name']}: " if r["name"] else ""
        print(f"{r['kind']:8} {r['instant']:8} {r['range']:7} {r['series']:>4}  {label}{r['expr'][:150]}")
        if r["detail"]:
            print(f"{'':32}-> {r['detail'][:300]}")
    counts = {s: sum(1 for r in rows if r["instant"] == s) for s in ("data", "nan", "empty", "error")}
    print(f"\n{len(rows)} expressions: {counts}")
    body = prom.instant('count by (__name__, instance) ({__name__=~"atlas_.+"})')["data"]["result"]
    sizes = sorted(((int(float(s["value"][1])), s["metric"]["__name__"], s["metric"]["instance"]) for s in body),
                   reverse=True)
    for instance in sorted({i for *_, i in sizes}):  # the budget is per process: count each scraped instance on its own
        own = [(n, name) for n, name, i in sizes if i == instance]
        over = ", ".join(name for n, name in own if n > FAMILY_BUDGET) or "none"
        print(f"{instance}: {len(own)} atlas_* families, {sum(n for n, _ in own)} series; largest: "
              + ", ".join(f"{name}={n}" for n, name in own[:4]) + f"; over the {FAMILY_BUDGET} family budget: {over}")
    if args.json:
        args.json.write_text(json.dumps({"rows": rows, "families": sizes}, indent=1), encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
