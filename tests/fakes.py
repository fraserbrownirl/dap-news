"""Shared test helpers: a fake worker transport plus canned model payloads."""

from __future__ import annotations

import json


class FakeWorker:
    """Fake worker transport: returns canned model text per op, in order.

    Records every request payload it received for assertions.
    """

    def __init__(self, responses: dict[str, list[str]]):
        self._responses = {op: list(texts) for op, texts in responses.items()}
        self.requests: list[dict] = []

    def start(self) -> None:  # lifecycle parity with the real client
        pass

    def close(self) -> None:
        pass

    def request(self, payload: dict, timeout: float | None = None) -> dict:
        self.requests.append(payload)
        op = payload.get("op")
        queue = self._responses.get(op, [])
        if not queue:
            raise AssertionError(f"FakeWorker received unexpected {op!r} request")
        text = queue.pop(0)
        if text is None:  # sentinel: simulate worker-level failure
            return {"id": "fake", "ok": False, "error": "simulated worker failure"}
        return {"id": "fake", "ok": True, "result": {"text": text}}


def write_json_response(
    headline="Warehouse robot trial begins", caption="Robot trial", sentences=None, beats=None
) -> str:
    sentences = sentences or [
        "A robotics company has begun testing its humanoid robot in a commercial warehouse.",
        "The trial will examine whether the robot can sustain ordinary package-handling work.",
    ]
    beats = (
        beats
        if beats is not None
        else [
            {
                "sentence_start": 0,
                "sentence_end": 1,
                "visual_brief": "Editorial illustration of a humanoid robot handling packages, no lettering",
            }
        ]
    )
    return json.dumps(
        {"headline": headline, "caption": caption, "sentences": sentences, "beats": beats},
        ensure_ascii=False,
    )


def localize_json_response(
    headline="Comienza la prueba de robots en almacén", caption="Prueba robótica", texts=None
) -> str:
    texts = texts or [
        (
            "Una empresa de robótica ha comenzado a probar su robot humanoide en un almacén comercial. "
            "La prueba examinará si el robot puede sostener el trabajo ordinario de manipulación de paquetes."
        )
    ]
    return json.dumps(
        {"headline": headline, "caption": caption, "beats": [{"text": t} for t in texts]},
        ensure_ascii=False,
    )
