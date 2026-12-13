"""Convert explicitly approved Arisu Global story episodes without network access."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
from collections import Counter
from datetime import date
from pathlib import Path

ORIGIN = "https://github.com/arisu-archive/bluearchive-data"
CAST = re.compile(r"^(\d+);([^;]+);([^;]*)(?:;(.*))?$")
CHOICE = re.compile(r"^\[(s|ns)(\d*)\]\s*(.*)$")
SHARD = re.compile(r"ExcelDB/ScenarioScriptExcel(?:_(\d+))?\.json")
ALTERNATE_TEXT = {"text_jp", "text_en", "text_tw", "text_th"}
# These are cue labels, not inferred character actions or depictions.
CUES = {"a", "hide", "shake", "fx", "stiff", "em", "closeup", "jump", "falldownL", "falldownR"}
# Presentation only, based on ba-archive's characterLayer/actionPlayer.ts.
SLOT_PRESENTATION = {
    "al": "오른쪽 밖에서 입장 연출",
    "ar": "왼쪽 밖에서 입장 연출",
    "d": "점진적 숨김 연출",
    "dl": "왼쪽 밖으로 퇴장 연출",
    "dr": "오른쪽 밖으로 퇴장 연출",
    "hophop": "스프라이트 반복 상하 이동",
    "shake": "흔들림 효과",
    **{f"m{position}": f"화면 위치 {position}으로 이동 연출" for position in range(1, 6)},
}
CONTROLS = {"wait", "hidemenu", "clearst", "bgshake", "continued", "fontsize", "zmc"}
VIDEO = {"video", "videons", "videons2"}
TABLES = {
    "main": ("ScenarioMode", "mode_id"),
    "event": ("EventContentScenario", "id"),
    "favor": ("AcademyFavorSchedule", "id"),
}


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def git(root, *args):
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8"
    ).strip()


def parse_line(line):
    if match := CHOICE.fullmatch(line):
        marker, number, text = match.groups()
        kind = "choice" if marker == "s" else "sensei_text"
        return {"kind": kind, "marker": f"[{marker}{number}]", "text": text}
    if match := CAST.fullmatch(line):
        slot, actor, expression, text = match.groups()
        return {
            "kind": "dialogue" if text else "cast",
            "slot": int(slot),
            "actor": actor,
            "expression": expression,
            **({"text": text} if text is not None else {}),
        }
    if not line.startswith("#"):
        return {"kind": "unclassified_text" if line else "blank", "text": line}
    command, *args = line[1:].split(";")
    result = {"kind": "command", "command": command, "args": args}
    match command.lower():
        case "na" if args:
            if len(args) == 1:
                return {**result, "kind": "narration", "text": args[0]}
            actor, _, text = line[len(command) + 2 :].partition(";")
            return {**result, "kind": "named_text", "actor": actor, "text": text}
        case "st" | "stm" if len(args) >= 4:
            return {**result, "kind": "screen_text", "text": ";".join(args[3:])}
        case "title" | "place" | "nextepisode" if args:
            return {**result, "kind": command.lower(), "text": " · ".join(args)}
        case name if name in VIDEO and args and args[0].isascii() and args[0].isdigit():
            return {**result, "kind": "video", "video_id": int(args[0])}
        case name if name in CONTROLS:
            return {**result, "kind": "control"}
        case "1" | "2" | "3" | "4" | "5" if len(args) == 1 and args[0] in SLOT_PRESENTATION:
            return {**result, "kind": "slot_cue", "presentation": SLOT_PRESENTATION[args[0]]}
        case name if (name.isdecimal() or name == "all") and args and args[0] in CUES:
            return {**result, "kind": "slot_cue"}
        case _:
            return result


def table(root, tracked, name):
    path = f"ExcelDB/{name}Excel.json"
    if path not in tracked:
        raise ValueError(f"Required table is missing from source commit: {path}")
    return read_json(root / path)["data_list"]


def approved_episodes(root, tracked, manifest, requested, as_of):
    if not requested or len(set(requested)) != len(requested):
        raise ValueError("Provide distinct explicit episode keys.")
    sources = {}
    approved = {}
    planned_groups = set()
    for key in requested:
        item = manifest["episodes"].get(key)
        if item is None or item.get("kr_status") != "confirmed":
            raise ValueError(f"Episode has no confirmed KR allowlist entry: {key}")
        if (
            not item["evidence_url"].startswith("https://")
            or not item["evidence_note"].strip()
            or date.fromisoformat(item["kr_released_by"]) > as_of
        ):
            raise ValueError(f"Episode lacks KR evidence by {as_of}: {key}")
        kind = item["type"]
        name, primary_key = TABLES[kind]
        if kind not in sources:
            sources[kind] = {row[primary_key]: row for row in table(root, tracked, name)}
        source = sources[kind].get(item["source_id"])
        if source is None:
            raise ValueError(f"Approved episode is absent in source table: {key}")
        if kind == "main":
            if source["hide"] or not source["open"]:
                raise ValueError(f"Source mode is hidden or closed: {key}")
            groups = source["front_scenario_group_id"] + source["back_scenario_group_id"]
        elif kind == "event":
            if source["event_content_id"] != item["event_id"]:
                raise ValueError(f"Event ID differs from KR allowlist: {key}")
            groups = source["scenario_group_id"]
        else:
            if source["character_id"] != item["character_id"]:
                raise ValueError(f"Character ID differs from KR allowlist: {key}")
            groups = [source["scenario_sript_group_id"]]
        groups = [group for group in groups if group]
        if not groups or groups != item["group_ids"] or planned_groups.intersection(groups):
            raise ValueError(f"Group mapping differs from KR allowlist or overlaps: {key}")
        approved[key] = item
        planned_groups.update(groups)
    return approved, planned_groups


def script_rows(root, tracked, selected):
    paths = sorted(
        (int(match[1] or 0), path) for path in tracked if (match := SHARD.fullmatch(path))
    )
    if [number for number, _ in paths] != list(range(len(paths))) or not paths:
        raise ValueError("Arisu script shards are missing or ambiguous.")
    groups = {group: [] for group in selected}
    scanned_bytes = 0
    for _, path in paths:
        scanned_bytes += (root / path).stat().st_size
        for index, row in enumerate(read_json(root / path)["data_list"]):
            if row["group_id"] in groups:
                groups[row["group_id"]].append((path, index, row))
    missing = sorted(group for group, rows in groups.items() if not rows)
    if missing:
        raise ValueError(f"Approved script groups missing from source: {missing}")
    return groups, scanned_bytes


def media_refs(row, events, backgrounds, videos):
    refs = []
    if bg_id := row.get("bg_name"):
        bg = backgrounds.get(bg_id, {})
        refs.append(
            {
                "kind": "background",
                "id": bg_id,
                "asset": bg.get("bg_file_name"),
                "asset_type": bg.get("bg_type"),
                "content_status": "unverified",
            }
        )
    if popup := row.get("popup_file_name"):
        refs.append({"kind": "popup", "asset": popup, "content_status": "unverified"})
    for event in events:
        if event["kind"] == "video":
            video_id = event["video_id"]
            video = videos.get(video_id, {})
            refs.append(
                {
                    "kind": "video",
                    "id": video_id,
                    "asset": video.get("video_path"),
                    "teen_asset": video.get("video_teen_path"),
                    "audio": video.get("sound_path"),
                    "content_status": "unverified",
                }
            )
    return refs


def scene_records(raw_rows, backgrounds, videos):
    scene = []
    boundary = "group_start"
    has_story_text = False
    background = None
    for ordinal, (path, index, original) in enumerate(raw_rows, 1):
        row = {k: v for k, v in original.items() if k not in ALTERNATE_TEXT}
        events = [parse_line(line) for line in row["script_kr"].split("\n")]
        bg_id = row.get("bg_name")
        bg_asset = backgrounds.get(bg_id, {}).get("bg_file_name", "")
        reset_to_background = (
            bg_id
            and bg_id != background
            and row.get("transition")
            and not row.get("selection_group")
            and bg_asset
            and bg_asset.rsplit("/", 1)[-1] not in {"BG_Black", "BG_White"}
            and "#all;hide" in row["script_kr"].split("\n")
        )
        if scene and any(event["kind"] == "place" for event in events):
            yield boundary, scene
            boundary, scene, has_story_text = "explicit_place", [], False
        elif has_story_text and reset_to_background:
            yield boundary, scene
            boundary, scene, has_story_text = "background_reset", [], False
        if bg_id:
            background = bg_id
        has_story_text |= any(
            event.get("text")
            and event["kind"]
            in {"dialogue", "named_text", "screen_text", "narration", "choice", "sensei_text"}
            for event in events
        )
        scene.append(
            {
                "source": {"file": path, "row_index": index, "group_ordinal": ordinal},
                "fields": row,
                "events": events,
                "media": media_refs(row, events, backgrounds, videos),
            }
        )
    if scene:
        yield boundary, scene


def convert(root, manifest, requested, as_of):
    commit = git(root, "rev-parse", "HEAD")
    if manifest["source"] != {"repository": ORIGIN, "edition": "global", "commit": commit} or git(
        root, "status", "--porcelain", "--untracked-files=no", "--", "ExcelDB"
    ):
        raise ValueError("Use the clean Arisu Global commit pinned by the KR allowlist.")
    tracked = set(git(root, "ls-tree", "-r", "--name-only", commit, "--", "ExcelDB").splitlines())
    approved, group_ids = approved_episodes(root, tracked, manifest, requested, as_of)
    groups, scanned_bytes = script_rows(root, tracked, group_ids)
    backgrounds = {row["name"]: row for row in table(root, tracked, "ScenarioBGName")}
    videos = {row["id"]: row for row in table(root, tracked, "Video")}

    stats = {
        "source": manifest["source"],
        "episodes": requested,
        "as_of_kr": as_of.isoformat(),
        "scanned_script_file_bytes": scanned_bytes,
        "selected_input_bytes": 0,
        "retained_input_bytes": 0,
        "input_rows": sum(map(len, groups.values())),
        "output_rows": 0,
        "scenes": 0,
        "dropped_rows": 0,
        "omitted_translation_fields": Counter(),
        "omitted_nonempty_translation_fields": Counter(),
        "unparsed_commands": Counter(),
        "unclassified_nonempty_lines": 0,
        "media_content_unverified": Counter(),
        "event_kinds": Counter(),
        "nonzero_selection_rows": 0,
    }
    records = []
    for key, item in approved.items():
        for group in item["group_ids"]:
            raw_rows = groups[group]
            for _, _, row in raw_rows:
                stats["selected_input_bytes"] += len(compact(row).encode())
                stats["omitted_translation_fields"].update(sorted(ALTERNATE_TEXT & row.keys()))
                stats["omitted_nonempty_translation_fields"].update(
                    field for field in sorted(ALTERNATE_TEXT & row.keys()) if row[field]
                )
            pieces = scene_records(raw_rows, backgrounds, videos)
            for number, (boundary, rows) in enumerate(pieces, 1):
                labels = list(
                    dict.fromkeys(
                        event["actor"]
                        for row in rows
                        for event in row["events"]
                        if "actor" in event
                    )
                )
                records.append(
                    {
                        "episode": key,
                        "kr_release": item,
                        "source": manifest["source"],
                        "group_id": group,
                        "scene": number,
                        "boundary": boundary,
                        "observed_actor_labels": labels,
                        "rows": rows,
                    }
                )
                for row in rows:
                    stats["retained_input_bytes"] += len(compact(row["fields"]).encode())
                    stats["output_rows"] += 1
                    stats["nonzero_selection_rows"] += bool(row["fields"].get("selection_group"))
                    stats["event_kinds"].update(event["kind"] for event in row["events"])
                    stats["unclassified_nonempty_lines"] += sum(
                        event["kind"] == "unclassified_text" for event in row["events"]
                    )
                    stats["unparsed_commands"].update(
                        (
                            "#slot;" + event["args"][0]
                            if event["command"].isdecimal() and event["args"]
                            else "#" + event["command"]
                        )
                        for event in row["events"]
                        if event["kind"] == "command"
                    )
                    stats["media_content_unverified"].update(ref["kind"] for ref in row["media"])
    stats["scenes"] = len(records)
    stats["dropped_rows"] = stats["input_rows"] - stats["output_rows"]
    return records, stats


def render_text(records):
    for scene in records:
        yield f"## {scene['episode']} / GroupId {scene['group_id']} / 장면 {scene['scene']}"
        yield f"출처 커밋 {scene['source']['commit']} | 경계 {scene['boundary']}"
        yield f"화자·슬롯 표기 {', '.join(scene['observed_actor_labels']) or '없음'}"
        for row in scene["rows"]:
            src, fields = row["source"], row["fields"]
            cue_fields = {
                key: value
                for key, value in fields.items()
                if key not in {"script_kr", "group_id"} and value
            }
            yield (
                f"[{src['file']} data_list[{src['row_index']}] / "
                f"그룹 행 {src['group_ordinal']}]"
                + (f" {compact(cue_fields)}" if cue_fields else "")
            )
            for raw, event in zip(fields["script_kr"].split("\n"), row["events"], strict=True):
                match event["kind"]:
                    case "dialogue" | "cast":
                        actor = (
                            f"[슬롯 {event['slot']}] {event['actor']} (표정 {event['expression']})"
                        )
                        suffix = f": {event['text']}" if event["kind"] == "dialogue" else ""
                        yield f"  {actor}{suffix}"
                    case "named_text":
                        yield f"  {event['actor']} — {event['text']}"
                    case "slot_cue":
                        command = event["command"]
                        slot = f"슬롯 {command}" if command.isdecimal() else "전체 슬롯"
                        cue = event.get("presentation")
                        yield f"  [{slot}] {cue} ({raw})" if cue else f"  [{slot}] {raw}"
                    case "choice" | "sensei_text":
                        yield f"  {event['marker']} {event['text']}"
                    case "command":
                        yield f"  [미해석] {raw}"
                    case "blank":
                        continue
                    case _:
                        yield f"  {raw}"
            for ref in row["media"]:
                yield f"  [내용 미확인] {compact(ref)}"
        yield ""


def write_outputs(output_dir, records, stats):
    jsonl = "".join(compact(record) + "\n" for record in records).encode()
    rendered = "\n".join(render_text(records)).encode()
    stats["jsonl_bytes"] = len(jsonl)
    stats["text_bytes"] = len(rendered)
    stats["omitted_translation_input_bytes"] = (
        stats["selected_input_bytes"] - stats["retained_input_bytes"]
    )
    stats["jsonl_to_selected_input_ratio"] = round(len(jsonl) / stats["selected_input_bytes"], 4)
    stats["text_to_selected_input_ratio"] = round(len(rendered) / stats["selected_input_bytes"], 4)
    output_dir.mkdir()
    (output_dir / "scenes.jsonl").write_bytes(jsonl)
    (output_dir / "scenes.txt").write_bytes(rendered)
    (output_dir / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--kr-allowlist", required=True, type=Path)
    parser.add_argument("--as-of", required=True, type=date.fromisoformat)
    parser.add_argument("--episode", required=True, action="append")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args()
    try:
        records, stats = convert(
            args.source, read_json(args.kr_allowlist), args.episode, args.as_of
        )
        write_outputs(args.output_dir, records, stats)
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
        parser.exit(2, f"Story conversion failed: {exc}\n")


if __name__ == "__main__":
    main()
