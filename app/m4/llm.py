"""Model backends. HFBackend is what ships: weights from disk, placed on the GPU explicitly.
HTTPBackend talks to an OpenAI-compatible server and exists for development only."""
from __future__ import annotations

import json
import os
import time
import urllib.request


class HFBackend:
    def __init__(self, model_dir: str, device: str | None = None, log=None):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer

        self.torch = torch
        log = log or (lambda *a: None)
        if device is None:
            if torch.cuda.is_available():           # ROCm builds report the AMD GPU as "cuda"
                device = "cuda"
            elif os.environ.get("M4_ALLOW_CPU") == "1":
                device = "cpu"
            else:
                raise RuntimeError("no GPU visible to torch; refusing to load the model on the CPU")
        self.device = device
        self.max_ctx = int(os.environ.get("M4_MAX_PROMPT_TOKENS", "7000"))
        t0 = time.time()
        self.tok = AutoTokenizer.from_pretrained(model_dir, local_files_only=True)
        if device == "cpu":
            order = [torch.bfloat16] if os.environ.get("M4_CPU_BF16") == "1" else [torch.float32]
        else:
            # bf16 is the model's native precision. If this GPU stack cannot run it, or it produces
            # garbage, fall back to fp16 and then fp32 (about 16 GiB, still inside the VRAM band).
            order = [torch.bfloat16, torch.float16, torch.float32]
        try:
            model = AutoModelForCausalLM.from_pretrained(model_dir, torch_dtype=order[0], local_files_only=True)
        except TypeError:
            model = AutoModelForCausalLM.from_pretrained(model_dir, dtype=order[0], local_files_only=True)
        self.model = model.to(device).eval()
        self.dtype = order[0]
        log(f"model loaded from {model_dir} on {device} as {self.dtype} in {time.time() - t0:.1f}s")
        if device != "cpu" or os.environ.get("M4_SELFTEST") == "1":
            for i, dtype in enumerate(order):
                if i:
                    try:
                        self.model = self.model.to(dtype=dtype)
                        self.dtype = dtype
                    except Exception as exc:
                        log(f"could not switch to {dtype}: {exc!r}")
                        continue
                ok, detail = self._self_test()
                log(f"self-test as {dtype}: {'ok' if ok else 'FAILED'} {detail}")
                if ok:
                    break
            else:
                raise RuntimeError("the model produced no usable output in any precision")

    def _self_test(self) -> tuple[bool, str]:
        """One tiny generation with a known answer. Catches a precision the GPU cannot run."""
        try:
            t0 = time.time()
            out = self.chat("You answer with a single word.", "What is the capital of France? One word.",
                            max_new_tokens=6, max_time=120.0)
            return "paris" in out.lower(), f"{out.strip()[:40]!r} in {time.time() - t0:.1f}s"
        except Exception as exc:
            return False, repr(exc)[:200]

    def _prompt(self, system: str, user: str) -> str:
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        try:
            return self.tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True,
                                                enable_thinking=False)
        except TypeError:
            return self.tok.apply_chat_template(msgs, tokenize=False, add_generation_prompt=True)

    def chat(self, system: str, user: str, max_new_tokens: int = 260, max_time: float = 20.0) -> str:
        torch = self.torch
        enc = self.tok(self._prompt(system, user), return_tensors="pt")
        ids = enc["input_ids"]
        if ids.shape[1] > self.max_ctx:              # keep the instructions and the tail of the prompt
            head = ids[:, :600]
            tail = ids[:, -(self.max_ctx - 600):]
            ids = torch.cat([head, tail], dim=1)
        ids = ids.to(self.device)
        mask = torch.ones_like(ids)
        with torch.inference_mode():
            out = self.model.generate(input_ids=ids, attention_mask=mask, max_new_tokens=max_new_tokens,
                                      do_sample=False, temperature=None, top_p=None, top_k=None,
                                      max_time=max_time,
                                      pad_token_id=self.tok.pad_token_id or self.tok.eos_token_id)
        return self.tok.decode(out[0][ids.shape[1]:], skip_special_tokens=True)

    def vram_gib(self) -> float:
        try:
            return self.torch.cuda.max_memory_allocated() / 2 ** 30 if self.device == "cuda" else 0.0
        except Exception:
            return 0.0


class HTTPBackend:
    """Development only: an OpenAI-compatible chat endpoint (for example a local Ollama)."""

    def __init__(self, url: str, model: str):
        self.url = url.rstrip("/")
        self.model = model
        self.device = "http"

    def chat(self, system: str, user: str, max_new_tokens: int = 260, max_time: float = 20.0) -> str:
        body = {"model": self.model, "temperature": 0, "max_tokens": max_new_tokens, "stream": False,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
        req = urllib.request.Request(self.url + "/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=max(5.0, max_time + 60.0)) as resp:
            data = json.load(resp)
        return data["choices"][0]["message"].get("content") or ""

    def vram_gib(self) -> float:
        return 0.0


def load_backend(log=None):
    """Pick the backend from the environment. Returns None when no model can be used."""
    log = log or (lambda *a: None)
    if os.environ.get("M4_NO_LLM") == "1":
        return None
    url = os.environ.get("M4_LLM_URL")
    if url:
        return HTTPBackend(url, os.environ.get("M4_LLM_MODEL", "qwen3:4b"))
    model_dir = os.environ.get("M4_MODEL_DIR", "/models/llm")
    if not os.path.isdir(model_dir):
        log(f"no model directory at {model_dir}")
        return None
    try:
        return HFBackend(model_dir, log=log)
    except Exception as exc:
        log(f"model load failed: {exc!r}")
        return None
