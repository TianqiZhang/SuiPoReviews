"""Prepare pending visits and import reviewed Codex results without API credentials."""
import argparse
import hashlib
import json
from pathlib import Path

import bili
import summarize_videos as subs
from analyze_reviews import (apply_manual_override, decode_model_review,
                             load_manual_overrides, needs_analysis, override_fields)
from summarize_videos import DATA_DIR, load_json, save_json


def pending(data):
    reviews = load_json(data / "video_reviews.json", {})
    overrides = load_manual_overrides(data)
    for bvid in load_json(data / "videos.json", {}):
        r = reviews.get(bvid, {})
        if overrides.get(bvid, {}).get("is_food_review") is False:
            continue
        if needs_analysis(r):
            yield bvid


def check_timing(video, item):
    for page in video.get("pages", []):
        duration = page.get("duration") or 0
        segments = [s for s in item.get("subtitle_segments", [])
                    if str(s.get("cid")) == str(page["cid"])]
        if not segments or any(s.get("from") is None or s.get("to") is None for s in segments):
            return "missing timestamps"
        end = 0
        for s in sorted(segments, key=lambda s: s["from"]):
            if s["from"] - end > 60:
                return "gap over 60s"
            end = max(end, s["to"])
        if not duration or end < duration * .90:
            return "unknown duration or short ending"


def select(data, ids, multi=False):
    reviews = load_json(data / "video_reviews.json", {})
    allowed = {b for b, r in reviews.items() if r.get("is_food_review") and
               "summary_status" not in r and not r.get("rating") and not r.get("reviews")} if multi else set(pending(data))
    if ids and set(ids) - allowed:
        raise ValueError("Unknown or already processed video")
    return sorted(set(ids) if ids else allowed)


def prepare(data, ids, edge):
    videos = load_json(data / "videos.json", {})
    missing = [b for b in ids if not bili.complete(videos[b], data.parent, data)]
    def args(keys):
        return ["--data-dir", str(data)] + [arg for b in keys for arg in ("--bvid", b)]
    status = 0
    if missing:
        status = bili.main(args(missing) + (["--cookies-from-browser", "edge"] if edge else []))
    videos = load_json(data / "videos.json", {})
    ready = [b for b in ids if bili.complete(videos[b], data.parent, data)]
    if ready:
        status |= subs.main(args(ready))
    return status


def packets(data, ids):
    videos = load_json(data / "videos.json", {})
    summaries = load_json(data / "videos_summary.json", {})
    errors = load_json(data / "videos_summary_errors.json", {})
    overrides = load_manual_overrides(data)
    out = {}
    for b in ids:
        item = summaries.get(b, {})
        if b in errors or not item.get("subtitle_text", "").strip() or not bili.complete(videos[b], data.parent, data):
            print(b, "subtitle unavailable")
            continue
        tracks = subs.read_tracks(videos[b], data)
        fresh = subs.make_summary(b, videos[b], tracks)
        if any(fresh[k] != item.get(k) for k in ("subtitle_segments", "subtitle_text")):
            print(b, "stale summary")
            continue
        warning = check_timing(videos[b], item)
        if warning:
            print(b, warning)
            continue
        packet = {k: fresh[k] for k in ("title", "desc", "duration_total", "subtitle_segments")}
        packet["confirmed"] = override_fields(overrides.get(b, {}))
        packet["digest"] = hashlib.sha256(json.dumps(packet, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        out[b] = packet
    return out


def normalize(rows, packet):
    if not isinstance(rows, list):
        raise ValueError("Expected a list of visits")
    confirmed = packet["confirmed"]
    if not rows:
        if confirmed.get("is_food_review"):
            raise ValueError("Conflicts with confirmed visit")
        return {"is_food_review": False}
    if len(rows) > 1 and len({s.get("cid") for s in packet.get("subtitle_segments", [])}) > 1:
        raise ValueError("Cross-part timestamps require manual review")
    visits = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid visit")
        start, spoons = row.get("start_seconds"), row.get("spoons")
        if (type(start) is not int or (not visits and start != 0) or not 0 <= start < packet["duration_total"] or
                (visits and start <= visits[-1]["start_seconds"])):
            raise ValueError("Invalid or unordered timestamp")
        if spoons is not None and (type(spoons) is not int or spoons not in (1, 2, 3)):
            raise ValueError("Invalid spoon count")
        core = {k: row[k] for k in ("restaurant_name", "city", "rating", "review_summary") if k in row}
        visit = decode_model_review(dict(core, scope="single"), "")
        if visit["summary_status"] != "complete" or not visit["rating"]:
            raise ValueError("Incomplete rating or summary; leave pending for review")
        visit.update(start_seconds=start, spoons=spoons)
        visits.append(visit)
    if len(visits) == 1:
        return apply_manual_override(visits[0], confirmed)
    if confirmed.get("restaurant_name") and sum(
            v["restaurant_name"] == confirmed["restaurant_name"] for v in visits) != 1:
        raise ValueError("Confirmed restaurant missing from multi-visit result")
    return apply_manual_override({"is_food_review": True, "restaurant_name": confirmed.get("restaurant_name"),
            "city": confirmed.get("city"), "rating": None, "quote": None,
            "reviews": visits}, confirmed)


def ingest(data, results, multi=False):
    if not isinstance(results, dict) or not results:
        raise ValueError("No results")
    inputs = packets(data, select(data, list(results), multi))
    reviews, index, errors = [load_json(data / f"video_reviews{suffix}.json", {})
                              for suffix in ("", "_index", "_errors")]
    for b, result in results.items():
        if b not in inputs or result.get("digest") != inputs[b]["digest"]:
            raise ValueError(f"{b}: stale or unavailable input")
        reviews[b] = normalize(result["reviews"], inputs[b])
        reviews[b]["analysis_source"] = "codex"
        index.pop(b, None)
        errors.pop(b, None)
    for suffix, value in (("", reviews), ("_index", index), ("_errors", errors)):
        save_json(data / f"video_reviews{suffix}.json", value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["list", "prepare", "export", "import"])
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR)
    parser.add_argument("--bvid", action="append")
    parser.add_argument("--multi", action="store_true", help="Select legacy unscored visits")
    parser.add_argument("--edge", action="store_true")
    parser.add_argument("--file", type=Path)
    args = parser.parse_args()
    data = args.data_dir.resolve()
    if args.action in ("export", "import") and not args.file:
        parser.error("--file required")
    if args.action == "import":
        if args.bvid:
            parser.error("Import selects only BVIDs in the result file")
        ingest(data, load_json(args.file, {}), args.multi)
        return 0
    ids = select(data, args.bvid, args.multi)
    if args.action == "prepare":
        return prepare(data, ids, args.edge)
    if args.action == "export":
        batch = packets(data, ids)
        save_json(args.file, batch)
        print("Exported", len(batch), "of", len(ids))
        return int(len(batch) != len(ids))
    for b in ids:
        print(b)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
