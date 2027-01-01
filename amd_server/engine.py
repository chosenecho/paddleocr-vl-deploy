"""Resident GPU inference. Only the device process constructs Engine."""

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
    # Alignment spaces in covers and tables can be longer than an OCR loop.
    if re.search(r"(.{5,100}?)\1{3,}", re.sub(r"\s+", " ", text), re.S):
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


class DeviceUnavailable(RuntimeError):
    """The installed PyTorch build cannot access the requested GPU."""


class Engine:
    def __init__(self, directory, *, backend="rocm"):
        self.ready = False
        root = Path(directory)
        if not (root / "model.safetensors").is_file():
            raise FileNotFoundError("Missing local model.safetensors")
        import torch

        if backend not in ("rocm", "cuda"):
            raise ValueError("Unknown GPU backend")
        runtime = torch.version.hip if backend == "rocm" else torch.version.cuda
        label = "ROCm" if backend == "rocm" else "CUDA"
        if not runtime or not torch.cuda.is_available():
            raise DeviceUnavailable(f"{label} device unavailable")
        from transformers import AutoProcessor, AutoModelForImageTextToText
        from PIL import Image, ImageDraw

        self.torch = torch
        self.device = torch.device("cuda:0")
        props = torch.cuda.get_device_properties(self.device)
        # ROCm exposes the device via torch.cuda. Test the selected backend
        # with a tiny BF16 operation before allocating model weights.
        value = torch.ones((16, 16), device=self.device, dtype=torch.bfloat16)
        if (value @ value)[0, 0].item() != 16:
            raise DeviceUnavailable(f"{label} BF16 self-check failed")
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
        free, total = torch.cuda.mem_get_info(self.device)
        self.info = dict(
            gpu=torch.cuda.get_device_name(),
            architecture=getattr(props, "gcnArchName", None),
            hip=torch.version.hip,
            torch=str(torch.__version__),
            device=str(self.device),
            precision="bf16",
            attention="sdpa",
            use_cache=True,
            totalBytes=total,
            freeBytes=free,
        )
        if backend == "cuda":
            self.info["cuda"] = runtime
            self.info["architecture"] = f"sm_{props.major}{props.minor}"
        self.ready = True

    def read(self, image, limit=1024):
        return self.read_batch([image], limit)[0]

    def read_batch(self, images, limit=1024):
        if not images:
            return []
        torch = self.torch
        if not 1 <= limit <= 4096:
            raise ValueError("Invalid generation limit")
        torch.cuda.reset_peak_memory_stats()
        start = perf_counter()
        conversations = [
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "image", "image": image},
                        {"type": "text", "text": "OCR:"},
                    ],
                }
            ]
            for image in images
        ]
        self.processor.tokenizer.padding_side = "left"
        inputs = self.processor.apply_chat_template(
            conversations,
            processor_kwargs={"padding": True},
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
            # The checkpoint disables caching by default. Reuse the image and
            # prefix within this generation, never between requests.
            ids = self.model.generate(
                **inputs, max_new_tokens=limit, do_sample=False, use_cache=True
            )
        torch.cuda.synchronize()
        end = perf_counter()
        generated = ids[:, inputs["input_ids"].shape[1] :].tolist()
        eos = self.model.generation_config.eos_token_id
        stops = eos if isinstance(eos, list) else [eos]
        results = []
        for image, tokens in zip(images, generated, strict=True):
            # Padding after a row's first stop is not generated content.
            stop = next((i for i, t in enumerate(tokens) if t in stops), None)
            if stop is not None:
                tokens = tokens[: stop + 1]
            capped = stop is None and len(tokens) >= limit
            text = self.processor.decode(tokens, skip_special_tokens=True).strip()
            results.append(
                dict(
                    text=text,
                    flags=flags(text, capped),
                    size=image.size,
                    tokens=len(tokens),
                    finish="limit" if capped else "eos",
                    inputMs=round((prepared - start) * 1000, 2),
                    modelMs=round((end - prepared) * 1000, 2),
                    peakBytes=torch.cuda.max_memory_allocated(),
                )
            )
        return results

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
