#!/usr/bin/env python3
"""Resumable batch OCR with versioned identities and verified publication."""
import argparse
from contextlib import suppress
import asyncio
import json
import random
import tempfile
import time
from pathlib import Path

try:  # Both python deploy/batch_runner.py and import deploy.batch_runner.
    from .task_store import TaskStore, OutputLock, SourceChanged, fingerprint
    from .artifacts import Artifacts, ResultError, atomic_json
except ImportError:
    from task_store import TaskStore, OutputLock, SourceChanged, fingerprint
    from artifacts import Artifacts, ResultError, atomic_json

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}


class HTTPFailure(RuntimeError):
    def __init__(self, status, text, retry_after=None):
        super().__init__(f"HTTP {status}: {text[:400]}")
        self.status = status
        self.retry_after = retry_after


def result_config(args):
    return {"chunk_pages": args.chunk_pages, "save_json": args.save_json,
            "save_images": args.save_images, "merge_md": args.merge_md,
            "use_orientation": args.use_orientation, "use_unwarping": args.use_unwarping,
            "use_chart": args.use_chart, "use_seal": args.use_seal,
            "model_version": getattr(args, "model_version", "unknown"), "program_version": 1,
            "artifact_format_version": 1}


def discover_and_enqueue(store, run_id, input_dir, chunk_pages):
    discovered = 0
    before_count = len(store.tasks(run_id))
    for path in sorted(input_dir.rglob("*")):
        if not path.is_file() or (path.suffix.lower() != ".pdf" and path.suffix.lower() not in IMAGE_EXTS):
            continue
        fp = fingerprint(path)
        file_type = 0 if path.suffix.lower() == ".pdf" else 1
        try:
            if file_type == 0:
                from pypdf import PdfReader
                pages = len(PdfReader(str(path)).pages)
                if pages < 1:
                    raise ValueError("PDF contains no pages")
            elif path.suffix.lower() in (".tif", ".tiff"):
                from PIL import Image
                with Image.open(path) as image:
                    pages = image.n_frames
            else:
                pages = 1
            current = path.stat()
            if (current.st_size, current.st_mtime_ns) != (fp["size"], fp["mtime_ns"]):
                raise SourceChanged(str(path))
        except SourceChanged:
            raise
        except Exception as exc:
            did = store.add_document(run_id, input_dir, path, 0, file_type, chunk_pages, fp)
            store.update_document(run_id, did, "failed", error=f"input: {exc}")
            continue
        store.add_document(run_id, input_dir, path, pages, file_type, chunk_pages, fp)
        discovered += pages
    return len(store.tasks(run_id)) - before_count, discovered


def extract_pdf_chunk(src_path, start_page, end_page, out_file):
    from pypdf import PdfReader, PdfWriter
    reader, writer = PdfReader(src_path), PdfWriter()
    for index in range(start_page, end_page):
        writer.add_page(reader.pages[index])
    with Path(out_file).open("wb") as stream:
        writer.write(stream)
    return str(out_file)


async def wait_for_health(session, base_url, max_wait=60):
    import aiohttp
    deadline = time.monotonic() + max_wait
    while time.monotonic() < deadline:
        try:
            async with session.get(base_url + "/health", timeout=aiohttp.ClientTimeout(total=5)) as response:
                if response.status == 200:
                    return True
        except (aiohttp.ClientError, asyncio.TimeoutError):
            pass
        await asyncio.sleep(3)
    return False


def classify_error(exc):
    if isinstance(exc, SourceChanged):
        return "source_changed", False
    if isinstance(exc, HTTPFailure):
        retryable = exc.status in (408, 425, 429, 500, 502, 503, 504)
        return ("overload" if exc.status in (429, 503) else "http" if retryable else "http_permanent"), retryable
    if isinstance(exc, ResultError):
        return "result", True
    if isinstance(exc, (ConnectionError, TimeoutError, asyncio.TimeoutError)):
        return "transport", True
    # Avoid requiring aiohttp for fake-backend tests or finalize-only.
    if type(exc).__module__.startswith("aiohttp"):
        return "transport", True
    if isinstance(exc, OSError):
        return "input_or_storage", False
    return "internal", False


