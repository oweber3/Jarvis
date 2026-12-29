"""Check the diary similarity cut-off against synthetic topics. No database or chat requests."""

from __future__ import annotations

import sys
import threading
import time

from jarvis.config import load_settings
from jarvis.memory.vector_backfill import local_backend
from jarvis.reply.cancellation import cancel_scope
from jarvis.utils.vector_store import normalised

# Short tool query, paraphrased diary entry and unrelated entry (some deliberately share words).
PAIRS = (
    ("summer holiday", "We booked a June break by the sea.", "I bought summer tyres for the car."),
    ("astronomy gear", "I ordered an Orion telescope to look at the stars.", "We replaced a leaking tap."),
    ("car repairs", "The garage fixed my van's brakes.", "I was scared by a loud noise."),
    ("new job", "I accepted a position at the museum.", "My new bicycle arrived."),
    ("планы на отпуск", "В июне мы едем отдыхать на море.", "Я купил зимние шины."),
    ("домашний питомец", "Нашего котёнка зовут Рыжик.", "Доделал домашний проект по физике."),
    ("星の観察", "天体望遠鏡を買って木星の衛星を見た。", "京都までの切符を予約した。"),
    ("引っ越し", "来月から新しいアパートに住む予定です。", "夕食にカレーを作った。"),
)


def run(cfg) -> int:
    deadline = time.monotonic() + 50
    related, unrelated = [], []
    try:
        backend = local_backend(cfg)
        if not cfg.embedding_model or backend is None:
            print("⚠️ Configure an embedding model on this PC first.")
            return 1

        def vector(text):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            result = backend.embed(text, cfg.embedding_model, timeout_sec=min(15, remaining))
            if not result:
                raise RuntimeError
            return normalised(result)

        print("🔎 Synthetic cosine similarity       Related  Unrelated")
        with cancel_scope(threading.Event()):
            for topic, example, distractor in PAIRS:
                query = vector(topic)
                related.append(float(query @ vector(example)))
                unrelated.append(float(query @ vector(distractor)))
                print(f"  🔹 {topic:<29} {related[-1]:7.3f}    {unrelated[-1]:7.3f}")
    except Exception as exc:
        print(f"⚠️ Local calibration incomplete ({type(exc).__name__}). No recommendation.")
        return 1

    # Prefer a conservative split over admitting a known distractor.
    worst = max(unrelated)
    accepted = [score for score in related if score > worst]
    if not accepted:
        print("⚠️ No safe cut-off retained a related pair in this sample.")
        return 1
    threshold = (worst + min(accepted)) / 2
    print(f"📏 Suggested minimum cosine similarity {threshold:.6f}")
    print(f"  🔎 Retains {len(accepted)}/{len(related)} related pairs and 0/{len(unrelated)} unrelated pairs.")
    if len(accepted) < len(related):
        print("  ⚠️ Scores overlap. The suggestion favours withholding uncertain results.")
    print("  🧪 Small synthetic sample only. No setting was changed.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    raise SystemExit(run(load_settings()))
