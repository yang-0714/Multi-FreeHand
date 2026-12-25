"""Batch Chinese and English text embeddings on CPU."""
import json
import os
import sys
from functools import lru_cache
from pathlib import Path

MODEL = "hotchpotch/bekko-embedding-v1-a8m"

@lru_cache(maxsize=1)
def encoder():
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    if folder := os.environ.get("MFH_BEKKO_DIR"):
        root = Path(folder)
    else:
        from huggingface_hub import snapshot_download
        root = Path(snapshot_download(MODEL, allow_patterns=["onnx/model.onnx", "tokenizer.json"]))
    tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
    tokenizer.enable_truncation(max_length=256)
    tokenizer.enable_padding(pad_id=tokenizer.token_to_id("[PAD]") or 0)
    session = ort.InferenceSession(str(root / "onnx/model.onnx"), providers=["CPUExecutionProvider"])

    def encode(texts):
        inputs = tokenizer.encode_batch(list(texts))
        ids = np.asarray([v.ids for v in inputs], dtype=np.int64)
        mask = np.asarray([v.attention_mask for v in inputs], dtype=np.int64)
        states, = session.run(None, {"input_ids": ids, "attention_mask": mask})
        summed = (states * mask[:, :, None]).sum(axis=1)
        return (summed / np.maximum(np.linalg.norm(summed, axis=1, keepdims=True), 1e-12)).astype("float32")
    return encode


def encode(texts):
    return encoder()(texts)


if __name__ == "__main__":
    print(json.dumps(encode(json.load(sys.stdin)).tolist()))
