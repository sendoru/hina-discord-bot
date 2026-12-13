import importlib.util
import json
import subprocess
from datetime import date
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/parse_arisu_story.py"
SPEC = importlib.util.spec_from_file_location("parse_arisu_story", SCRIPT)
parser = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(parser)

AS_OF = date(2026, 12, 13)


def arisu_row(group_id, script, **fields):
    return {
        "group_id": group_id,
        "script_kr": script,
        "selection_group": 0,
        "text_jp": "テスト",
        "text_en": "",
        **fields,
    }


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    db = root / "ExcelDB"
    db.mkdir(parents=True)

    def run(*args):
        return subprocess.check_output(["git", "-C", str(root), *args], text=True).strip()

    tables = {
        "ScenarioModeExcel": [
            {
                "mode_id": 100,
                "hide": False,
                "open": True,
                "front_scenario_group_id": [90],
                "back_scenario_group_id": [91],
            }
        ],
        "EventContentScenarioExcel": [
            {"id": 200, "event_content_id": 20, "scenario_group_id": [92]}
        ],
        "AcademyFavorScheduleExcel": [
            {"id": 300, "character_id": 30, "scenario_sript_group_id": 93}
        ],
        "ScenarioScriptExcel_0": [
            arisu_row(
                90, "#place;교실\n3;학생;01;테스트;둘\n#3;shake\n#3;unknown;raw", sound="test_se"
            ),
            arisu_row(999, "비공개 원문"),
            arisu_row(92, "#title;이벤트"),
            arisu_row(93, "#title;인연"),
            arisu_row(90, "[s1] 선택 1\n[s2] 선택 2"),
        ],
        "ScenarioScriptExcel_1": [
            arisu_row(90, "[ns2] 응답\n#videons2;17", selection_group=2),
            arisu_row(90, "#place;복도\n#na;학생;테스트", bg_name=8, popup_file_name="test_cg"),
            arisu_row(91, "#video;99"),
        ],
        "ScenarioBGNameExcel": [{"name": 8, "bg_file_name": "test_bg", "bg_type": 1}],
        "VideoExcel": [{"id": 17, "video_path": ["test_video"], "sound_path": ["test_audio"]}],
    }
    for name, rows in tables.items():
        (db / f"{name}.json").write_text(json.dumps({"data_list": rows}), encoding="utf-8")
    run("init", "-q")
    run("add", ".")
    run("-c", "user.name=Test", "-c", "user.email=test@example.test", "commit", "-qm", "Fixture")
    manifest = {
        "source": {
            "repository": parser.ORIGIN,
            "edition": "global",
            "commit": run("rev-parse", "HEAD"),
        },
        "episodes": {
            "sample": {
                "type": "main",
                "source_id": 100,
                "group_ids": [90, 91],
                "kr_status": "confirmed",
                "kr_released_by": "2026-12-13",
                "evidence_url": "https://example.test/",
                "evidence_note": "Synthetic release evidence.",
            }
        },
    }
    return root, manifest, tables


def test_convert_preserves_order_branch_raw_commands_and_media(source, tmp_path):
    root, manifest, tables = source
    scenes, stats = parser.convert(root, manifest, ["sample"], AS_OF)
    assert [(s["group_id"], s["boundary"]) for s in scenes] == [
        (90, "group_start"),
        (90, "explicit_place"),
        (91, "group_start"),
    ]
    rows = [row for scene in scenes for row in scene["rows"]]
    expected = [
        row
        for name, table in tables.items()
        if name.startswith("ScenarioScript")
        for row in table
        if row["group_id"] in (90, 91)
    ]
    assert [row["fields"] for row in rows] == [
        {key: value for key, value in row.items() if key not in parser.ALTERNATE_TEXT}
        for row in expected
    ]
    assert [row["source"]["row_index"] for row in rows] == [0, 4, 0, 1, 2]
    assert [row["source"]["group_ordinal"] for row in rows] == [1, 2, 3, 4, 1]
    assert rows[0]["events"][1] == {
        "kind": "dialogue",
        "actor": "학생",
        "slot": 3,
        "expression": "01",
        "text": "테스트;둘",
    }
    assert rows[0]["events"][3]["args"] == ["unknown", "raw"]
    assert [event["marker"] for event in rows[1]["events"]] == ["[s1]", "[s2]"]
    assert rows[2]["events"][0]["marker"] == "[ns2]"
    assert rows[2]["fields"]["selection_group"] == 2
    assert rows[2]["media"][0]["asset"] == ["test_video"]
    assert rows[3]["media"][0]["asset"] == "test_bg"
    assert rows[4]["media"][0]["asset"] is None
    assert {ref["content_status"] for row in rows for ref in row["media"]} == {"unverified"}
    assert stats["unparsed_commands"] == {"#slot;unknown": 1}
    assert stats["nonzero_selection_rows"] == 1
    assert stats["dropped_rows"] == 0
    assert stats["omitted_nonempty_translation_fields"] == {"text_jp": 5}

    output = tmp_path / "outputs"
    parser.write_outputs(output, scenes, stats)
    assert [
        json.loads(line) for line in (output / "scenes.jsonl").read_text().splitlines()
    ] == scenes
    rendered = (output / "scenes.txt").read_text()
    assert "[슬롯 3] 학생 (표정 01): 테스트;둘" in rendered
    assert "[슬롯 3] 흔들림 효과 (#3;shake)" in rendered
    assert "[미해석] #3;unknown;raw" in rendered
    assert "[내용 미확인]" in rendered
    assert "비공개 원문" not in rendered
    report = json.loads((output / "stats.json").read_bytes())
    assert report["jsonl_bytes"] == (output / "scenes.jsonl").stat().st_size
    assert report["text_bytes"] == (output / "scenes.txt").stat().st_size


