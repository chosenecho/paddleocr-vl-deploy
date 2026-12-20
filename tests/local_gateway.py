"""Loopback test server. The fixture uses marks on synthetic pages, never OCR."""
import sys
from pathlib import Path
from types import SimpleNamespace

from PIL import Image, ImageStat
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy"))
import server_pool as gateway

PROSE = ("The apparatus measures light intensity across the spectrum.\n"
         "The relative intensity is obtained by comparing measurements.")


class Fixture:
    def predict(self, paths, **kwargs):
        for path in paths if isinstance(paths, list) else [paths]:
            with Image.open(path) as image:
                gray = image.convert("L")
                shade = gray.getpixel((gray.width // 20, gray.height // 20))
                if shade < 35:
                    text = "Momentum conservation equation (3) p = m v."
                elif shade < 110:
                    text = "实验数据表格 Figure 1 and measurements. ![figure](imgs/img_box_40_50_300_250.jpg)"
                elif shade < 200:
                    text = "This is a scanned page with engineering data."
                elif ImageStat.Stat(gray).extrema[0][0] < 245:
                    text = PROSE
                else:
                    text = ""
            yield SimpleNamespace(markdown={"markdown_texts": text},
                                  json={"res": {"layout_det_res": {"boxes": [{"score": 0.94}]}}})


def init(_):
    gateway._worker_pipeline = Fixture()


@gateway.app.get("/fixture/health")
async def fixture_health():
    return {"fixture": True}


@gateway.app.get("/fixture/v1/models")
async def fixture_models():
    return {"data": [{"id": gateway.VLM_MODEL_NAME}]}


if __name__ == "__main__":
    port = int(sys.argv[1])
    gateway._worker_init = init
    gateway.OCR_WORKERS = 1
    gateway.VLM_SERVER_URL = f"http://127.0.0.1:{port}/fixture/v1"
    server = uvicorn.Server(uvicorn.Config(gateway.app, host="127.0.0.1", port=port, log_level="warning"))

    @gateway.app.post("/fixture/stop")
    async def stop():
        server.should_exit = True
        return {"stopping": True}

    server.run()
