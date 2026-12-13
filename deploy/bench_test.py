#!/usr/bin/env python3
"""Measure actual OCR page throughput and tail latency on local or uploaded samples."""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import math
import time
import urllib.request
from pathlib import Path

DEMO_URL = "https://paddle-model-ecology.bj.bcebos.com/paddlex/imgs/demo_image/paddleocr_vl_demo.png"
EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}


def percentile(values, quantile):
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(0, math.ceil(len(ordered) * quantile) - 1)]


def sample_pages(path):
    if path.suffix.lower() == ".pdf":
        from pypdf import PdfReader
        return len(PdfReader(str(path)).pages)
    from PIL import Image
    with Image.open(path) as image:
        return getattr(image, "n_frames", 1)


async def call_payload(session, url, payload, expected_pages):
    started = time.perf_counter()
    async with session.post(f"{url}/layout-parsing", json=payload) as response:
        if response.status != 200:
            raise RuntimeError(f"HTTP {response.status}: {(await response.text())[:300]}")
        data = await response.json()
    if data.get("errorCode") != 0:
        raise ValueError(f"Gateway error: {data.get('errorMsg')}")
    result = data["result"]
    pages = result["layoutParsingResults"]
    if len(pages) != expected_pages or result.get("pageCount") != len(pages):
        raise ValueError(f"Incomplete response: expected {expected_pages}, received {len(pages)}")
    if any(p.get("pageIndex", i) != i for i, p in enumerate(pages)):
        raise ValueError("Out-of-order page index")
    attempts = sum(len((page.get("retryInfo") or {}).get("attempts", [])) for page in pages)
    flagged = sum(bool(page.get("qualityFlags")) for page in pages)
    return time.perf_counter() - started, len(pages), attempts, flagged, result.get("workerPid")


async def run_stage(session, url, payloads, concurrency):
    semaphore = asyncio.Semaphore(concurrency)
    latencies, errors, workers = [], [], set()
    totals = {"actual_pages": 0, "quality_retry_attempts": 0, "flagged_pages": 0}

    async def one(payload, expected):
        async with semaphore:
            try:
                latency, pages, retries, flags, pid = await call_payload(session, url, payload, expected)
                latencies.append(latency)
                workers.add(pid)
                totals["actual_pages"] += pages
                totals["quality_retry_attempts"] += retries
                totals["flagged_pages"] += flags
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    started = time.perf_counter()
    await asyncio.gather(*(one(payload, expected) for payload, expected in payloads))
    elapsed = time.perf_counter() - started
    return {**totals, "requests": len(payloads), "successful_requests": len(latencies),
            "failed_requests": len(errors), "failure_rate": len(errors) / max(len(payloads), 1),
            "elapsed_sec": elapsed, "pages_per_sec": totals["actual_pages"] / max(elapsed, 0.001),
            "p50_sec": percentile(latencies, .5), "p95_sec": percentile(latencies, .95),
            "p99_sec": percentile(latencies, .99),
            "worker_pids": sorted(pid for pid in workers if pid is not None), "errors": errors}


async def monitor_gpu(stop, readings):
    """Sample GPU memory on this machine only; remote nodes need separate telemetry."""
    while not stop.is_set():
        try:
            process = await asyncio.create_subprocess_exec(
                "nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            try:
                output, _ = await asyncio.wait_for(process.communicate(), 5)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()
                return
            if process.returncode:
                return
            values = [int(line.strip()) for line in output.decode().splitlines()]
            readings.append(values)
        except (OSError, ValueError):
            return
        try:
            await asyncio.wait_for(stop.wait(), 1)
        except asyncio.TimeoutError:
            pass


async def main(args):
    import aiohttp
    if args.input_dir:
        paths = sorted(p.resolve() for p in Path(args.input_dir).rglob("*")
                       if p.is_file() and p.suffix.lower() in EXTENSIONS)
    else:
        image = Path(args.image).resolve()
        if not image.exists():
            image.parent.mkdir(parents=True, exist_ok=True)
            urllib.request.urlretrieve(DEMO_URL, str(image))
        paths = [image]
    if not paths:
        raise ValueError("No benchmark samples found")
    samples = [(base64.b64encode(path.read_bytes()).decode("ascii") if args.upload else str(path),
                sample_pages(path)) for path in paths]
    common = {"returnMarkdownImages": False, "returnPrunedResult": False}
    singles = [({"file": samples[i % len(samples)][0], **common}, samples[i % len(samples)][1])
               for i in range(args.single_total)]
    batches = []
    for index in range(args.batch_requests):
        chosen = [samples[(index * args.batch_size + j) % len(samples)] for j in range(args.batch_size)]
        batches.append(({"files": [value for value, _ in chosen], **common}, sum(n for _, n in chosen)))
    stop, readings = asyncio.Event(), []
    gpu_task = asyncio.create_task(monitor_gpu(stop, readings)) if args.sample_gpu else None
    report = {"samples": [str(path) for path in paths], "upload": args.upload, "concurrency": args.concurrency}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=args.timeout)) as session:
            await call_payload(session, args.server_url.rstrip("/"), singles[0][0], singles[0][1])
            report["single"] = await run_stage(session, args.server_url.rstrip("/"), singles, args.concurrency)
            report["batch"] = await run_stage(session, args.server_url.rstrip("/"), batches, args.concurrency)
    finally:
        stop.set()
        if gpu_task:
            await gpu_task
    report["local_gpu_peak_mib"] = ([max(row[index] for row in readings if len(row) > index)
                                     for index in range(max(map(len, readings)))] if readings else None)
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.report:
        Path(args.report).write_text(text + "\n", encoding="utf-8")
    return 1 if any(report[stage]["failed_requests"] for stage in ("single", "batch")) else 0


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-url", default="http://127.0.0.1:8080")
    parser.add_argument("--single-total", type=int, default=24)
    parser.add_argument("--batch-size", type=int, default=8)
    parser.add_argument("--batch-requests", type=int, default=12)
    parser.add_argument("--concurrency", type=int, default=12)
    parser.add_argument("--timeout", type=float, default=600)
    parser.add_argument("--image", default="/root/autodl-tmp/ocr_deploy/cache/demo.png")
    parser.add_argument("--input-dir", help="Mixed real document samples (files must exist on gateway unless --upload)")
    parser.add_argument("--upload", action="store_true", help="Send Base64 rather than server-local paths")
    parser.add_argument("--sample-gpu", action="store_true", help="Measure nvidia-smi on this machine")
    parser.add_argument("--report", help="Write JSON measurements")
    args = parser.parse_args()
    if min(args.single_total, args.batch_size, args.batch_requests, args.concurrency, args.timeout) <= 0:
        parser.error("Counts, concurrency and timeout must be positive")
    return args


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(parse_args())))
