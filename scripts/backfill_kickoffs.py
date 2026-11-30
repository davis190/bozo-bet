"""Store each leg's kickoff time (enrichment.start) so stats can group a bet's legs into windows.

    AWS_PROFILE=... AWS_REGION=us-east-1 TABLE_NAME=bozo-bet python scripts/backfill_kickoffs.py [--dry-run]

Only touches legs already matched to a game (enrichment + an ESPN event id). Sets that one attribute in
place, so it never overwrites anything the tracker writes on a live bet.
"""
import argparse
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
from bozo import db, games  # noqa: E402


def todo():
    for b in db.all_data():
        for leg in b["legs"]:
            en, t = leg.get("enrichment") or {}, leg.get("track") or {}
            league, event = en.get("league") or t.get("league"), en.get("eventId") or t.get("eventId")
            if en and league and event and not en.get("start"):
                yield b, leg, league, event


def one(job):
    b, leg, league, event = job
    try:
        start = games.summary(league, event).get("start")
    except Exception as e:  # noqa: BLE001
        return b["id"], leg["playerId"], None, str(e)
    return b["id"], leg["playerId"], start, None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    jobs = list(todo())
    print(f"{len(jobs)} legs need a kickoff time")
    done = failed = 0
    with ThreadPoolExecutor(8) as pool:
        for bet_id, pid, start, err in pool.map(one, jobs):
            if not start:
                failed += 1
                print(f"  {bet_id} {pid}: {err or 'no start time'}")
                continue
            if not a.dry_run:
                db.table().update_item(Key={"pk": f"BET#{bet_id}", "sk": f"LEG#{pid}"},
                                       UpdateExpression="SET enrichment.#s = :s", ExpressionAttributeNames={"#s": "start"},
                                       ExpressionAttributeValues={":s": start}, ConditionExpression="attribute_exists(enrichment)")
            done += 1
    print(f"{'would set' if a.dry_run else 'set'} {done}, failed {failed}")


if __name__ == "__main__":
    main()
