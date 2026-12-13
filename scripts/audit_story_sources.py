"""Offline inventory of the pinned P1a snapshots. Python 3.10+, no dependencies."""

import argparse
import hashlib
import json
import re
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

HINA = {10004, 10022, 10086}
TARGET = 212170
COMMAND = re.compile(r"^#([^;\s]+)(?:;([^;\n]+))?")
CAST = re.compile(r"^(\d+);([^;\n]+);([^;\n]*)(?:;(.+))?$")
MEDIA = ("bgm_id", "sound", "transition", "bg_name", "bg_effect", "popup_file_name", "voice_id")
ECLIPSE = 10038  # ba-archive viewer namespace, not client GroupId
SERENADE = 833
SAMPLES = {33010, 10031005, 10031010, 1000402, 212160, 212161, 212162, TARGET}


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def revision(root):
    return subprocess.check_output(
        ["git", "-C", str(root), "log", "-1", "--format=%H %cI"], text=True
    ).strip()


def commands(script):
    for line in script.splitlines():
        match = COMMAND.match(line.strip())
        if match:
            name, verb = match.groups()
            yield f"#slot;{verb}" if name.isdecimal() else f"#{name.lower()}"


def arisu(root):
    db = root / "ExcelDB"

    def table(name):
        return read(db / f"{name}Excel.json")["data_list"]

    groups, fields, ops = Counter(), Counter(), Counter()
    files, scenes, video_cues = {}, {}, []
    group_parts = defaultdict(set)
    hashes = defaultdict(hashlib.sha256)
    hina_groups = Counter()
    for path in sorted(db.glob("ScenarioScriptExcel*.json")):
        rows = read(path)["data_list"]
        files[path.name] = len(rows)
        for index, row in enumerate(rows, 1):
            group = row["group_id"]
            groups[group] += 1
            group_parts[group].add(path.name)
            script = row.get("script_kr", "")
            fields.update(key for key, value in row.items() if value)
            ops.update(commands(script))
            if group in (212160, 212161, 212162, TARGET):
                for video_id in re.findall(r"^#videons2;(\d+)", script, re.MULTILINE):
                    video_cues.append([path.name, index - 1, group, int(video_id)])
            if any(
                (match := CAST.match(line)) and match[2] == "히나" for line in script.splitlines()
            ):
                hina_groups[group] += 1
            if group in SAMPLES:
                sample = scenes.setdefault(
                    group,
                    {
                        "languages": Counter(),
                        "media": Counter(),
                        "commands": Counter(),
                        "cast": Counter(),
                        "spoken": Counter(),
                        "opening": [],
                    },
                )
                projected = {key: row[key] for key in MEDIA + ("script_kr", "text_jp")}
                hashes[group].update(json.dumps(projected, sort_keys=True).encode() + b"\n")
                sample["languages"].update(
                    key
                    for key, value in row.items()
                    if value and (key.startswith("text_") or key == "script_kr")
                )
                sample["media"].update(key for key in MEDIA if row.get(key))
                sample["commands"].update(commands(script))
                for line in script.splitlines():
                    match = CAST.match(line)
                    if match:
                        sample["cast"][match[2]] += 1
                        if match[4]:
                            sample["spoken"][match[2]] += 1
                # Retain only identifiers and mechanical cues from the opening.
                if group == TARGET and groups[group] <= 23:
                    sample["opening"].append(
                        {
                            "source": f"{path.name}:data_list[{index - 1}]",
                            "group_row": groups[group],
                            "media": {key: row[key] for key in MEDIA if row.get(key)},
                            "commands": list(commands(script)),
                            "slots": [
                                match.groups()[:3]
                                for line in script.splitlines()
                                if (match := CAST.match(line))
                            ],
                        }
                    )
        del rows
    modes = table("ScenarioMode")
    events = table("EventContentScenario")
    favor = table("AcademyFavorSchedule")
    content = table("ContentsScenario")
    profiles = table("LocalizeCharProfile")
    momo = table("AcademyMessanger")
    videos = table("Video")
    serenade = [row for row in events if row["event_content_id"] == SERENADE]
    by_mode = defaultdict(list)
    for row in modes:
        by_mode[(row["mode_type"], row["sub_type"])].append(row)

    def linkage(rows, group_ids):
        refs = {gid for row in rows for gid in group_ids(row) if gid}
        return {
            "records": len(rows),
            "groups": len(refs),
            "missing": sorted(refs - groups.keys()),
            "hina_named_groups": len(refs & hina_groups.keys()),
        }

    def mode_groups(row):
        return row["front_scenario_group_id"] + row["back_scenario_group_id"]

    gehenna = [
        row for row in modes if (row["mode_type"], row["sub_type"], row["volume_id"]) == (1, 3, 2)
    ]
    gehenna_chapters = defaultdict(dict)
    for row in gehenna:
        gehenna_chapters[row["chapter_id"]][row["episode_id"]] = [
            row["mode_id"],
            mode_groups(row),
            row.get("scenario_open_date") or row["exposed_time"],
        ]
    for group, sample in scenes.items():
        sample["rows"] = groups[group]
        sample["kr_jp_cues_sha256"] = hashes[group].hexdigest()

    backgrounds = {row["name"]: row for row in table("ScenarioBGName")}
    scene_backgrounds = {
        entry["media"]["bg_name"]
        for entry in scenes.get(TARGET, {}).get("opening", [])
        if "bg_name" in entry["media"]
    }
    return {
        "revision": revision(root),
        "shards": files,
        "groups": len(groups),
        "split_groups": sorted(group for group, parts in group_parts.items() if len(parts) > 1),
        "nonempty_fields": fields,
        "commands_top_25": ops.most_common(25),
        "hina_named_script_groups": len(hina_groups),
        "mode_types": {
            f"{mode}/{sub}": linkage(rows, mode_groups)
            for (mode, sub), rows in sorted(by_mode.items())
        },
        "event": linkage(events, lambda row: row["scenario_group_id"]),
        "event_ids": len({row["event_content_id"] for row in events}),
        "content": linkage(content, lambda row: row["scenario_group_id"]),
        "favor": linkage(favor, lambda row: [row["scenario_sript_group_id"]]),
        "hina_favor": {
            cid: {
                row["scenario_sript_group_id"]: groups[row["scenario_sript_group_id"]]
                for row in favor
                if row["character_id"] == cid
            }
            for cid in sorted(HINA)
        },
        "serenade": linkage(serenade, lambda row: row["scenario_group_id"]),
        "serenade_group_rows": {
            gid: groups[gid] for row in serenade for gid in row["scenario_group_id"]
        },
        "serenade_season_dates": sorted(
            {
                row["event_content_open_time"]
                for row in table("EventContentSeason")
                if row["original_event_content_id"] == SERENADE
            }
        ),
        "momo": {
            "rows": len(momo),
            "languages": Counter(
                key
                for row in momo
                for key, value in row.items()
                if key.startswith("message_") and isinstance(value, str) and value
            ),
            "hina": {cid: sum(row["character_id"] == cid for row in momo) for cid in sorted(HINA)},
        },
        "profile_rows": len(profiles),
        "hina_profiles": sorted(HINA & {row["character_id"] for row in profiles}),
        "sns_tables": {name: len(table(name)) for name in ("SNSInfo", "SNSPost", "SNSProfile")},
        "video_table_rows": len(videos),
        "video_cues": video_cues,
        "video_refs": [row for row in videos if row["id"] in {cue[3] for cue in video_cues}],
        "gehenna_linkage": linkage(gehenna, mode_groups),
        "character_registry_rows": len(table("ScenarioCharacterName")),
        "background_types": Counter(row["bg_type"] for row in backgrounds.values()),
        "opening_backgrounds": {gid: backgrounds.get(gid) for gid in sorted(scene_backgrounds)},
        "opening_effects": [row for row in table("ScenarioBGEffect") if row["name"] == 1275849141],
        "gehenna": gehenna_chapters,
        "target_modes": [row for row in gehenna if row["mode_id"] in (212160, TARGET)],
        "samples": scenes,
    }


