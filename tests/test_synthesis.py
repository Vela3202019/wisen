"""
End-to-end synthesis test. Run from the repo root:
  python3 -m tests.test_synthesis             # today
  python3 -m tests.test_synthesis 2026-06-26  # specific date
"""
import asyncio
import sys

from wisen.ingestion.pipeline import ingest_all
from wisen.synthesis.agent import synthesize


async def main():
    date = sys.argv[1] if len(sys.argv) > 1 else None
    print(f"Ingesting for date={date or 'today'}...")

    result = await ingest_all(date)
    summary = result.summary()
    print(f"  sessions={summary['total_sessions']}  configs={summary['total_configs']}  by_source={summary['by_source']}")

    if not result.sessions:
        print("No sessions found — nothing to synthesize.")
        return

    print("\nSynthesizing reflection...")
    reflection = await synthesize(result, date)

    print(f"\n{'='*60}")
    print(f"Date:            {reflection.date}")
    print(f"Alignment:       {reflection.alignment_score:.2f} ({reflection.alignment_label})")
    print(f"\nYour mood:       {reflection.user_mood.label}")
    print(f"  {reflection.user_mood.summary}")
    print(f"\nAgent mood:      {reflection.agent_mood.label}")
    print(f"  {reflection.agent_mood.summary}")
    if reflection.aha:
        print(f"\nAha:             {reflection.aha.title}")
        print(f"  {reflection.aha.detail}")
    for q in reflection.core_questions:
        print(f"\nCore question:   {q.question} [{q.status}, since {q.first_seen}]")
    print(f"\nTopics ({len(reflection.topics)}):")
    for n in sorted(reflection.topics, key=lambda x: -x.weight):
        new_tag = " [NEW]" if n.is_new else ""
        print(f"  {n.weight:.2f}  {n.topic}{new_tag}")
    if reflection.frictions:
        print(f"\nFrictions ({len(reflection.frictions)}):")
        for f in reflection.frictions:
            print(f"  [{f.kind}, {f.status}] {f.title}: {f.detail}")
    if reflection.recommendations:
        print("\nRecommendations:")
        for r in reflection.recommendations:
            print(f"  → [{r.target}] {r.action}")
    print(f"{'='*60}")
    print("\nSaved to the local store's reflections.")


asyncio.run(main())
