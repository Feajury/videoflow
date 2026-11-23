from videoflow.publish.bilibili import (
    _collection_matches_existing,
    extract_collection_name,
    reconcile_collection_binding_relations,
)


def test_extract_collection_name_before_first_digit():
    assert extract_collection_name("王者荣耀01:开始") == "王者荣耀"
    assert extract_collection_name("原神-02 第二期") == "原神"


def test_extract_collection_name_ignores_unmatchable_titles():
    assert extract_collection_name("没有编号的视频") is None
    assert extract_collection_name("01:开场") is None


def test_collection_existing_name_variants_are_filtered():
    existing = [
        "合集·明日方舟记录",
        "合集·DNF手游剧情体验",
        "合集·洛克王国:世界",
        "合集·重返未来1999",
    ]
    assert _collection_matches_existing("明日方舟", existing)
    assert _collection_matches_existing("DNF手游记录", existing)
    assert _collection_matches_existing("洛克王国", existing)
    assert _collection_matches_existing("重返未来", existing)
    assert not _collection_matches_existing("明日方舟终末地", existing)


def test_incremental_relations_are_reconciled_against_current_membership():
    result = {
        "collections": [{
            "season_id": 1,
            "name": "伊莫",
            "section_id": 10,
            "section_title": "正片",
            "episodes": [
                {"aid": 101, "bvid": "BV-joined", "title": "伊莫09：伙伴丢了"},
            ],
        }],
        "relations": [
            {"key": "1:102", "season_id": 1, "aid": 102, "bvid": "BV-pending", "title": "伊莫10"},
        ],
    }
    previous_relations = [
        # aid and bvid match the current membership, so this is an old stale relation.
        {"key": "1:999", "season_id": 1, "aid": 999, "bvid": "BV-joined", "title": "伊莫09"},
        # The collection was removed since the previous scan.
        {"key": "2:200", "season_id": 2, "aid": 200, "bvid": "BV-gone", "title": "旧合集01"},
    ]

    relations = reconcile_collection_binding_relations(result, previous_relations)

    assert [item["bvid"] for item in relations] == ["BV-pending"]