def storybook(root):
    base = root / "ba-stories"
    counts, all_ids, targets = Counter(), Counter(), defaultdict(list)
    for path in sorted(base.rglob("*.md")):
        if path.parent == base:
            continue
        rel = path.relative_to(base)
        counts[rel.parts[0]] += 1
        source = path.read_text(encoding="utf-8-sig")
        match = re.search(r"^group_id:\s*(\d+)", source, re.MULTILINE)
        if match:
            gid = int(match[1])
            all_ids[gid] += 1
            if gid in SAMPLES or 10031000 <= gid < 10031100:
                targets[gid].append(str(rel))
    return {
        "revision": revision(root),
        "categories": counts,
        "data_date": read(base / "_aggregate.json")["data_date"],
        "main_folders": sorted(path.name for path in (base / "主線").iterdir() if path.is_dir()),
        "ids_with_multiple_files": {gid: count for gid, count in all_ids.items() if count > 1},
        "samples": targets,
        "hina_bonds": sorted(path.name for path in (base / "絆ストーリー/ヒナ").glob("*.md")),
        "hina_profile_momo": {
            folder: sorted(path.name for path in (base / folder).glob("*_ヒナ.md"))
            for folder in ("キャラクターデータ", "モモトーク")
        },
    }


def archive(root):
    base = root / "apps/blue-archive-story-viewer/public/story"
    categories = defaultdict(Counter)
    languages = defaultdict(Counter)
    ids, event_ids = Counter(), set()
    hina = defaultdict(list)
    index = (base.parents[1] / "src/index/eventStoryIndex.ts").read_text()
    for path in sorted(base.rglob("*")):
        if path.suffix not in {".json", ".yml"}:
            continue
        kind = path.relative_to(base).parts[0]
        categories[kind][path.suffix] += 1
        if path.suffix != ".json":
            continue
        data = read(path)
        if not isinstance(data, dict) or not isinstance(data.get("content"), list):
            continue
        group = data.get("GroupId")
        if isinstance(group, int):
            ids[group] += 1
            if kind == "event":
                event_ids.add(int(path.stem))
        if kind == "favor" and path.parent.name in {str(cid) for cid in HINA}:
            hina[path.parent.name].append(group)
        for row in data["content"]:
            if isinstance(row, dict):
                languages[kind].update(
                    key
                    for key, value in row.items()
                    if value and (key.startswith("Text") or key == "ScriptKr")
                )
    expected = {int(gid) for gid in re.findall(rf"story_id:\s*({ECLIPSE}\d\d)\b", index)}
    return {
        "revision": revision(root),
        "categories": categories,
        "nonempty_script_fields": languages,
        "hina_favor": hina,
        "target_files": ids[TARGET],
        "eclipse_index_ids": sorted(expected),
        "eclipse_local_ids": sorted(expected & event_ids),
        "eclipse_index_only_ids": sorted(expected - event_ids),
        "ids_with_multiple_files": {gid: count for gid, count in ids.items() if count > 1},
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("storybook", "archive", "arisu", "global", "japan"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--gacha-html", type=Path)
    args = vars(parser.parse_args())
    report = {
        "storybook": storybook(args["storybook"]),
        "archive": archive(args["archive"]),
        "arisu_automation_revision": revision(args["arisu"]),
        "global": arisu(args["global"]),
        "japan": arisu(args["japan"]),
    }
    if args["gacha_html"]:
        raw = args["gacha_html"].read_bytes()
        report["gacha_html"] = {
            "bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest(),
            "rendered_name_occurrences": {
                name: raw.count(f">{name}<".encode())
                for name in ("Makoto", "Iori", "Chinatsu", "Hina")
            },
            "html_video_tags": len(re.findall(rb"<video(?:\s|>)", raw, re.IGNORECASE)),
            "html_audio_tags": len(re.findall(rb"<audio(?:\s|>)", raw, re.IGNORECASE)),
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