def source_matches(document):
    # Startup discovery hashes the full input. During chunk execution, compare
    # the stable snapshot without rereading a large source PDF for every chunk.
    expected = json.loads(document["fingerprint_json"])
    current = Path(document["src_path"]).stat()
    if (current.st_size, current.st_mtime_ns) != (expected["size"], expected["mtime_ns"]):
        raise SourceChanged(document["src_path"])


def recover(store, run_id, artifacts):
    store.recover_running(run_id)
    for task in store.tasks(run_id):
        valid = artifacts.validate(artifacts.chunk_dir(task), task["num_pages"], task["task_id"])
        if valid:
            store.update_task(task["task_id"], "done", manifest_path=str(artifacts.chunk_dir(task) / "manifest.json"), error_msg=None, error_class=None)
        elif task["status"] == "done":
            store.update_task(task["task_id"], "pending", retries=0, error_class="artifact", error_msg="Published chunk is missing or invalid", manifest_path=None)


def finalize(store, run_id, artifacts, merge_md):
    index = []
    for document in store.documents(run_id):
        tasks = store.tasks(run_id, document["document_id"])
        final_path = artifacts.document_dir(document)
        ready = bool(tasks) and all(task["status"] == "done" for task in tasks)
        item = {"relative_path": document["rel_path"], "document_id": document["document_id"],
                "status": "pending", "chunks": [str(artifacts.chunk_dir(task).relative_to(artifacts.root)) for task in tasks],
                "manifest": None}
        if ready:
            try:
                source_matches(document)
                if merge_md:
                    store.update_document(run_id, document["document_id"], "finalizing")
                    if not artifacts.validate(final_path, document["expected_pages"], document["document_id"], artifacts.dependencies(tasks)):
                        artifacts.publish_document(document, tasks)
                    manifest = str(final_path / "manifest.json")
                    store.update_document(run_id, document["document_id"], "done", manifest)
                    item.update(status="done", manifest=str((final_path / "manifest.json").relative_to(artifacts.root)))
                else:
                    store.update_document(run_id, document["document_id"], "done")
                    item["status"] = "done"
            except SourceChanged as exc:
                store.update_document(run_id, document["document_id"], "source_changed", error=str(exc))
                item["status"] = "source_changed"
            except (OSError, ResultError) as exc:
                store.update_document(run_id, document["document_id"], "pending", error=str(exc))
                item["error"] = str(exc)
        else:
            # A previously completed document must not stay done after chunk loss.
            if document["status"] == "done":
                store.update_document(run_id, document["document_id"], "pending")
            item["status"] = "failed" if any(t["status"] == "failed" for t in tasks) or document["status"] == "failed" else "pending"
        index.append(item)
    atomic_json(artifacts.root / "documents.json", index)
    return index


def eligible(task, max_retries):
    return task["status"] == "pending" or (task["status"] == "failed" and task["retries"] < max_retries and task["error_class"] not in ("source_changed", "input_or_storage", "internal", "http_permanent"))


