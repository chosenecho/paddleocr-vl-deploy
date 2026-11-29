"""Validated, checksummed chunk and document publication on the output filesystem."""
import base64
import binascii
import hashlib
import json
import os
import re
import io
import warnings
import shutil
import tempfile
import uuid
from pathlib import Path

FORMAT_VERSION = 1


class ResultError(ValueError):
    pass


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def write_json(path, data):
    with Path(path).open("w", encoding="utf-8") as stream:
        json.dump(data, stream, ensure_ascii=False, indent=2)
        stream.flush()
        os.fsync(stream.fileno())


def sync_directory(path):
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def atomic_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        write_json(temporary, data)
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        temporary.unlink(missing_ok=True)


def decode_image(encoded):
    if not isinstance(encoded, str):
        raise ResultError("Image value must be base64 text")
    if encoded.startswith("data:"):
        if ";base64," not in encoded:
            raise ResultError("Expected base64 image data URI")
        encoded = encoded.split(",", 1)[1]
    try:
        data = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ResultError("Invalid image base64") from exc
    # One bounded decoder validates all encodings, including PNG pixel data.
    # Import lazily so finalize-only needs no image decoder.
    try:
        from PIL import Image
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(data)) as image:
                if image.width * image.height > 40_000_000:
                    raise ResultError("Image exceeds 40 million pixels")
                fmt = image.format
                image.verify()
            with Image.open(io.BytesIO(data)) as image:
                total_pixels = 0
                for frame in range(getattr(image, "n_frames", 1)):
                    image.seek(frame)
                    total_pixels += image.width * image.height
                    if total_pixels > 40_000_000:
                        raise ResultError("Image exceeds 40 million total pixels")
                    image.load()
        extension = {"PNG": ".png", "JPEG": ".jpg", "GIF": ".gif", "WEBP": ".webp", "TIFF": ".tiff", "BMP": ".bmp"}.get(fmt)
        if extension is None:
            raise ResultError("Unsupported image format")
        return data, extension
    except Exception as exc:
        raise ResultError(f"Image decoder rejected payload: {exc}") from exc


