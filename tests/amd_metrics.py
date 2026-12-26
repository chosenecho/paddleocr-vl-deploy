"""Summarize pipeline event logs without reading OCR content."""

from collections import Counter, defaultdict
import argparse
import json
from pathlib import Path


def summarize(lines):
    groups = defaultdict(list)
    tasks = defaultdict(
        lambda: dict(
            prepared=set(),
            reused=set(),
            saveEvents=set(),
            inferred=set(),
            attempts=Counter(),
        )
    )
    for line in lines:
        if not line.startswith('{"event":'):
            continue
        event, _ = json.JSONDecoder().raw_decode(line)
        kind = event["event"]
        groups[kind].append(event)
        if kind in ("prepare", "reuse", "save"):
            field = {"prepare": "prepared", "reuse": "reused", "save": "saveEvents"}[
                kind
            ]
            tasks[event["task"]][field].add(event["page"])
        elif kind == "gpu":
            for item in event["items"]:
                task = tasks[item["task"]]
                task["inferred"].add(item["page"])
                task["attempts"][item["attempt"]] += 1
        elif kind in ("ready", "failure"):
            tasks[event["task"]]["outcome"] = kind
    timings = {}
    for kind in ("prepare", "save", "gpu"):
        timings[kind] = round(sum(e["end"] - e["start"] for e in groups[kind]), 4)
    schedule = groups["schedule"]
    wait = Counter()
    for e in schedule:
        wait[e["waitReason"]] += e["wait"]
    result = {}
    for key, fields in tasks.items():
        result[key] = {
            k: len(v) if isinstance(v, set) else v for k, v in fields.items()
        }
        result[key]["first300Reused"] = fields["reused"] == set(range(1, 301))
    gpu = groups["gpu"]
    return dict(
        tasks=result,
        stageSeconds=timings,
        batchesBySize=Counter(len(e["items"]) for e in gpu),
        crossBook=sum(len({i["task"] for i in e["items"]}) > 1 for e in gpu),
        peakGPUBytes=max(
            (i["peakBytes"] for e in gpu for i in e["items"] if "peakBytes" in i),
            default=None,
        ),
        peakWorkerRSS=max(
            (s["peakWorkerRSS"] for s in schedule if s["peakWorkerRSS"]), default=None
        ),
        waitByQueueState=wait,
        errors=len(groups["batch_error"]),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("log", type=Path)
    args = parser.parse_args()
    with args.log.open(encoding="utf8") as stream:
        print(json.dumps(summarize(stream), indent=2))
