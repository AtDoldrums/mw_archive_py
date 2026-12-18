import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from favorites_sync import (
    FavoritesSyncError,
    FavoritesSyncService,
    extract_favorite_ids,
    fetch_favorite_ids,
    parse_collections,
    scan_local_archived_ids,
)


class _DummyLogger:
    def info(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeSession:
    """按 URL 子串匹配返回预置响应；记录请求头以便断言鉴权头存在。"""

    def __init__(self, routes):
        self.routes = routes  # list[(substring, _FakeResponse|callable)]
        self.calls = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append((url, headers or {}))
        for substring, resp in self.routes:
            if substring in url:
                return resp(url) if callable(resp) else resp
        return _FakeResponse(404)


class ExtractFavoriteIdsTest(unittest.TestCase):
    def test_plain_id_list(self):
        ids, info = extract_favorite_ids([101, 202, "303"])
        self.assertEqual(ids, ["101", "202", "303"])
        self.assertTrue(info["recognized"])
        self.assertFalse(info["looks_like_collections"])

    def test_object_list_with_id_fields(self):
        payload = [
            {"id": 11, "title": "a"},
            {"designId": 22, "title": "b"},
            {"design": {"id": 33, "title": "c"}},
            {"id": 11, "title": "dup"},
        ]
        ids, info = extract_favorite_ids(payload)
        self.assertEqual(ids, ["11", "22", "33"])
        self.assertTrue(info["recognized"])

    def test_total_hits_shape(self):
        payload = {"total": 2, "hits": [{"id": 1}, {"id": 2}]}
        ids, info = extract_favorite_ids(payload)
        self.assertEqual(ids, ["1", "2"])
        self.assertEqual(info["total"], 2)
        self.assertEqual(info["shape"]["list_key"], "hits")
        self.assertIn("id", info["shape"]["entry_keys"])

    def test_nested_data_shape(self):
        payload = {"code": 0, "data": {"totalCount": 1, "items": [{"designId": 9}]}}
        ids, info = extract_favorite_ids(payload)
        self.assertEqual(ids, ["9"])
        self.assertEqual(info["total"], 1)

    def test_empty_list_recognized(self):
        ids, info = extract_favorite_ids({"total": 0, "hits": []})
        self.assertEqual(ids, [])
        self.assertTrue(info["recognized"])

    def test_collection_like_entries_not_treated_as_designs(self):
        payload = {
            "total": 3,
            "hits": [
                {"id": 500, "name": "我的收藏夹", "designCount": 42},
                {"id": 501, "name": "另一个", "modelCount": 3},
                {"id": 502, "title": "实测形状", "designCnt": 7, "isDefault": False},
            ],
        }
        ids, info = extract_favorite_ids(payload)
        self.assertEqual(ids, [])
        self.assertTrue(info["looks_like_collections"])
        self.assertEqual(info["collection_like_count"], 3)

    def test_unrecognized_shape(self):
        ids, info = extract_favorite_ids({"message": "ok"})
        self.assertEqual(ids, [])
        self.assertFalse(info["recognized"])


class FetchFavoriteIdsTest(unittest.TestCase):
    def test_listlite_success_with_auth_headers(self):
        # 实测形状：listlite 返回收藏夹，逐夹拉模型汇总
        session = _FakeSession(
            [
                ("listlite", _FakeResponse(200, {
                    "default": {"id": 900, "title": "默认收藏夹", "designCnt": 2,
                                "isDefault": True},
                    "download": None,
                    "printLater": None,
                    "total": 1,
                    "hits": [{"id": 900, "title": "默认收藏夹", "designCnt": 2,
                              "isDefault": True, "status": 0}],
                })),
                ("/favorites/900", _FakeResponse(
                    200, {"total": 2, "hits": [{"id": 1}, {"id": 2}]})),
            ]
        )
        ids, probe = fetch_favorite_ids(
            "token=fake-token-value", session=session,
            bases=["https://api.example.cn"], sleep_fn=lambda *_: None,
        )
        self.assertEqual(ids, ["1", "2"])
        self.assertTrue(probe["ok"])
        self.assertEqual(probe["endpoint"], "listlite+collections")
        self.assertEqual(probe["count"], 2)
        self.assertEqual(probe["designs_count"], 2)
        self.assertEqual(probe["collections_count"], 1)
        self.assertEqual(probe["design_cnt_sum"], 2)
        headers = session.calls[0][1]
        self.assertEqual(headers["Authorization"], "Bearer fake-token-value")
        self.assertIn("fake-token-value", headers["Cookie"])
        # probe 信息绝不含 cookie/token 值
        self.assertNotIn("fake-token-value", json.dumps(probe))

    def test_parse_collections_special_keys_dedup(self):
        payload = {
            "default": {"id": 1, "title": "默认", "designCnt": 10, "isDefault": True},
            "download": {"id": 2, "title": "已下载", "designCnt": 3},
            "printLater": {"id": 3, "title": "稍后打印", "designCnt": 0},
            "total": 2,
            "hits": [
                {"id": 1, "title": "默认", "designCnt": 10, "isDefault": True},
                {"id": 4, "title": "自定义夹", "designCnt": 5, "isDefault": False},
            ],
        }
        colls = parse_collections(payload)
        self.assertEqual([c["id"] for c in colls], ["1", "2", "3", "4"])
        self.assertEqual(sum(c["design_cnt"] for c in colls), 18)

    def test_collections_aggregate_dedup_and_single_failure_tolerated(self):
        session = _FakeSession(
            [
                ("listlite", _FakeResponse(200, {
                    "total": 3,
                    "hits": [
                        {"id": 10, "title": "夹A", "designCnt": 2},
                        {"id": 11, "title": "夹B", "designCnt": 2},
                        {"id": 12, "title": "坏夹", "designCnt": 9},
                    ],
                })),
                ("/favorites/10", _FakeResponse(
                    200, {"hits": [{"id": 100}, {"designId": 101}]})),
                ("/favorites/11", _FakeResponse(
                    200, {"data": {"designs": [{"design": {"id": 101}},
                                               {"id": 102}]}})),
                ("/favorites/12", _FakeResponse(500)),
            ]
        )
        ids, probe = fetch_favorite_ids(
            "token=fake", session=session,
            bases=["https://api.example.cn"], sleep_fn=lambda *_: None,
        )
        self.assertEqual(ids, ["100", "101", "102"])
        self.assertEqual(probe["collections_count"], 3)
        self.assertEqual(probe["design_cnt_sum"], 13)
        self.assertEqual(probe["designs_count"], 3)
        self.assertEqual(len(probe["collection_errors"]), 1)
        self.assertEqual(probe["collection_errors"][0]["collection_id"], "12")
        self.assertEqual(
            [c["parsed_count"] for c in probe["collections"]], [2, 2, 0])

    def test_all_collections_fail_falls_back_to_designs(self):
        session = _FakeSession(
            [
                ("listlite", _FakeResponse(200, {
                    "total": 1,
                    "hits": [{"id": 10, "title": "夹A", "designCnt": 2}],
                })),
                ("/favorites/10", _FakeResponse(404)),
                ("my/profile", _FakeResponse(200, {"id": 5})),
                ("favorites/designs/5", _FakeResponse(
                    200, {"total": 1, "hits": [{"id": 42}]})),
            ]
        )
        ids, probe = fetch_favorite_ids(
            "token=fake", session=session,
            bases=["https://api.example.cn"], sleep_fn=lambda *_: None,
        )
        self.assertEqual(ids, ["42"])
        self.assertEqual(probe["endpoint"], "favorites/designs")

    def test_collection_metadata_only_not_treated_as_design(self):
        # 夹接口只返回收藏夹元数据时，其 id 不能当模型
        session = _FakeSession(
            [
                ("listlite", _FakeResponse(200, {
                    "total": 1,
                    "hits": [{"id": 10, "title": "夹A", "designCnt": 0}],
                })),
                ("/favorites/10", _FakeResponse(
                    200, {"id": 10, "title": "夹A", "designCnt": 0})),
                ("my/profile", _FakeResponse(200, {"id": 5})),
                ("favorites/designs/5", _FakeResponse(
                    200, {"total": 1, "hits": [{"id": 42}]})),
            ]
        )
        ids, probe = fetch_favorite_ids(
            "token=fake", session=session,
            bases=["https://api.example.cn"], sleep_fn=lambda *_: None,
        )
        self.assertNotIn("10", ids)
        self.assertEqual(ids, ["42"])

    def test_fallback_to_paginated_designs(self):
        def designs(url):
            if "offset=0" in url:
                return _FakeResponse(200, {"total": 3, "hits": [{"id": 1}, {"id": 2}]})
            return _FakeResponse(200, {"total": 3, "hits": [{"id": 3}]})

        session = _FakeSession(
            [
                ("listlite", _FakeResponse(404)),
                ("my/profile", _FakeResponse(200, {"data": {"id": 777}})),
                ("favorites/designs/777", designs),
            ]
        )
        # limit 固定 100，单页不足 limit 即停；这里用 total 判断前先返回 2 条，
        # 因 len(page_ids) < limit 会停在第一页——改用 total=2 的形状验证分页入口
        session.routes[2] = (
            "favorites/designs/777",
            _FakeResponse(200, {"total": 2, "hits": [{"id": 1}, {"id": 2}]}),
        )
        ids, probe = fetch_favorite_ids(
            "token=fake", session=session, bases=["https://api.example.cn"], sleep_fn=lambda *_: None
        )
        self.assertEqual(ids, ["1", "2"])
        self.assertEqual(probe["endpoint"], "favorites/designs")

    def test_collection_shape_falls_through_to_next_endpoint(self):
        session = _FakeSession(
            [
                (
                    "listlite",
                    _FakeResponse(
                        200,
                        {"total": 1, "hits": [{"id": 9, "name": "夹", "designCount": 5}]},
                    ),
                ),
                ("my/profile", _FakeResponse(200, {"id": 5})),
                (
                    "favorites/designs/5",
                    _FakeResponse(200, {"total": 1, "hits": [{"id": 42}]}),
                ),
            ]
        )
        ids, probe = fetch_favorite_ids(
            "token=fake", session=session, bases=["https://api.example.cn"], sleep_fn=lambda *_: None
        )
        self.assertEqual(ids, ["42"])
        self.assertTrue(probe["attempts"][0]["looks_like_collections"])

    def test_auth_failure_raises_auth_suspected(self):
        session = _FakeSession([("", _FakeResponse(401))])
        with self.assertRaises(FavoritesSyncError) as ctx:
            fetch_favorite_ids(
                "token=fake", session=session, bases=["https://api.example.cn"]
            )
        self.assertTrue(ctx.exception.auth_suspected)
        self.assertNotIn("fake", json.dumps(ctx.exception.probe_info))

    def test_empty_cookie_rejected(self):
        with self.assertRaises(FavoritesSyncError):
            fetch_favorite_ids("", session=_FakeSession([]))


class ScanLocalTest(unittest.TestCase):
    def test_scan_meta_ids_tolerates_bad_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "MW_a").mkdir()
            (root / "MW_a" / "meta.json").write_text(
                json.dumps({"id": 123, "url": "https://makerworld.com.cn/zh/models/123"}),
                encoding="utf-8",
            )
            (root / "MW_b").mkdir()
            (root / "MW_b" / "meta.json").write_text("{broken", encoding="utf-8")
            (root / "MW_c").mkdir()
            self.assertEqual(scan_local_archived_ids(root), {"123"})
            self.assertEqual(scan_local_archived_ids(root / "missing"), set())