class Artifacts:
    def __init__(self, output, run_id):
        self.root = Path(output) / "runs" / run_id
        self.root.mkdir(parents=True, exist_ok=True)

    def chunk_dir(self, task):
        return self.root / "chunks" / task["document_id"] / f"chunk_{task['chunk_idx']:05d}"

    def document_dir(self, document):
        return self.root / "documents" / document["document_id"]

    def validate(self, directory, expected_pages, identity=None, dependencies=None):
        directory = Path(directory)
        try:
            manifest = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
            if manifest["format_version"] != FORMAT_VERSION or manifest["expected_pages"] != expected_pages or manifest["actual_pages"] != expected_pages:
                return False
            if identity is not None and manifest["identity"] != identity:
                return False
            if dependencies is not None and manifest.get("dependencies") != dependencies:
                return False
            files = manifest["files"]
            if not {"content.md", "pages.json"}.issubset(files):
                return False
            for rel, digest in files.items():
                path = directory / rel
                if Path(rel).is_absolute() or ".." in Path(rel).parts or not path.is_file() or sha256(path) != digest:
                    return False
            pages = json.loads((directory / "pages.json").read_text(encoding="utf-8"))
            if len(pages) != expected_pages:
                return False
            for page in pages:
                for image in page["images"]:
                    if image not in files or not image.startswith("images/"):
                        return False
            return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError):
            return False

    def _publish(self, target, pages, identity, dependencies=None):
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(prefix=".prepare-", dir=target.parent))
        try:
            yield_data = pages(temporary)
            write_json(temporary / "pages.json", yield_data)
            text = "\n\n---\n\n".join(page["markdown"] for page in yield_data)
            with (temporary / "content.md").open("w", encoding="utf-8") as stream:
                stream.write(text)
                stream.flush()
                os.fsync(stream.fileno())
            files = {p.relative_to(temporary).as_posix(): sha256(p) for p in temporary.rglob("*") if p.is_file()}
            write_json(temporary / "manifest.json", {"format_version": FORMAT_VERSION, "identity": identity,
                       "expected_pages": len(yield_data), "actual_pages": len(yield_data), "files": files,
                       "dependencies": dependencies})
            if not self.validate(temporary, len(yield_data), identity, dependencies):
                raise ResultError("Prepared artifact failed verification")
            if (temporary / "images").is_dir():
                sync_directory(temporary / "images")
            sync_directory(temporary)
            # Nonempty directories cannot be replaced portably. Quarantine the
            # previous generation first; a crash in this window is repaired from
            # verified chunks on restart. Never mutate a published generation.
            if target.exists():
                archive = target.parent / ".previous"
                archive.mkdir(exist_ok=True)
                previous = archive / (target.name + "-" + uuid.uuid4().hex)
                os.replace(target, previous)
            os.replace(temporary, target)
            sync_directory(target.parent)
            return target / "manifest.json"
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)

    def publish_chunk(self, task, response, save_images=False, save_json=False):
        try:
            if response["errorCode"] != 0:
                raise ResultError(f"Business error: {response.get('errorMsg')}")
            result = response["result"]
            pages = result["layoutParsingResults"]
            if not isinstance(pages, list) or type(result["pageCount"]) is not int or result["pageCount"] != len(pages) or len(pages) != task["num_pages"]:
                raise ResultError("Response page count differs from expected pages")
            def prepare(directory):
                records = []
                for index, page in enumerate(pages):
                    text = page["markdown"]["text"]
                    if not isinstance(text, str):
                        raise ResultError("Missing markdown text")
                    images = []
                    if save_images:
                        image_map = page["markdown"].get("images") or {}
                        if not isinstance(image_map, dict):
                            raise ResultError("Invalid markdown images")
                        image_targets = {}
                        for image_idx, (name, encoded) in enumerate(image_map.items()):
                            if not isinstance(name, str) or not name:
                                raise ResultError("Invalid image name")
                            data, extension = decode_image(encoded)
                            rel = f"images/c{task['chunk_idx']:05d}_p{task['start_page']+index+1:06d}_{image_idx:04d}{extension}"
                            (directory / "images").mkdir(exist_ok=True)
                            with (directory / rel).open("wb") as stream:
                                stream.write(data)
                                stream.flush()
                                os.fsync(stream.fileno())
                            image_targets[name] = rel
                            images.append(rel)

                        def rewrite_image(match):
                            reference = match.group(2)
                            if reference not in image_targets:
                                raise ResultError(f"Unresolved markdown image: {reference}")
                            return match.group(1) + image_targets[reference] + ")"

                        # Replace complete inline image targets in one pass. A source
                        # name may overlap another name or an already emitted path.
                        text = re.sub(r"(!\[[^\]]*\]\()([^)]+)\)", rewrite_image, text)
                    record = {"page_number": task["start_page"]+index+1, "markdown": text, "images": images,
                              "qualityFlags": page.get("qualityFlags", []), "effectiveChars": page.get("effectiveChars", len(text.strip())),
                              "retryInfo": page.get("retryInfo", {}), "qualityDetails": page.get("qualityDetails", {})}
                    if save_json:
                        record["prunedResult"] = page.get("prunedResult")
                    records.append(record)
                return records
            return self._publish(self.chunk_dir(task), prepare, task["task_id"])
        except (KeyError, TypeError) as exc:
            raise ResultError(f"Invalid response structure: {exc}") from exc

    def publish_document(self, document, tasks):
        ordered = sorted(tasks, key=lambda task: task["start_page"])
        next_page = 0
        for task in ordered:
            if task["status"] != "done" or task["start_page"] != next_page or not self.validate(self.chunk_dir(task), task["num_pages"], task["task_id"]):
                raise ResultError("Document has missing, invalid or unordered chunks")
            next_page = task["end_page"]
        if next_page != document["expected_pages"] or next_page == 0:
            raise ResultError("Document page coverage differs from expected pages")
        def prepare(directory):
            records = []
            for task in ordered:
                chunk = self.chunk_dir(task)
                pages = json.loads((chunk / "pages.json").read_text(encoding="utf-8"))
                for page in pages:
                    for image in page["images"]:
                        (directory / "images").mkdir(exist_ok=True)
                        shutil.copyfile(chunk / image, directory / image)
                        with (directory / image).open("r+b") as stream:
                            os.fsync(stream.fileno())
                    records.append(page)
            return records
        return self._publish(self.document_dir(document), prepare, document["document_id"], self.dependencies(ordered))

    def dependencies(self, tasks):
        return {task["task_id"]: sha256(self.chunk_dir(task) / "manifest.json") for task in tasks}
