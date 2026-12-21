import hashlib
import logging
import time
from itertools import cycle

import requests
from django.core.cache import caches
from django.utils.timezone import now
from requests.exceptions import InvalidJSONError, RequestException

from shadowmere.settings import CACHE_LOCATION_SECONDS, SHADOWTEST_SERVERS

log = logging.getLogger("django")

shadowtest_iterator = cycle(SHADOWTEST_SERVERS)

location_cache = caches["proxy_location"]

# Sentinel cached for addresses that resolve to no location, so dead proxies are
# not re-tested on every cycle within the cache window.
NO_LOCATION = "__no_location__"

# (connect, read). Shadowtest allows 30 seconds per proxy test by default, so the
# read timeout must stay above that to receive its answer for slow proxies.
SHADOWTEST_TIMEOUT_SECONDS = (10, 60)


class ShadowtestError(Exception):
    pass


def get_proxy_location(proxy_url):
    # Return the cached result if it exists
    # This should make t easier for the testing mechanism by avoiding double testing
    cache_key = f"proxy_location:{hashlib.sha256(proxy_url.encode('utf-8', errors='ignore')).hexdigest()}"
    cached_result = location_cache.get(cache_key)
    if cached_result is not None:
        log.info(
            "Using cached location",
            extra={"source": "get_proxy_location", "address": proxy_url},
        )
        return None if cached_result == NO_LOCATION else cached_result

    retries = 5
    delay = 1

    for attempt in range(retries):
        errored = False
        r = None
        try:
            shadowtest_url = next(shadowtest_iterator)
            r = requests.post(
                shadowtest_url,
                data={"address": proxy_url},
                timeout=SHADOWTEST_TIMEOUT_SECONDS,
            )
        except RequestException as e:
            log.error(
                f"Error connecting to Shadowtest: {e}",
                extra={"source": "get_proxy_location", "address": proxy_url},
            )
            errored = True

        if errored or r.status_code == 500:
            log.warning(
                f"Shadowtest error encountered. Retry {attempt + 1}/{retries} after {delay} seconds.",
                extra={"source": "get_proxy_location", "address": proxy_url},
            )
            if attempt < retries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            else:
                log.error(
                    "Max retries reached. Giving up on getting proxy location.",
                    extra={"source": "get_proxy_location", "address": proxy_url},
                )
                raise ShadowtestError()

        if r.status_code != 200:
            location_cache.set(cache_key, NO_LOCATION, CACHE_LOCATION_SECONDS)
            return None
        try:
            output = r.json()
            if "Location" not in output:
                location_cache.set(cache_key, NO_LOCATION, CACHE_LOCATION_SECONDS)
                return None
        except InvalidJSONError:
            location_cache.set(cache_key, NO_LOCATION, CACHE_LOCATION_SECONDS)
            return None

        location_cache.set(cache_key, output, CACHE_LOCATION_SECONDS)
        return output


def update_proxy_status(proxy) -> None:
    try:
        ip_information = get_proxy_location(proxy_url=proxy.url)
    except ShadowtestError:
        log.error(f"Shadowtest is experiencing issues. Skipping updating {proxy.id}")
        return

    if ip_information:
        proxy.is_active = True
        proxy.ip_address = ip_information.get("IPAddress")
        proxy.last_active = now()
        proxy.times_check_succeeded = proxy.times_check_succeeded + 1
        if (
            proxy.location != ip_information.get("Location")
            or proxy.location_country == ""
        ):
            proxy.location = ip_information.get("Location")
            proxy.location_country_code = ip_information.get("CountryCode")
            proxy.location_country = ip_information.get("Country")
    else:
        proxy.is_active = False
        proxy.location = "unknown"
        proxy.location_country = ""
        proxy.location_country_code = ""

    proxy.times_checked = proxy.times_checked + 1
    proxy.last_checked = now()