class _ServiceHarness:
    def __init__(self, tmp, favorite_ids, config=None, archive_behavior=None):
        self.root = Path(tmp)
        self.download_dir = self.root / "data"
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "config" / "favorites_sync_state.json"
        self.favorite_ids = list(favorite_ids)
        self.config = {
            "enabled": True,
            "poll_interval_hours": 6,
            "daily_cap": 60,
            "min_interval_seconds": 0,
            "platform": "cn",
        }
        if config:
            self.config.update(config)
        self.archived_urls = []
        self.notifications = []
        self.archive_behavior = archive_behavior or {}
        self.now = datetime(2026, 12, 18, 10, 0, 0)
        self.service = FavoritesSyncService(
            cookie_getter=lambda: "token=fake-cookie",
            archive_fn=self._archive,
            notify_fn=lambda title, detail: self.notifications.append((title, detail)),
            logger=_DummyLogger(),
            config_getter=lambda: dict(self.config),
            download_dir_getter=lambda: self.download_dir,
            state_path=self.state_path,
            fetch_fn=lambda cookie: (list(self.favorite_ids), {"ok": True}),
            sleep_fn=lambda seconds: None,
            now_fn=lambda: self.now,
            initial_delay_seconds=0,
        )

    def _archive(self, url):
        self.archived_urls.append(url)
        design_id = url.rstrip("/").split("/")[-1]
        behavior = self.archive_behavior.get(design_id, "ok")
        if behavior == "ok":
            model_dir = self.download_dir / f"MW_{design_id}"
            model_dir.mkdir(parents=True, exist_ok=True)
            (model_dir / "meta.json").write_text(
                json.dumps({"id": int(design_id), "url": url}), encoding="utf-8"
            )
            return {"missing_3mf": []}
        if behavior == "missing":
            return {"missing_3mf": [{"id": 1}]}
        raise RuntimeError(behavior)

    def state(self):
        return json.loads(self.state_path.read_text(encoding="utf-8"))


