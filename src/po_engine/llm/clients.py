"""LLM clients. Both satisfy ports.LLMClient: extract(prompt, schema) -> LLMResult.

MockLLMClient  no model needed. Answers with the LABELLED extraction for the
               email in the prompt, after a simulated latency, and can inject
               the mistakes a real model makes, to prove the gates catch them.
OllamaClient   the real thing, for when a model is available. Written against
               Ollama's /api/generate; NOT yet run against a model.

Token counting: Ollama has no tokenize endpoint and we have no model files yet,
so CharEstimate gives a deliberately pessimistic count (chars / 3; English with
model numbers is usually 3.5-4.5 chars per token for Qwen-class tokenizers).
Pessimistic means we may refuse a prompt that would just fit, never the
opposite. OllamaClient records the real prompt_eval_count next to the estimate
(calibration), so the ratio can be tightened with evidence later.
"""

from __future__ import annotations

import hashlib
import json
import random
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..models import LLMResult

# ----------------------------------------------------------------- settings


@dataclass(frozen=True)
class LLMSettings:
    model: str = "qwen3:14b"           # placeholder until a model is chosen
    num_ctx: int = 4096
    num_predict: int = 2048            # output reserve; output hitting it = truncated = flagged
    temperature: float = 0.0
    seed: int = 42
    repeat_penalty: float = 1.0        # >1 penalises repeating tokens; quoting the email IS repetition
    think: bool | None = False         # None: don't send the field (for models without a thinking mode)
    keep_alive: str = "30m"
    timeout_s: float = 300.0
    ctx_margin: float = 0.10           # the pre-call budget uses estimate x (1 + margin): estimates can be low
    max_chunks: int = 8                # a longer email is split into at most this many calls, else refused

    @property
    def input_limit(self) -> int:
        """Prompt tokens the model can see: the context minus the output reserve. A prompt that
        REACHES this was cut by the server (Ollama trims silently), so the model saw part of the email."""
        return self.num_ctx - self.num_predict

    def options(self) -> dict[str, Any]:
        return {"temperature": self.temperature, "seed": self.seed, "repeat_penalty": self.repeat_penalty,
                "num_ctx": self.num_ctx, "num_predict": self.num_predict}


class CharEstimate:
    """Pessimistic token estimate (no tokenizer available yet)."""
    def __init__(self, chars_per_token: float = 3.0):
        self.cpt = chars_per_token

    def count(self, text: str) -> int:
        return int(len(text) / self.cpt) + 1


# ----------------------------------------------------------------- mock

ERROR_KINDS = ("qty", "invent", "description", "drop", "unit", "price", "po", "truncate", "garbage", "sku_field",
               "action", "input_truncated")
PROFILES = {"gpu": (8.0, 15.0), "cpu": (35.0, 60.0)}     # seconds per call, from the sizing discussion


