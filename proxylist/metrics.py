from prometheus_client.core import GaugeMetricFamily, REGISTRY
from prometheus_client.registry import Collector

from proxylist.models import Proxy

METRICS = {
    "shadowmere_proxies_total": (
        "The total number of registered proxies",
        lambda: Proxy.objects.count(),
    ),
    "shadowmere_active_proxies_total": (
        "The total number of active proxies",
        lambda: Proxy.objects.filter(is_active=True).count(),
    ),
}


class CustomCollector(Collector):
    def collect(self):
        for name, (doc, value) in METRICS.items():
            yield GaugeMetricFamily(name, doc, value=value())

    # Without describe(), REGISTRY.register() calls collect(), which queries the DB at import time.
    def describe(self):
        for name, (doc, _) in METRICS.items():
            yield GaugeMetricFamily(name, doc)


def register_metrics() -> None:
    REGISTRY.register(CustomCollector())
