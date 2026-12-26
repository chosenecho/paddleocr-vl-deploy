"""Reuse only the local GPU's numeric OCR convolution selection records."""

from pathlib import Path
import re
import sys

name = "gfx1101_30.HIP.3_5_1_dabb6df2b9.ufdb.txt"
pattern = re.compile(
    r"3-14-14-14x14-1152-1-1-\d+-0x0-14x14-1x1-0-NCHW-BF16-F=GemmFwdRest:[0-9.e+-]+,\d+,miopenConvolutionFwdAlgoGEMM;ConvDirectNaiveConvFwd:[0-9.e+-]+,\d+,miopenConvolutionFwdAlgoDirect"
)
path = Path.home() / ".config" / "miopen" / name
if sys.argv[1:] == ["--merge"]:
    incoming = [s.strip() for s in sys.stdin if pattern.fullmatch(s.strip())]
    if incoming:
        path.parent.mkdir(exist_ok=True, parents=True)
        lines = path.read_text().splitlines() if path.exists() else []
        seen = {line.partition("=")[0] for line in lines}
        lines.extend(s for s in incoming if s.partition("=")[0] not in seen)
        tmp = path.with_suffix(".tmp")
        tmp.write_text("\n".join(lines) + "\n")
        tmp.replace(path)
        print("MIOpen selection records", len(lines))
elif path.exists():
    for line in path.read_text().splitlines():
        if pattern.fullmatch(line):
            print(line)
