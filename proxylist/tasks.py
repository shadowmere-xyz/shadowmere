import inspect
import logging
from concurrent.futures import ThreadPoolExecutor

import requests
from django.conf import settings
from django.core.cache import cache
from django.db.models import F, FloatField
from django.db.models.functions import Coalesce
from django.utils.timezone import now
from huey import crontab
from huey.contrib.djhuey import db_periodic_task
from requests.exceptions import RequestException

from proxylist.base64_decoder import decode_base64
from proxylist.models import (
    Proxy,
    Subscription,
    get_blacklisted_hosts,
    get_host,
    get_sip002,
)
from proxylist.proxy import ShadowtestError, get_proxy_location, update_proxy_status

CONCURRENT_CHECKS = 300
SUBSCRIPTION_TIMEOUT_SECONDS = 60
CONNECTIVITY_TIMEOUT_SECONDS = 10
LOW_QUALITY_THRESHOLD = 0.2

log = logging.getLogger("django")


def _current_task_name() -> str:
    frame = inspect.currentframe()
    outermost_name = "unknown"
    while frame is not None:
        if frame.f_globals.get("__name__") == __name__ and frame.f_code.co_name not in (
            "_current_task_name",
            "_task_extra",
        ):
            outermost_name = frame.f_code.co_name
        frame = frame.f_back
    return outermost_name


def _task_extra(**kwargs) -> dict:
    return {"task": _current_task_name(), **kwargs}


@db_periodic_task(crontab(minute="15", hour="10"))
def remove_low_quality_proxies_scheduled() -> None:
    remove_low_quality_proxies()


@db_periodic_task(crontab(minute="*/20"))
def update_status_scheduled() -> None:
    update_status()


@db_periodic_task(crontab(minute="0"))
def poll_subscriptions_scheduled() -> None:
    poll_subscriptions()


def remove_low_quality_proxies() -> None:
    log.info("Removing low quality proxies", extra=_task_extra())
    start_time = now()
    deleted_count, _ = Proxy.objects.filter(
        is_active=False,
        times_checked__gt=1,
        times_check_succeeded__lt=Coalesce(
            F("times_checked") * LOW_QUALITY_THRESHOLD, 0, output_field=FloatField()
        ),
    ).delete()
    log.info(
        f"Removed {deleted_count} low quality proxies",
        extra=_task_extra(
            removed=deleted_count, start_time=start_time, finish_time=now()
        ),
    )


PROXY_UPDATE_FIELDS = [
    "is_active",
    "ip_address",
    "last_active",
    "location",
    "location_country_code",
    "location_country",
    "times_checked",
    "times_check_succeeded",
    "last_checked",
]


def _check_connectivity() -> bool:
    try:
        req = requests.get(
            "https://clients3.google.com/generate_204",
            timeout=CONNECTIVITY_TIMEOUT_SECONDS,
        )
    except RequestException:
        log.error(
            "The Shadowmere host is having connection issues. Skipping test cycle.",
            extra=_task_extra(),
        )
        return False
    if req.status_code != 204:
        log.error(
            "The Shadowmere host is having connection issues. Skipping test cycle.",
            extra=_task_extra(),
        )
        return False
    return True


def _update_proxy_status_or_log(proxy: Proxy) -> None:
    try:
        update_proxy_status(proxy)
    except Exception as e:
        log.exception(
            "Unexpected error checking proxy",
            extra=_task_extra(proxy_id=proxy.id, error=f"{e}"),
        )


def _run_proxy_checks(proxies: list[Proxy]) -> None:
    with ThreadPoolExecutor(max_workers=CONCURRENT_CHECKS) as executor:
        executor.map(_update_proxy_status_or_log, proxies)
    log.info("Proxies statuses checked. Saving new status now.", extra=_task_extra())


def _persist_proxy_updates(proxies: list[Proxy]) -> int:
    if not proxies:
        return 0
    Proxy.objects.bulk_update(proxies, PROXY_UPDATE_FIELDS, batch_size=500)
    cache.clear()
    return len(proxies)


def update_status():
    log.info("Updating proxies status", extra=_task_extra())
    start_time = now()

    if not _check_connectivity():
        return
    log.info(
        "Using ShadowTest URLs", extra=_task_extra(urls=settings.SHADOWTEST_SERVERS)
    )

    proxies = list(Proxy.objects.all())
    _run_proxy_checks(proxies)
    saved = _persist_proxy_updates(proxies)

    log.info(
        "Update completed",
        extra=_task_extra(saved=saved, start_time=start_time, finish_time=now()),
    )


def decode_line(line: str | bytes) -> list[str] | None:
    try:
        if isinstance(line, str):
            line = line.encode("utf-8")
        decoded = decode_base64(line)
        if decoded is None:
            log.warning(
                "Base64 decoding returned None",
                extra=_task_extra(line=line[:200]),
            )
            return None
        return decoded.decode("utf-8", errors="replace").split("\n")
    except Exception as error:
        log.error(
            "Failed decoding line",
            extra=_task_extra(line=line[:200] if line else "", error=error),
        )
        return None