async def process_pending(store, run_id, artifacts, args, backend, sleep):
    documents = {doc["document_id"]: doc for doc in store.documents(run_id)}
    pending = [task for task in store.tasks(run_id) if task["document_id"] in documents and eligible(task, args.max_retries)]
    queue = asyncio.Queue()
    for task in pending:
        queue.put_nowait(task)
    stats = {"done_pages": 0, "failed_tasks": 0}
    temp_dir = args.tmp_dir
    if temp_dir and not Path(temp_dir).is_dir():
        raise ValueError(f"Temporary directory does not exist: {temp_dir}")
    with tempfile.TemporaryDirectory(prefix="ocr_chunks_", dir=temp_dir) as temporary:
        async def worker(wid):
            while True:
                try:
                    task = queue.get_nowait()
                except asyncio.QueueEmpty:
                    return
                document = documents[task["document_id"]]
                split = Path(temporary) / f"{wid}-{task['task_id']}.pdf"
                try:
                    while True:
                        start = time.perf_counter()
                        store.update_task(task["task_id"], "running")
                        try:
                            await asyncio.to_thread(source_matches, document)
                            path = task["src_path"]
                            if task["file_type"] == 0:
                                path = await asyncio.to_thread(extract_pdf_chunk, path, task["start_page"], task["end_page"], split)
                            await asyncio.to_thread(source_matches, document)
                            payload = {"file": path, "fileType": task["file_type"], "logId": task["task_id"],
                                       "useDocOrientationClassify": args.use_orientation, "useDocUnwarping": args.use_unwarping,
                                       "useChartRecognition": args.use_chart, "useSealRecognition": args.use_seal,
                                       "returnMarkdownImages": args.save_images, "returnPrunedResult": args.save_json}
                            response = await backend(payload)
                            await asyncio.to_thread(source_matches, document)
                            manifest = artifacts.publish_chunk(task, response, args.save_images, args.save_json)
                            store.update_task(task["task_id"], "done", manifest_path=str(manifest), elapsed_sec=round(time.perf_counter()-start, 3), error_class=None, error_msg=None)
                            stats["done_pages"] += task["num_pages"]
                            break
                        except Exception as exc:
                            error_class, retryable = classify_error(exc)
                            task["retries"] += 1
                            again = retryable and task["retries"] < args.max_retries
                            store.update_task(task["task_id"], "pending" if again else "failed", retries=task["retries"], error_class=error_class, error_msg=f"{type(exc).__name__}: {exc}"[:1000], elapsed_sec=round(time.perf_counter()-start, 3))
                            if not again:
                                stats["failed_tasks"] += 1
                                print(f"[failed] {task['rel_path']} chunk={task['chunk_idx']} class={error_class}: {exc}", flush=True)
                                break
                            delay = min(60.0, 2 ** (task["retries"]-1) + random.random())
                            if isinstance(exc, HTTPFailure) and exc.retry_after is not None:
                                delay = max(delay, min(300.0, exc.retry_after))
                            await sleep(delay)
                finally:
                    split.unlink(missing_ok=True)
                    queue.task_done()
        started = time.perf_counter()
        total_pages = sum(task["num_pages"] for task in pending)
        async def reporter():
            while True:
                await asyncio.sleep(10)
                elapsed = max(time.perf_counter() - started, 0.001)
                rate = stats["done_pages"] / elapsed
                remaining = max(total_pages - stats["done_pages"], 0)
                eta_hours = remaining / rate / 3600 if rate else float("inf")
                print(f"[progress] pages={stats['done_pages']}/{total_pages}, speed={rate:.2f} pages/s, failed={stats['failed_tasks']}, ETA={eta_hours:.2f}h", flush=True)
        reporting = asyncio.create_task(reporter())
        try:
            await asyncio.gather(*(worker(i) for i in range(args.concurrency)))
        finally:
            reporting.cancel()
            with suppress(asyncio.CancelledError):
                await reporting
    return stats


