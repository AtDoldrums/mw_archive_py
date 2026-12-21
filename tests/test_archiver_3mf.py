import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

# 本机可能缺 requests/bs4，archiver 顶层导入它们；测试只用假 session，桩掉即可。
try:
    import requests  # noqa: F401
except ImportError:
    stub = types.ModuleType("requests")
    stub.Session = object
    sys.modules["requests"] = stub
try:
    import bs4  # noqa: F401
except ImportError:
    stub = types.ModuleType("bs4")
    stub.BeautifulSoup = object
    sys.modules["bs4"] = stub

import archiver
from archiver import (
    _build_instance_api_candidates,
    _clear_3mf_template_cache,
    fetch_instance_3mf,
    get_last_3mf_failure,
)

CN_ORIGIN = "https://makerworld.com.cn"
CN_API_URL = "https://makerworld.com.cn/api/v1/design-service/instance/111/f3mf?type=download&fileType="


class FakeResponse:
    def __init__(self, status_code=200, payload=None, text=""):
        self.status_code = status_code
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class FakeSession:
    """按 URL 子串匹配返回响应；记录请求顺序。"""

    def __init__(self, routes):
        self.headers = {"User-Agent": "test"}
        self.routes = routes  # list[(substring, FakeResponse|Exception)]
        self.calls = []

    def get(self, url, timeout=None, headers=None):
        self.calls.append(url)
        for needle, resp in self.routes:
            if needle in url:
                if isinstance(resp, Exception):
                    raise resp
                return resp
        return FakeResponse(404, text="not found")


OK = FakeResponse(200, {"data": {"name": "a.3mf", "url": "https://cdn.example/a.3mf"}})


class CandidateTests(unittest.TestCase):
    def test_cn_candidates_api_first_and_few(self):
        cands = _build_instance_api_candidates(111, CN_API_URL, CN_ORIGIN, None)
        self.assertLessEqual(len(cands), 9)
        self.assertTrue(cands[0].startswith("https://api.bambulab.cn/v1/design-service/instance/111/f3mf"))
        # makerworld 域名候选排在 api 域名之后
        mw_idx = [i for i, c in enumerate(cands) if "makerworld" in c]
        api_idx = [i for i, c in enumerate(cands) if "api.bambulab.cn" in c]
        self.assertLess(max(api_idx), min(mw_idx))
        self.assertEqual(len(cands), len(set(cands)))

    def test_global_candidates(self):
        cands = _build_instance_api_candidates(
            222,
            "https://makerworld.com/api/v1/design-service/instance/222/f3mf?type=download&fileType=",
            "https://makerworld.com",
            None,
        )
        self.assertTrue(cands[0].startswith("https://api.bambulab.com/v1/"))
        self.assertLessEqual(len(cands), 9)


class FetchTests(unittest.TestCase):
    def setUp(self):
        _clear_3mf_template_cache()
        archiver._3mf_last_request_at[0] = 0.0
        self.sleeps = []
        self.clock = [1000.0]

    def _fetch(self, session, inst_id=111):
        return fetch_instance_3mf(
            session,
            inst_id,
            "token=SECRET; other=1",
            CN_API_URL.replace("111", str(inst_id)),
            origin=CN_ORIGIN,
            sleep_fn=self.sleeps.append,
            clock_fn=lambda: self.clock[0],
        )

    def test_template_cache_hit_single_request(self):
        # 第一次 api.bambulab.cn 失败、makerworld 成功 -> 缓存 makerworld 模板
        session = FakeSession([
            ("api.bambulab.cn", FakeResponse(401, text="unauthorized")),
            ("makerworld.com.cn/api/v1", OK),
        ])
        name, url, used = self._fetch(session, 111)
        self.assertTrue(url)
        self.assertIn("makerworld", used)
        first_calls = len(session.calls)

        # 第二个 instance：只试缓存模板，1 次请求成功
        session2 = FakeSession([("makerworld.com.cn/api/v1", OK)])
        self.clock[0] += 10
        name, url, used = self._fetch(session2, 222)
        self.assertTrue(url)
        self.assertEqual(len(session2.calls), 1)
        self.assertIn("/instance/222/", session2.calls[0])
        self.assertGreater(first_calls, 1)

    def test_429_stops_immediately(self):
        session = FakeSession([("api.bambulab.cn", FakeResponse(429, text="too many"))])
        name, url, used = self._fetch(session)
        self.assertEqual(url, "")
        self.assertEqual(len(session.calls), 1)
        failure = get_last_3mf_failure()
        self.assertEqual(failure["reason"], "rate_limited")
        self.assertNotIn("SECRET", str(failure))

    def test_challenge_page_stops_immediately(self):
        session = FakeSession([
            ("api.bambulab.cn", FakeResponse(403, text="<html>Just a moment... cloudflare</html>")),
        ])
        name, url, used = self._fetch(session)
        self.assertEqual(url, "")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(get_last_3mf_failure()["reason"], "challenge")

    def test_rate_limit_between_instances(self):
        session = FakeSession([("api.bambulab.cn", OK)])
        self._fetch(session, 111)
        self.assertEqual(self.sleeps, [])  # 第一次不限速
        self.clock[0] += 0.5  # 距上次 0.5s，应补睡 1.0s
        self._fetch(session, 222)
        self.assertEqual(len(self.sleeps), 1)
        self.assertAlmostEqual(self.sleeps[0], 1.0, places=5)
        self.clock[0] += 5  # 间隔足够，不睡
        self._fetch(session, 333)
        self.assertEqual(len(self.sleeps), 1)

    def test_all_http_fail_no_curl_replay(self):
        session = FakeSession([])  # 全部 404
        name, url, used = self._fetch(session)
        self.assertEqual(url, "")
        # 只走候选列表一遍（个位数），不 curl 重放
        self.assertLessEqual(len(session.calls), 9)
        self.assertEqual(get_last_3mf_failure()["reason"], "http_error")


if __name__ == "__main__":
    unittest.main()
