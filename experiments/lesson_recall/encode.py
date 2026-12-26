"""Vectors from the locally cached BAAI/bge-small-zh (96 MB, 4 layers, 512 dimensions). CPU only, offline. Run with a
Python that has torch and transformers (Anaconda here), never Wise's own environment:

    python experiments/lesson_recall/encode.py MODEL_DIR OUT.json TEXTS.json

TEXTS.json is a list of strings. Also measures what running this inside Wise would cost.
"""
import json
import os
import statistics
import sys
import time

os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", CUDA_VISIBLE_DEVICES="")
import psutil  # noqa: E402

rss = lambda: psutil.Process().memory_info().rss / 2**20  # noqa: E731
start = rss()
t0 = time.perf_counter()
import torch  # noqa: E402
from transformers import AutoModel, AutoTokenizer  # noqa: E402

imported, t1 = rss(), time.perf_counter()
torch.set_num_threads(4)
tok = AutoTokenizer.from_pretrained(sys.argv[1], local_files_only=True)
model = AutoModel.from_pretrained(sys.argv[1], local_files_only=True).eval()
loaded, t2 = rss(), time.perf_counter()


def encode(texts):
    with torch.no_grad():
        x = tok([t.lower() for t in texts], padding=True, truncation=True, max_length=256, return_tensors="pt")  # lower: "What" isn't in its vocabulary
        return torch.nn.functional.normalize(model(**x).last_hidden_state[:, 0], dim=1)  # the CLS vector, as BGE says


texts = json.load(open(sys.argv[3], encoding="utf-8"))
encode(["预热"])
ms = []
for s in texts[:200]:  # one at a time, as a request would come
    t = time.perf_counter()
    encode([s])
    ms.append((time.perf_counter() - t) * 1000)
vecs = [v for i in range(0, len(texts), 64) for v in encode(texts[i:i + 64]).tolist()]
ms.sort()
cost = {"rss_python_mb": round(start), "rss_after_import_mb": round(imported), "rss_after_load_mb": round(loaded),
        "rss_peak_mb": round(psutil.Process().memory_info().peak_wset / 2**20) if os.name == "nt" else None,
        "import_s": round(t1 - t0, 2), "load_s": round(t2 - t1, 2), "encode_ms_p50": round(statistics.median(ms), 2),
        "encode_ms_p95": round(ms[int(len(ms) * .95)], 2), "threads": 4}
json.dump({"cost": cost, "vectors": {t: [round(x, 5) for x in v] for t, v in zip(texts, vecs)}}, open(sys.argv[2], "w", encoding="utf-8"),
          ensure_ascii=False)
print(cost, len(vecs), "vectors")
