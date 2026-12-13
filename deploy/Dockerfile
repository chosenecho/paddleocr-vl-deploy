FROM ccr-2vdh3abv-pub.cnc.bj.baidubce.com/paddlepaddle/paddleocr-vl@sha256:b7e0e9da1ce6d78858bcc6508ac0058186467ead0942c8169c3259731311d4f4
LABEL org.opencontainers.image.source="https://github.com/chosenecho/paddleocr-vl-deploy" \
      org.opencontainers.image.title="PaddleOCR-VL 1.8 gateway"
USER root
WORKDIR /opt/ocr-gateway
RUN python -m pip install --no-cache-dir --only-binary=:all: 'httpx>=0.28,<1' 'pypdf>=6,<8' \
 && fc-list :lang=zh | grep -q . \
 && install -d -o paddleocr -g paddleocr /home/paddleocr/.paddlex
COPY input_files.py quality.py server_pool.py worker_pool.py bench_test.py ./
USER paddleocr
RUN python -c "from importlib.metadata import version; import aiohttp, pypdf, pypdfium2, PIL, server_pool, uvicorn; assert version('paddleocr') == version('paddlex') == '3.8.0'" \
 && test -w /home/paddleocr/.paddlex
ENTRYPOINT ["python", "-m", "uvicorn", "server_pool:app", "--host", "0.0.0.0", "--port", "8080"]