def _decode_subscription_lines(r, subscription) -> list[str]:
    if subscription.kind == Subscription.SubscriptionKind.PLAIN:
        return [line.decode("utf-8", errors="replace") for line in r.iter_lines()]
    if subscription.kind == Subscription.SubscriptionKind.BASE64:
        return decode_line(line=b"".join(r.iter_lines())) or []
    return []


def _collect_candidate_urls(subscriptions) -> set[str]:
    candidate_urls: set[str] = set()
    for subscription in subscriptions:
        log.info(
            "Fetching subscription",
            extra=_task_extra(subscription=subscription.url),
        )
        try:
            r = requests.get(subscription.url, timeout=SUBSCRIPTION_TIMEOUT_SECONDS)
            if r.status_code != 200:
                error_message = (
                    f"We are facing issues getting this subscription "
                    f"{subscription.url} ({r.status_code} {r.text})"
                )
                log.warning(
                    error_message,
                    extra=_task_extra(
                        subscription=subscription.url,
                        status_code=r.status_code,
                        text=r.text,
                    ),
                )
                subscription.alive = False
                subscription.error_message = error_message[:10000]
                subscription.save()
                continue
            for line in _decode_subscription_lines(r, subscription):
                url = extract_sip002_url(line)
                if url:
                    candidate_urls.add(url)
            subscription.alive_timestamp = now()
            if subscription.alive is False:
                subscription.alive = True
            if subscription.error_message != "":
                subscription.error_message = ""
        except (
            requests.exceptions.ConnectionError,
            requests.exceptions.SSLError,
            requests.exceptions.ReadTimeout,
        ) as e:
            log.error(
                "Failed to get subscription",
                extra=_task_extra(error=f"{e}", subscription=subscription.url),
            )
            subscription.error_message = f"{e}"
            subscription.alive = False
        except AttributeError as e:
            log.warning(
                "Error decoding subscription",
                extra=_task_extra(error=f"{e}", subscription=subscription.url),
            )
            subscription.error_message = f"{e}"
            subscription.alive = False
        subscription.save()
    return _without_blacklisted(candidate_urls)


def _without_blacklisted(urls: set[str]) -> set[str]:
    # Proxy.save() doesn't run the field validators, so the blacklist has to be
    # applied here. Doing it before testing also avoids needless checks.
    blacklisted_hosts = get_blacklisted_hosts()
    return {url for url in urls if get_host(url) not in blacklisted_hosts}


def _test_candidate_urls(candidate_urls: set[str]) -> list[Proxy | None]:
    log.info(
        "Testing unique new addresses",
        extra=_task_extra(count=len(candidate_urls)),
    )
    with ThreadPoolExecutor(max_workers=CONCURRENT_CHECKS) as executor:
        return list(executor.map(test_and_create_proxy, candidate_urls))


def poll_subscriptions() -> None:
    log.info("Started polling subscriptions", extra=_task_extra())
    start_time = now()
    all_urls = set(Proxy.objects.values_list("url", flat=True))
    candidate_urls = _collect_candidate_urls(Subscription.objects.filter(enabled=True))
    candidate_urls -= all_urls
    proxy_results = _test_candidate_urls(candidate_urls)

    saved_proxies, found_proxies = save_proxies(proxy_results)

    log.info(
        "Finished polling subscriptions",
        extra=_task_extra(
            found=found_proxies,
            saved=saved_proxies,
            start_time=start_time,
            finish_time=now(),
        ),
    )


def save_proxies(proxies: list[Proxy | None]) -> tuple[int, int]:
    log.info("Saving proxies", extra=_task_extra())
    saved_proxies = 0
    found_proxies = 0
    for proxy in proxies:
        if proxy is not None:
            found_proxies += 1
            log.info(f"saving {proxy}", extra=_task_extra())
            try:
                proxy.save()
                saved_proxies += 1
            except Exception as e:
                log.warning(
                    "Failed to save proxy",
                    extra=_task_extra(proxy=proxy, error=f"{e}"),
                )
    return saved_proxies, found_proxies


def extract_sip002_url(line: str) -> str | None:
    line = str(line).strip()
    if not line.startswith("ss://"):
        return None
    try:
        url = get_sip002(line)
    except UnicodeDecodeError:
        return None
    return url or None


def test_and_create_proxy(url: str) -> Proxy | None:
    try:
        location = get_proxy_location(url)
    except ShadowtestError:
        log.error(
            "Shadowtest is experiencing issues. Skipping candidate proxy",
            extra=_task_extra(address=url),
        )
        return None
    if location is None or location == "unknown":
        return None
    return Proxy(url=url)