async def run_batch(args, backend=None, sleep=asyncio.sleep):
    if args.chunk_pages < 1 or args.concurrency < 1 or args.max_retries < 1 or args.timeout <= 0:
        raise ValueError("chunk-pages, concurrency, max-retries and timeout must be positive")
    if not args.input_dir and not args.finalize_only:
        raise ValueError("--input-dir is required unless --finalize-only is used")
    output = Path(args.output_dir).resolve()
    with OutputLock(output):
        store = TaskStore(output / "progress.db")
        try:
            if args.finalize_only:
                if args.input_dir:
                    runs = [dict(row) for row in store.conn.execute("SELECT * FROM runs WHERE input_root=? ORDER BY created_at", (str(Path(args.input_dir).resolve()),))]
                else:
                    runs = [dict(row) for row in store.conn.execute("SELECT * FROM runs ORDER BY created_at")]
            else:
                root = Path(args.input_dir).resolve()
                config = result_config(args)
                rid = store.run(root, config)
                runs = [{"run_id": rid, "input_root": str(root), "config_json": json.dumps(config)}]
            if args.finalize_only and not runs:
                raise ValueError("No stored runs found for --finalize-only")
            summaries = []
            for run in runs:
                rid = run["run_id"]
                artifacts = Artifacts(output, rid)
                config = json.loads(run["config_json"])
                if not args.finalize_only:
                    root = Path(run["input_root"])
                    if not root.is_dir():
                        raise ValueError(f"Input directory does not exist: {root}")
                    scan_start = time.perf_counter()
                    new, pages = discover_and_enqueue(store, rid, root, args.chunk_pages)
                    print(f"[scan] new_tasks={new}, discovered_pages={pages}, scan_sec={time.perf_counter()-scan_start:.3f}, run={rid}")
                    atomic_json(artifacts.root / "run.json", {"run_id": rid, "input_root": str(root), "config": config})
                recover(store, rid, artifacts)
                current_ids = {document["document_id"] for document in store.documents(rid)}
                pending = [task for task in store.tasks(rid) if task["document_id"] in current_ids and eligible(task, args.max_retries)]
                stats = {"done_pages": 0, "failed_tasks": 0}
                if pending and not args.finalize_only:
                    if backend is not None:
                        stats = await process_pending(store, rid, artifacts, args, backend, sleep)
                    else:
                        import aiohttp
                        timeout = aiohttp.ClientTimeout(total=args.timeout)
                        async with aiohttp.ClientSession(timeout=timeout, connector=aiohttp.TCPConnector(limit=args.concurrency+8)) as session:
                            base = args.server_url.rstrip("/")
                            if not await wait_for_health(session, base):
                                raise RuntimeError(f"OCR Gateway {base}/health is not healthy")
                            async def request(payload):
                                async with session.post(base + "/layout-parsing", json=payload) as response:
                                    if response.status != 200:
                                        retry_after = response.headers.get("Retry-After")
                                        try:
                                            retry_after = float(retry_after) if retry_after else None
                                        except ValueError:
                                            retry_after = None
                                        raise HTTPFailure(response.status, await response.text(), retry_after)
                                    try:
                                        return await response.json()
                                    except (ValueError, aiohttp.ContentTypeError) as exc:
                                        raise ResultError("Invalid JSON response") from exc
                            stats = await process_pending(store, rid, artifacts, args, request, sleep)
                index = finalize(store, rid, artifacts, config.get("merge_md", True))
                summaries.append({"run_id": rid, **stats, "documents": index})
                print(f"[finished] processed={stats['done_pages']} pages, failed_tasks={stats['failed_tasks']}, finalized={sum(item['status']=='done' for item in index)}")
            return summaries
        finally:
            store.close()


def build_parser():
    parser = argparse.ArgumentParser(description="Resumable high-concurrency batch OCR runner")
    parser.add_argument("--input-dir", help="Directory containing PDFs / images; optional with --finalize-only")
    parser.add_argument("--output-dir", required=True, help="Directory for outputs & progress.db")
    parser.add_argument("--server-url", default="http://127.0.0.1:8080")
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--chunk-pages", type=int, default=10)
    parser.add_argument("--max-retries", type=int, default=3, help="Maximum attempts per task")
    parser.add_argument("--timeout", type=int, default=600)
    parser.add_argument("--tmp-dir", default=None, help="PDF temporary directory; defaults to system temp")
    parser.add_argument("--save-json", action="store_true")
    parser.add_argument("--save-images", action="store_true")
    parser.add_argument("--merge-md", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--finalize-only", action="store_true", help="Verify stored chunks and repair documents without HTTP")
    parser.add_argument("--model-version", default="unknown", help="Known backend/model version for result identity")
    parser.add_argument("--use-orientation", action="store_true")
    parser.add_argument("--use-unwarping", action="store_true")
    parser.add_argument("--use-chart", action="store_true")
    parser.add_argument("--use-seal", action="store_true")
    return parser


def main():
    args = build_parser().parse_args()
    summaries = asyncio.run(run_batch(args))
    incomplete = sum(document["status"] != "done" for summary in summaries for document in summary["documents"])
    if incomplete:
        print(f"[incomplete] {incomplete} documents still require processing or finalization")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