class ServiceSyncTest(unittest.TestCase):
    def test_existing_local_models_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(tmp, ["1", "2"])
            existing = harness.download_dir / "MW_old"
            existing.mkdir(parents=True)
            (existing / "meta.json").write_text(
                json.dumps({"id": 1}), encoding="utf-8"
            )
            summary = harness.service.run_once(reason="manual")
            self.assertEqual(summary["archived"], 1)
            self.assertEqual(
                harness.archived_urls, ["https://makerworld.com.cn/zh/models/2"]
            )
            state = harness.state()
            self.assertEqual(state["items"]["1"]["status"], "existing")
            self.assertEqual(state["items"]["2"]["status"], "archived")
            self.assertTrue(state["initial_poll_done"])

    def test_daily_cap_limits_and_resumes_next_day(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(
                tmp, ["1", "2", "3"], config={"daily_cap": 2}
            )
            summary = harness.service.run_once(reason="manual")
            self.assertEqual(summary["archived"], 2)
            self.assertEqual(summary["pending_remaining"], 1)
            # 同日再跑受 cap 限制
            summary2 = harness.service.run_once(reason="manual")
            self.assertEqual(summary2["archived"], 0)
            self.assertEqual(summary2["pending_remaining"], 1)
            # 次日继续补存
            harness.now += timedelta(days=1)
            summary3 = harness.service.run_once(reason="manual")
            self.assertEqual(summary3["archived"], 1)
            self.assertEqual(summary3["pending_remaining"], 0)

    def test_new_favorites_prioritized_over_backfill(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(
                tmp, ["1", "2"], config={"daily_cap": 1}
            )
            harness.service.run_once(reason="manual")  # 补存 1，剩 2
            self.assertEqual(
                harness.archived_urls, ["https://makerworld.com.cn/zh/models/1"]
            )
            harness.now += timedelta(days=1)
            harness.favorite_ids = ["1", "2", "3"]  # 3 是新收藏
            harness.service.run_once(reason="manual")
            # 每日上限 1，应先存新收藏 3 而不是补存队列的 2
            self.assertEqual(
                harness.archived_urls[-1], "https://makerworld.com.cn/zh/models/3"
            )

    def test_failure_retry_limit_and_reset(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(
                tmp, ["1"], archive_behavior={"1": "网络超时"}
            )
            for _ in range(3):
                harness.service.run_once(reason="manual")
            state = harness.state()
            self.assertEqual(state["items"]["1"]["status"], "failed")
            self.assertEqual(state["items"]["1"]["attempts"], 3)
            # failed 不再自动重试
            calls_before = len(harness.archived_urls)
            harness.service.run_once(reason="manual")
            self.assertEqual(len(harness.archived_urls), calls_before)
            # 手动重置后恢复 pending
            self.assertEqual(harness.service.reset_failed(), 1)
            state = harness.state()
            self.assertEqual(state["items"]["1"]["status"], "pending")
            self.assertEqual(state["items"]["1"]["attempts"], 0)

    def test_auth_error_pauses_and_notifies_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(
                tmp, ["1", "2"], archive_behavior={"1": "HTTP 403 cookie 失效"}
            )
            summary = harness.service.run_once(reason="manual")
            self.assertEqual(summary["paused_reason"], "auth_suspected")
            self.assertEqual(len(harness.archived_urls), 1)  # 立即停，不撞第二个
            pause_notes = [n for n in harness.notifications if "暂停" in n[0]]
            self.assertEqual(len(pause_notes), 1)
            # 定时轮询在暂停期间跳过
            summary2 = harness.service.run_once(reason="scheduled")
            self.assertEqual(summary2.get("skipped"), "paused")
            self.assertEqual(len(harness.archived_urls), 1)

    def test_missing_3mf_treated_as_auth_pause(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(
                tmp, ["1"], archive_behavior={"1": "missing"}
            )
            summary = harness.service.run_once(reason="manual")
            self.assertEqual(summary["failed"], 1)
            self.assertEqual(summary["paused_reason"], "auth_suspected")

    def test_unfavorite_never_deletes_local_or_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(tmp, ["1"])
            harness.service.run_once(reason="manual")
            harness.favorite_ids = []  # 取消收藏
            harness.service.run_once(reason="manual")
            state = harness.state()
            self.assertEqual(state["items"]["1"]["status"], "archived")
            self.assertTrue((harness.download_dir / "MW_1" / "meta.json").exists())

    def test_state_atomic_write_no_tmp_left(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(tmp, ["1"])
            harness.service.run_once(reason="manual")
            leftovers = list(harness.state_path.parent.glob("*.tmp-*"))
            self.assertEqual(leftovers, [])
            self.assertTrue(harness.state_path.exists())

    def test_probe_without_cookie_returns_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ServiceHarness(tmp, ["1"])
            harness.service._cookie_getter = lambda: ""
            result = harness.service.probe()
            self.assertFalse(result["ok"])
            self.assertIn("Cookie", result["error"])


if __name__ == "__main__":
    unittest.main()
