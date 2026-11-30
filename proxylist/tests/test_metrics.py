from django.test import TestCase
from prometheus_client import CollectorRegistry

from proxylist.metrics import CustomCollector


class MetricsCollectorTests(TestCase):
    def test_register_does_not_query_database(self):
        with self.assertNumQueries(0):
            CollectorRegistry(auto_describe=True).register(CustomCollector())

    def test_collect_reports_proxy_counts(self):
        registry = CollectorRegistry()
        registry.register(CustomCollector())
        self.assertEqual(registry.get_sample_value("shadowmere_proxies_total"), 0)
        self.assertEqual(registry.get_sample_value("shadowmere_active_proxies_total"), 0)