class MockLLMClient:
    """Pretends to be the model. answers: email block -> labelled ExtractedOrder (JSON dict)."""

    def __init__(self, answers: dict[str, dict], *, error_rate: float = 0.0, error_kinds=ERROR_KINDS,
                 force_error: str | None = None, profile: str | None = None, time_scale: float = 1.0,
                 seed: int = 7, transport_fail_rate: float = 0.0):
        self.answers = answers
        self.error_rate, self.kinds, self.force = error_rate, tuple(error_kinds), force_error
        self.latency = PROFILES[profile] if profile else (0.0, 0.0)
        self.time_scale, self.seed = time_scale, seed
        self.tokens = CharEstimate()
        self.transport_fail_rate = transport_fail_rate
        self._calls: dict[str, int] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_dataset(cls, data: str | Path = "data", **kw) -> MockLLMClient:
        from ..preprocess import clean
        from ..sources import parse_eml
        from .prompt import email_block
        data = Path(data)
        answers = {}
        for lf in sorted((data / "labels").glob("0*.json")):
            label = json.loads(lf.read_text())
            c = clean(parse_eml((data / "emails" / label["file"]).read_bytes()))
            answers[email_block(c)] = label["extracted"]
        return cls(answers, **kw)

    def count_tokens(self, text: str) -> int:
        return self.tokens.count(text)

    def _rng(self, key: str) -> random.Random:
        """Same email + seed -> same decisions, on any thread, in any order."""
        return random.Random(int(hashlib.sha256(f"{self.seed}|{key}".encode()).hexdigest()[:12], 16))

    def extract(self, prompt: str, schema: dict[str, Any]) -> LLMResult:
        from .prompt import extract_email_part
        t0 = time.monotonic()
        part = extract_email_part(prompt)
        rng = self._rng(part)
        with self._lock:
            call = self._calls[part] = self._calls.get(part, 0) + 1
        if self.transport_fail_rate and self._rng(f"{part}|call{call}").random() < self.transport_fail_rate:
            time.sleep(1.0 * self.time_scale)      # a failed connection still costs time
            raise ConnectionError("mock: connection reset by Ollama server")
        lo, hi = self.latency
        if hi:   # own random stream: the latency profile must not change WHICH mistakes are injected
            time.sleep(self._rng(f"{part}|latency").uniform(lo, hi) * self.time_scale)
        ans = self.answers.get(part)
        if ans is None:
            ans = self._chunk_answer(part)
        if ans is None:            # email not in the dataset: behave like a model that found nothing
            ans = {"intent": "other", "customer_name": None, "customer_gstin": None, "customer_po_number": None,
                   "requested_delivery": None, "items": [], "changes": [], "notes": None}
        out = json.loads(json.dumps(ans))
        # a model only sees subject + body: it cannot return attachment rows, and never writes provenance
        out["items"] = [it for it in out.get("items", []) if (it.get("source_ref") or {}).get("kind") != "attachment"]
        for it in out["items"]:
            it.pop("source_ref", None)
        kind = self.force or (rng.choice(self.kinds) if rng.random() < self.error_rate else None)
        raw, done, applied = self._corrupt(out, kind, rng)
        prompt_tokens = self.count_tokens(prompt)
        if applied == "input_truncated":
            prompt_tokens = LLMSettings().input_limit      # what Ollama reports after cutting the prompt
        return LLMResult(raw_output=raw, model="mock", prompt_tokens=prompt_tokens,
                         output_tokens=self.count_tokens(raw), done_reason=done,
                         latency_ms=int((time.monotonic() - t0) * 1000),
                         options={"mock_error": applied})

    def _chunk_answer(self, part: str) -> dict | None:
        """A PART of a long email (llm_extract splits between lines): answer like a correct model
        that sees only this part: the labelled items/changes quoted in it, and order fields only
        if their value is written in it."""
        from .prompt import CLOSE, OPEN
        body = part.strip()[len(OPEN):-len(CLOSE)].strip()
        lines = [x for x in body.split("\n")[1:] if x.strip()]          # skip the "Subject:" line
        if not lines:
            return None
        full = next((k for k in self.answers if all(x in k for x in lines)), None)
        if full is None:
            return None
        ans = json.loads(json.dumps(self.answers[full]))
        low = body.lower()
        ans["items"] = [it for it in ans.get("items", []) if it["source_text"].lower() in low
                        and (it.get("source_ref") or {}).get("kind") != "attachment"]
        ans["changes"] = [ch for ch in ans.get("changes", []) if ch["source_text"].lower() in low]
        for f in ("customer_name", "customer_gstin", "customer_po_number", "requested_delivery", "notes"):
            if ans.get(f) and str(ans[f]).lower() not in low:
                ans[f] = None
        return ans

    @staticmethod
    def _corrupt(out: dict, kind: str | None, rng: random.Random) -> tuple[str, str, str | None]:
        items = out.get("items", [])
        with_qty = [i for i, it in enumerate(items) if it.get("quantity") is not None]
        changes = out.get("changes", [])
        if not with_qty and changes and kind in ("qty", "invent", "description", "drop", "action"):
            return MockLLMClient._corrupt_change(out, changes, kind, rng)
        if kind == "action":
            kind = None
        if kind in ("qty", "invent", "description", "unit", "price", "drop") and not with_qty:
            kind = None
        if kind:
            i = rng.choice(with_qty) if with_qty else 0
            it = items[i] if items else None
            if kind == "qty":
                it["quantity"] = str(int(float(it["quantity"]) * 2 + 1))
            elif kind == "invent":
                it["source_text"] = f"{it['description_as_written']} - 999 nos"
            elif kind == "description":     # true quote, different product claimed
                d = it["description_as_written"]
                swaps = [("i5", "i7"), ("i7", "i5"), ("16", "32"), ("8", "16"), ("Dell", "HP"), ("TP-Link", "D-Link")]
                a, b = next(((a, b) for a, b in swaps if a in d), ("", " Pro"))
                it["description_as_written"] = d.replace(a, b, 1) if a else d + b
            elif kind == "unit":
                it["unit_as_written"] = "box"
            elif kind == "price":
                it["price_as_written"] = "99.00"
            elif kind == "drop":
                items.pop(i)
            elif kind == "po":
                out["customer_po_number"] = "PO-999999"
            elif kind == "sku_field":       # model tries to choose a product code itself
                if items:
                    items[0]["sku"] = "LAT5440-I7-16-512"
                else:
                    out["sku"] = "X"
            elif kind == "truncate":
                raw = json.dumps(out)
                return raw[: max(1, len(raw) // 2)], "length", kind
            elif kind == "garbage":
                return "Sure! Here is the order you asked for: " + json.dumps(out)[:40], "stop", kind
            elif kind == "input_truncated":     # the end of the email never reached the model
                del items[(len(items) + 1) // 2:]
                if not items:
                    changes.clear()
        return json.dumps(out, ensure_ascii=False), "stop", kind


    @staticmethod
    def _corrupt_change(out: dict, changes: list, kind: str, rng: random.Random) -> tuple[str, str, str | None]:
        """Amendment mistakes: wrong new qty, made-up quote, wrong target, dropped change, wrong action."""
        i = rng.randrange(len(changes))
        ch = changes[i]
        if kind == "qty":
            if ch.get("new_qty_as_written") is None:
                return json.dumps(out), "stop", None
            ch["new_qty_as_written"] = str(int(float(ch["new_qty_as_written"]) * 2 + 1))
        elif kind == "invent":
            ch["source_text"] = "Please make it 999 units"
        elif kind == "description":
            ch["target_as_written"] = "Dell PowerEdge R550 server"
        elif kind == "drop":
            changes.pop(i)
        elif kind == "action":       # e.g. a quantity change read as a removal
            ch["action"] = "remove_item" if ch["action"] != "remove_item" else "add_item"
        return json.dumps(out, ensure_ascii=False), "stop", kind


# ----------------------------------------------------------------- Ollama


@dataclass
class Calibration:
    estimated: list[int] = field(default_factory=list)
    actual: list[int] = field(default_factory=list)

    def ratio(self) -> float | None:
        """actual / estimated prompt tokens; < 1 means the estimate is (safely) high."""
        return sum(self.actual) / sum(self.estimated) if self.estimated else None


class OllamaClient:
    """Talks to Ollama's HTTP API (via SSH tunnel to IVMS in development).

    Untested until a model is pulled. Expected use (IVMS only):
        ssh -N -L 11435:127.0.0.1:11434 user@ivms         # local port 11435, NOT 11434
        export PO_OLLAMA_URL=http://127.0.0.1:11435
        client = OllamaClient(settings=LLMSettings(model="<the IVMS model>"))
        client.health()
    Port 11434 on THIS machine is a separate, local Ollama with its own model that this project
    must not use. So there is no default URL, and a localhost:11434 URL is refused unless
    PO_ALLOW_LOCAL_OLLAMA=1 is set on purpose.
    Transport errors (connection refused, timeout) RAISE: the runtime (step 9) retries them.
    Model-side problems are returned in LLMResult (done_reason) for the gates to flag.
    """

    def __init__(self, base_url: str | None = None, settings: LLMSettings = LLMSettings()):
        import os
        from urllib.parse import urlparse

        import httpx
        base_url = base_url or os.environ.get("PO_OLLAMA_URL")
        if not base_url:
            raise ValueError("no Ollama URL: pass base_url or set PO_OLLAMA_URL (the IVMS tunnel, e.g. "
                             "http://127.0.0.1:11435)")
        u = urlparse(base_url)
        if u.hostname in ("127.0.0.1", "localhost", "::1") and (u.port or 11434) == 11434 \
                and os.environ.get("PO_ALLOW_LOCAL_OLLAMA") != "1":
            raise ValueError(f"{base_url} is the LOCAL Ollama on this machine, not IVMS; refusing "
                             "(tunnel IVMS to port 11435, or set PO_ALLOW_LOCAL_OLLAMA=1 deliberately)")
        self.s = settings
        self.http = httpx.Client(base_url=base_url, timeout=settings.timeout_s)
        self.tokens = CharEstimate()
        self.calibration = Calibration()
        self._digest: str | None = None

    def count_tokens(self, text: str) -> int:
        return self.tokens.count(text)

    def health(self) -> dict[str, Any]:
        """Is Ollama up, and is our model pulled? Returns the model's tag entry (with digest)."""
        r = self.http.get("/api/tags")
        r.raise_for_status()
        for m in r.json().get("models", []):
            if m.get("name") == self.s.model or m.get("model") == self.s.model:
                self._digest = m.get("digest")
                return m
        raise RuntimeError(f"model {self.s.model!r} is not pulled on this Ollama server")

    def extract(self, prompt: str, schema: dict[str, Any]) -> LLMResult:
        body: dict[str, Any] = {"model": self.s.model, "prompt": prompt, "format": schema, "stream": False,
                                "options": self.s.options(), "keep_alive": self.s.keep_alive}
        if self.s.think is not None:
            body["think"] = self.s.think
        t0 = time.monotonic()
        r = self.http.post("/api/generate", json=body)
        r.raise_for_status()
        j = r.json()
        est = self.count_tokens(prompt)
        if j.get("prompt_eval_count"):
            self.calibration.estimated.append(est)
            self.calibration.actual.append(j["prompt_eval_count"])
        return LLMResult(raw_output=j.get("response", ""), model=self.s.model, model_digest=self._digest,
                         prompt_tokens=j.get("prompt_eval_count"), output_tokens=j.get("eval_count"),
                         done_reason=j.get("done_reason"),
                         latency_ms=int((time.monotonic() - t0) * 1000),
                         options={**self.s.options(), "think": self.s.think, "estimated_prompt_tokens": est})
