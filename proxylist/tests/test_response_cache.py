from django.core.cache import cache
from django.test import TestCase

from proxylist.models import Proxy


class ResponseCacheTest(TestCase):
    fixtures = ["proxies.json"]

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def _count(self):
        response = self.client.get("/api/proxies/")
        self.assertEqual(response.status_code, 200)
        return response.json()["count"]

    def test_response_is_cached_until_the_cache_is_cleared(self):
        total = self._count()
        # A queryset delete doesn't call Proxy.save(), so the cache stays in place.
        Proxy.objects.filter(pk=Proxy.objects.first().pk).delete()
        self.assertEqual(self._count(), total)

        cache.clear()
        self.assertEqual(self._count(), total - 1)

    def test_empty_and_missing_vary_headers_are_cached_separately(self):
        """Regression test for CVE-2026-113593, fixed in Django 6.0.10."""
        cached = self.client.get("/api/proxies/")
        self.assertEqual(cached.status_code, 200)
        response = self.client.get("/api/proxies/", headers={"accept": ""})
        self.assertNotEqual(response.content, cached.content)

    def test_different_queries_are_cached_separately(self):
        first = self.client.get("/api/proxies/?is_active=true").json()
        second = self.client.get("/api/proxies/?is_active=false").json()
        self.assertEqual(first["count"] + second["count"], Proxy.objects.count())
        self.assertTrue(all(p["is_active"] for p in first["results"]))
        self.assertFalse(any(p["is_active"] for p in second["results"]))
