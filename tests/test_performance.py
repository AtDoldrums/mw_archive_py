import ast
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "app"))

from gallery_index import paginate_gallery, slim_gallery_entry
from thumbnails import get_or_create_thumbnail, thumbnail_cache_path


def _load_cache_middleware():
    """从 server.py 抽取 CacheControlMiddleware 单独测试（避免导入 fastapi 全栈）。"""
    source = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "CacheControlMiddleware":
            code = ast.get_source_segment(source, node)
            namespace = {}
            exec(code, namespace)
            return namespace["CacheControlMiddleware"]
    raise AssertionError("CacheControlMiddleware not found")


class ThumbnailTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cache = self.root / ".thumbs"

    def tearDown(self):
        self.tmp.cleanup()

    def _make_image(self, name="cover.png", size=(1600, 1200)):
        from PIL import Image

        path = self.root / name
        Image.new("RGBA", size, (200, 30, 30, 128)).save(path)
        return path

    def test_generates_and_caches_thumbnail(self):
        src = self._make_image()
        thumb = get_or_create_thumbnail(src, self.cache, 640)
        self.assertIsNotNone(thumb)
        self.assertTrue(thumb.is_file())
        from PIL import Image

        with Image.open(thumb) as img:
            self.assertEqual(img.width, 640)
            self.assertEqual(img.format, "JPEG")
        # 二次命中缓存，同一路径
        self.assertEqual(get_or_create_thumbnail(src, self.cache, 640), thumb)
        # 缩略图显著小于原图
        self.assertLess(thumb.stat().st_size, src.stat().st_size)

    def test_small_image_falls_back_to_original(self):
        src = self._make_image("small.png", size=(100, 80))
        self.assertIsNone(get_or_create_thumbnail(src, self.cache, 640))

    def test_non_image_and_missing_fall_back(self):
        other = self.root / "model.3mf"
        other.write_bytes(b"fake")
        self.assertIsNone(get_or_create_thumbnail(other, self.cache, 640))
        self.assertIsNone(get_or_create_thumbnail(self.root / "nope.png", self.cache, 640))

    def test_cache_key_changes_with_source_mtime(self):
        src = self._make_image()
        first = thumbnail_cache_path(src, self.cache, 640)
        stat = src.stat()
        import os

        os.utime(src, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
        self.assertNotEqual(thumbnail_cache_path(src, self.cache, 640), first)


class GallerySlimTests(unittest.TestCase):
    def test_slim_drops_heavy_fields(self):
        entry = {
            "baseName": "MW_1_x", "title": "x", "id": 1, "cover": "c.png",
            "dir": "MW_1_x", "source": "mw_cn", "tags": ["a"],
            "summary": "很长的简介" * 500,
            "author": {"name": "n", "url": "u", "avatarRelPath": "images/a.png"},
            "stats": {"likes": 3, "favorites": 0, "prints": 1, "downloads": 2, "extra": 9},
            "instanceCount": 5, "publishedAt": "2026-01-01", "collectedAt": "2026-01-02",
            "meta_mtime": 1, "meta_mtime_ns": 2, "indexedAt": "t",
        }
        slim = slim_gallery_entry(entry)
        self.assertNotIn("summary", slim)
        self.assertNotIn("instanceCount", slim)
        self.assertNotIn("meta_mtime_ns", slim)
        self.assertEqual(slim["author"], {"name": "n", "avatarRelPath": "images/a.png"})
        self.assertEqual(slim["stats"], {"likes": 3, "prints": 1, "downloads": 2})
        self.assertEqual(slim["cover"], "c.png")

    def test_pagination_envelope_and_compat(self):
        items = list(range(50))
        self.assertEqual(paginate_gallery(items), items)
        page = paginate_gallery(items, limit=20, offset=40)
        self.assertEqual(page["total"], 50)
        self.assertEqual(page["items"], list(range(40, 50)))


class CacheHeaderTests(unittest.TestCase):
    def setUp(self):
        self.mw = _load_cache_middleware()(app=None)

    def test_image_paths_immutable(self):
        for path in ("/files/MW_1/images/cover.png", "/api/thumb/MW_1/images/cover.png",
                     "/api/models/MW_1/file/images/cover.jpg", "/static/imgs/fav.png"):
            value = self.mw._cache_value(path, "w=640")
            self.assertIn("immutable", value, path)

    def test_static_versioned_vs_unversioned(self):
        self.assertIn("31536000", self.mw._cache_value("/static/js/gallery.js", "v=5.10"))
        self.assertIn("max-age=3600", self.mw._cache_value("/static/js/gallery.js", ""))

    def test_api_json_no_cache(self):
        self.assertIsNone(self.mw._cache_value("/api/gallery", ""))
        self.assertIsNone(self.mw._cache_value("/", ""))


class EndpointThreadpoolTests(unittest.TestCase):
    def test_no_async_endpoints_blocking_event_loop(self):
        source = (ROOT / "app" / "server.py").read_text(encoding="utf-8")
        async_defs = [l for l in source.splitlines() if l.startswith("async def ")]
        # 仅保留 startup/shutdown，其余端点为同步 def 走线程池
        self.assertEqual(async_defs, ["async def startup_events():", "async def shutdown_events():"])


if __name__ == "__main__":
    unittest.main()
