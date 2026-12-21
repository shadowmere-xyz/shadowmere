from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils.timezone import now

from proxylist.models import BlackListHost, Proxy, Subscription


class AdminPagesTest(TestCase):
    fixtures = ["proxies.json"]

    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser("root")
        cls.subscription = Subscription.objects.create(url="https://example.com/sub")
        cls.blacklisted = BlackListHost.objects.create(host="10.0.0.1")
        cls.proxy = Proxy.objects.first()

    def setUp(self):
        self.client.force_login(self.admin)

    def test_pages_render(self):
        urls = [reverse("admin:index")]
        for model, instance in (
            ("proxy", self.proxy),
            ("subscription", self.subscription),
            ("blacklisthost", self.blacklisted),
        ):
            urls.append(reverse(f"admin:proxylist_{model}_changelist"))
            urls.append(reverse(f"admin:proxylist_{model}_add"))
            urls.append(reverse(f"admin:proxylist_{model}_change", args=[instance.pk]))
        for url in urls:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def _changelist_ids(self, **params):
        response = self.client.get(reverse("admin:proxylist_proxy_changelist"), params)
        # An invalid lookup redirects to ?e=1 instead of filtering.
        self.assertEqual(response.status_code, 200)
        return set(response.context["cl"].queryset.values_list("id", flat=True))

    def test_proxy_filters(self):
        Proxy.objects.update(is_active=False, last_active="2020-01-01T00:00:00Z")
        Proxy.objects.filter(pk=self.proxy.pk).update(is_active=True, last_active=now())
        today = now().date().isoformat()

        for params in (
            {"is_active__exact": "1"},
            {
                "last_active__range__gte": today,
                "last_active__range__lte": today,
            },
            {"last_active__year": str(now().year)},
        ):
            with self.subTest(params=params):
                self.assertEqual(self._changelist_ids(**params), {self.proxy.pk})

    def test_proxy_search(self):
        host = self.proxy.url.rsplit("@", 1)[1]
        self.assertEqual(self._changelist_ids(q=host), {self.proxy.pk})

    def test_purge_matching_proxies_action(self):
        host = self.proxy.url.rsplit("@", 1)[1].rsplit(":", 1)[0]
        blacklisted = BlackListHost.objects.create(host=host)
        others = Proxy.objects.exclude(url__contains=f"@{host}:").count()

        response = self.client.post(
            reverse("admin:proxylist_blacklisthost_changelist"),
            {"action": "purge_matching_proxies", "_selected_action": [blacklisted.pk]},
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Proxy.objects.filter(pk=self.proxy.pk).exists())
        self.assertEqual(Proxy.objects.count(), others)
