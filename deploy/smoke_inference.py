#!/usr/bin/env python3
"""Run real layout + VLM inference against an already running FastDeploy backend.

Use a small, legible, nonblank image owned by the deployment as the sample.
This script is intended for the target GPU environments, not CPU unit tests.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--vlm-url", default=os.environ.get("VLM_SERVER_URL", "http://127.0.0.1:8118/v1"))
    parser.add_argument("--pipeline-version", default="v1.6")
    parser.add_argument("--model-name", default="")
    args = parser.parse_args()
    path = Path(args.image).resolve(strict=True)
    from paddleocr import PaddleOCRVL
    options = {"pipeline_version": args.pipeline_version, "vl_rec_backend": "fastdeploy-server",
               "vl_rec_server_url": args.vlm_url, "vl_rec_max_concurrency": 1,
               "use_doc_orientation_classify": False, "use_doc_unwarping": False}
    if args.model_name:
        options["vl_rec_api_model_name"] = args.model_name
    pipeline = PaddleOCRVL(**options)
    results = list(pipeline.predict(str(path)))
    if len(results) != 1:
        raise RuntimeError(f"Expected one sample page, received {len(results)}")
    markdown = results[0].markdown
    text = markdown.get("markdown_texts", "") if isinstance(markdown, dict) else ""
    if isinstance(text, list):
        text = "\n".join(text)
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("Smoke sample produced empty Markdown; use a legible nonblank image")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    print(json.dumps({"gpu_inference": "passed", "sample_sha256": digest,
                      "pipeline_version": args.pipeline_version, "markdown_chars": len(text)}))


if __name__ == "__main__":
    main()