def test_background_boundary_requires_reset_and_story_text():
    originals = [
        arisu_row(1, "#title;테스트"),
        arisu_row(1, "#all;hide", transition=9, bg_name=8),
        arisu_row(1, "3;학생;01;테스트"),
        arisu_row(1, "#all;hide", transition=9, bg_name=7, selection_group=2),
        arisu_row(1, "#all;hide", transition=9, bg_name=6),
    ]
    bg = {key: {"bg_file_name": f"bg/{key}"} for key in (6, 7, 8)}
    rows = [("shard.json", index, row) for index, row in enumerate(originals)]
    scenes = list(parser.scene_records(rows, bg, {}))
    assert [(label, len(scene)) for label, scene in scenes] == [
        ("group_start", 4),
        ("background_reset", 1),
    ]


@pytest.mark.parametrize(
    ("requested", "as_of", "change", "error"),
    [
        (["unknown"], AS_OF, {}, "no confirmed"),
        (["sample"], AS_OF, {"kr_status": "pending"}, "no confirmed"),
        (["sample"], date(2026, 12, 12), {}, "lacks KR evidence"),
        (["sample"], AS_OF, {"group_ids": [90]}, "Group mapping differs"),
        (["sample", "sample"], AS_OF, {}, "distinct explicit"),
    ],
)
def test_allowlist_fails_closed(source, requested, as_of, change, error):
    root, manifest, _ = source
    manifest["episodes"]["sample"].update(change)
    with pytest.raises(ValueError, match=error):
        parser.convert(root, manifest, requested, as_of)


def test_rejects_dirty_source_and_wrong_revision(source):
    root, manifest, _ = source
    commit = manifest["source"]["commit"]
    manifest["source"]["commit"] = "0" * 40
    with pytest.raises(ValueError, match="clean Arisu Global commit"):
        parser.convert(root, manifest, ["sample"], AS_OF)
    manifest["source"]["commit"] = commit
    path = root / "ExcelDB/ScenarioScriptExcel_1.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="clean Arisu Global commit"):
        parser.convert(root, manifest, ["sample"], AS_OF)


@pytest.mark.parametrize(
    ("entry", "wrong_id", "error"),
    [
        (
            {"type": "event", "source_id": 200, "event_id": 20, "group_ids": [92]},
            {"event_id": 21},
            "Event ID differs",
        ),
        (
            {"type": "favor", "source_id": 300, "character_id": 30, "group_ids": [93]},
            {"character_id": 31},
            "Character ID differs",
        ),
    ],
)
def test_event_and_favor_mapping(source, entry, wrong_id, error):
    root, manifest, _ = source
    approved = manifest["episodes"]["sample"]
    approved.update(entry)
    scenes, stats = parser.convert(root, manifest, ["sample"], AS_OF)
    assert [scene["group_id"] for scene in scenes] == entry["group_ids"]
    assert stats["output_rows"] == 1
    approved["group_ids"] = [999]
    with pytest.raises(ValueError, match="Group mapping differs"):
        parser.convert(root, manifest, ["sample"], AS_OF)
    approved.update(entry | wrong_id)
    with pytest.raises(ValueError, match=error):
        parser.convert(root, manifest, ["sample"], AS_OF)


@pytest.mark.parametrize(
    ("command", "presentation"),
    [
        ("al", "오른쪽 밖에서 입장 연출"),
        ("ar", "왼쪽 밖에서 입장 연출"),
        ("d", "점진적 숨김 연출"),
        ("dl", "왼쪽 밖으로 퇴장 연출"),
        ("dr", "오른쪽 밖으로 퇴장 연출"),
        ("hophop", "스프라이트 반복 상하 이동"),
        *((f"m{position}", f"화면 위치 {position}으로 이동 연출") for position in range(1, 6)),
    ],
)
def test_verified_slot_cue_retains_command(command, presentation):
    assert parser.parse_line(f"#3;{command}") == {
        "kind": "slot_cue",
        "command": "3",
        "args": [command],
        "presentation": presentation,
    }


@pytest.mark.parametrize("raw", ["#3;h", "#3;black", "#3;greeting", "#3;dr;unexpected"])
def test_unverified_slot_cue_retains_arguments(raw):
    command, *args = raw[1:].split(";")
    assert parser.parse_line(raw) == {"kind": "command", "command": command, "args": args}
