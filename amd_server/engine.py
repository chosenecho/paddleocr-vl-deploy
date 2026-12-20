"""Resident ROCm inference. Only the device process constructs Engine."""

import json
import re
from pathlib import Path
from time import perf_counter


def flags(text, capped):
    problems = []
    if capped:
        problems.append("truncated")
    if not text.strip():
        problems.append("empty")
    if re.search(r"(.{5,100}?)\1{3,}", text, re.S):
        problems.append("repetition")
    return problems


def single_image(path):
    from PIL import Image

    path = Path(path)
    if path.suffix.lower() == ".pdf":
        import pymupdf

        with pymupdf.open(path) as doc:
            if doc.needs_pass or len(doc) != 1:
                raise ValueError("Expected one readable PDF page")
            pix = doc[0].get_pixmap(dpi=150, alpha=False)
            return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    with Image.open(path) as im:
        return im.convert("RGB")


class Engine:
    def __init__(self, directory):
        self.ready = False
        root = Path(directory)
        if not (root / "model.safetensors").is_file():
            raise FileNotFoundError("Missing local model.safetensors")
        import torch

        if not torch.version.hip or not torch.cuda.is_available():
            raise RuntimeError("ROCm device unavailable")
        from transformers import AutoProcessor, AutoModelForImageTextToText
        from PIL import Image, ImageDraw

        self.torch = torch
        self.device = torch.device("cuda:0")
        self.processor = AutoProcessor.from_pretrained(root, local_files_only=True)
        self.model = (
            AutoModelForImageTextToText.from_pretrained(
                root,
                local_files_only=True,
                dtype=torch.bfloat16,
                attn_implementation="sdpa",
            )
            .to(self.device)
            .eval()
        )
        if any(p.device != self.device for p in self.model.parameters()):
            raise RuntimeError("Model not fully resident on GPU")
        warm = Image.new("RGB", (480, 128), "white")
        ImageDraw.Draw(warm).text((30, 35), "OCR 123", fill="black", font_size=40)
        probe = self.read(warm, 32)
        if not probe["text"]:
            raise RuntimeError("Empty warmup")
        self.ready = True
        self.info = dict(
            gpu=torch.cuda.get_device_name(),
            hip=torch.version.hip,
            torch=torch.__version__,
            device=str(self.device),
            precision="bf16",
            attention="sdpa",
            freeBytes=torch.cuda.mem_get_info()[0],
        )

    def read(self, image, limit=1024):
        torch = self.torch
        if not 1 <= limit <= 4096:
            raise ValueError("Invalid generation limit")
        torch.cuda.reset_peak_memory_stats()
        start = perf_counter()
        conversation = [
            {
                "role": "user",
                "content": [
                    {"type": "image", "image": image},
                    {"type": "text", "text": "OCR:"},
                ],
            }
        ]
        inputs = self.processor.apply_chat_template(
            conversation,
            add_generation_prompt=True,
            tokenize=True,
            return_dict=True,
            return_tensors="pt",
        ).to(self.device)
        if any(v.device != self.device for v in inputs.values() if torch.is_tensor(v)):
            raise RuntimeError("Input not on GPU")
        torch.cuda.synchronize()
        prepared = perf_counter()
        with torch.inference_mode():
            ids = self.model.generate(**inputs, max_new_tokens=limit, do_sample=False)
        torch.cuda.synchronize()
        end = perf_counter()
        tokens = ids[0, inputs["input_ids"].shape[1] :].tolist()
        eos = self.model.generation_config.eos_token_id
        stops = eos if isinstance(eos, list) else [eos]
        capped = len(tokens) >= limit and tokens[-1] not in stops
        text = self.processor.decode(tokens, skip_special_tokens=True).strip()
        return dict(
            text=text,
            flags=flags(text, capped),
            size=image.size,
            tokens=len(tokens),
            finish="limit" if capped else "eos",
            inputMs=round((prepared - start) * 1000, 2),
            modelMs=round((end - prepared) * 1000, 2),
            peakBytes=torch.cuda.max_memory_allocated(),
        )

    def close(self):
        self.ready = False
        self.model = self.processor = None
        self.torch.cuda.empty_cache()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("model")
    parser.add_argument("files", nargs="+")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--tokens", type=int, default=1024)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    engine = Engine(args.model)
    try:
        print(json.dumps(engine.info), flush=True)
        for i, name in enumerate(args.files, 1):
            result = engine.read(single_image(name), args.tokens)
            (args.out / f"{i}.md").write_text(result.pop("text"), encoding="utf8")
            print(json.dumps(dict(page=i, **result)), flush=True)
    finally:
        engine.close()
