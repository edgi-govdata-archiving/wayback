"""
This module provides a Python API for accessing versions (timestamped captures)
of a URL. There are existing open-source Python packages for the Internet
Archive API (the best-established one seems to be
https://internetarchive.readthedocs.io/en/latest/) but none that expose the
list of versions of a URL.

References used in writing this module:
* https://ws-dl.blogspot.fr/2013/07/2013-07-15-wayback-machine-upgrades.html

Other potentially useful links:
* https://blog.archive.org/developers/
* https://archive.readme.io/docs/memento
"""

from base64 import b32encode
from datetime import date, timedelta
import hashlib
import logging
import re
import requests
import requests.adapters
from requests.exceptions import (
    ChunkedEncodingError,
    ConnectionError,
    ContentDecodingError,
    ProxyError,
    RetryError,
    Timeout,
)
import time
from typing import Optional
from urllib.parse import urljoin, urlparse
from urllib3.exceptions import (
    ConnectTimeoutError,
    MaxRetryError,
    NewConnectionError,
    ReadTimeoutError,
)
import urllib3.response
from warnings import warn
from . import _utils, __version__
from ._models import CdxRecord, Memento, Mode
from .exceptions import (
    WaybackException,
    UnexpectedResponseFormat,
    BlockedByRobotsError,
    BlockedSiteError,
    MementoPlaybackError,
    NoMementoError,
    WaybackRetryError,
    RateLimitError,
)


logger = logging.getLogger(__name__)

CDX_SEARCH_URL = 'https://web.archive.org/cdx/search/cdx'

REDUNDANT_HTTP_PORT = re.compile(r'^(http://[^:/]+):80(.*)$')
REDUNDANT_HTTPS_PORT = re.compile(r'^(https://[^:/]+):443(.*)$')
DATA_URL_START = re.compile(r'data:[\w]+/[\w]+;base64')
# Matches URLs w/ users w/no pass, e-mail addresses, and mailto: URLs. These
# basically look like an e-mail or mailto: got `http://` pasted in front, e.g:
#   http://b***z@pnnl.gov/
#   http://@pnnl.gov/
#   http://mailto:first.last@pnnl.gov/
#   http://<<mailto:first.last@pnnl.gov>>/
EMAILISH_URL = re.compile(r'^https?://(<*)((mailto:)|([^/@:]*@))')
# Make sure it roughly starts with a valid protocol + domain + port?
URL_ISH = re.compile(r'^[\w+\-]+://[^/?=&]+\.\w\w+(:\d+)?(/|$)')

# Global default rate limits for various endpoints. Internet Archive folks have
# asked us to set the defaults at 80% of the hard limits.
DEFAULT_CDX_RATE_LIMIT = _utils.RateLimit(0.8 * 30 / 60)
DEFAULT_MEMENTO_RATE_LIMIT = _utils.RateLimit(0.8 * 600 / 60)

# If a rate limit response (i.e. a response with status == 429) does not
# include a `Retry-After` header, recommend pausing for this long.
DEFAULT_RATE_LIMIT_DELAY = 60


def is_malformed_url(url):
    if DATA_URL_START.search(url):
        return True

    # TODO: restrict to particular protocols?
    if url.startswith('mailto:') or EMAILISH_URL.match(url):
        return True

    if URL_ISH.match(url) is None:
        return True

    return False


def is_memento_response(response):
    return 'Memento-Datetime' in response.headers


def cdx_hash(content):
    if isinstance(content, str):
        content = content.encode()
    return b32encode(hashlib.sha1(content).digest()).decode()


def read_and_close(response):
    # Read content so it gets cached and close the response so
    # we can release the connection for reuse. See:
    # https://github.com/psf/requests/blob/eedd67462819f8dbf8c1c32e77f9070606605231/requests/sessions.py#L160-L163
    try:
        response.content
    except (ChunkedEncodingError, ContentDecodingError, RuntimeError):
        response.raw.read(decode_content=False)
    finally:
        response.close()


REDIRECT_PAGE_PATTERN = re.compile(r'Got an? HTTP 3\d\d response at crawl time', re.IGNORECASE)


def detect_view_mode_redirect(response, current_date):
    """
    Given a response for a page in view mode, detect whether it represents
    a historical redirect and return the target URL or ``None``.

    In view mode, historical redirects aren't served as actual 3xx
    responses. Instead, they are a normal web page that displays information
    about the redirect. After a short delay, JavaScript on the page
    redirects the browser. That obviously doesn't work great for us! The
    goal here is to detect that we got one of those pages and extract the
    URL that was redirected to.

    If the page looks like a redirect but we can't find the target URL,
    this raises an exception.
    """
    if (
        response.status_code == 200
        and 'x-archive-src' in response.headers
        and REDIRECT_PAGE_PATTERN.search(response.text)
    ):
        # The page should have a link to the redirect target. Only look for URLs
        # using the same timestamp to reduce the chance of picking up some other
        # link that isn't about the redirect.
        current_timestamp = _utils.format_timestamp(current_date)
        redirect_match = re.search(
            rf"""
            <a\s                              # <a> element
            (?:[^>\s]+\s)*                    # Possible other attributes
            href=(["\'])                      # href attribute and quote
            (                                 # URL of another archived page with the same timestamp
                (?:(?:https?:)//[^/]+)?       # Optional schema and host
                /web/{current_timestamp}/.*?
            )
            \1                                # End quote
            [\s|>]                            # Space before another attribute or end of element
            """,
            response.text,
            re.VERBOSE | re.IGNORECASE,
        )

        if redirect_match:
            redirect_url = redirect_match.group(2)
            if redirect_url.startswith('/'):
                redirect_url = urljoin(response.url, redirect_url)

            return redirect_url
        else:
            raise WaybackException(
                'The server sent a response in `view` mode that looks like a redirect, '
                'but the URL to redirect to could not be found on the page. Please file '
                'an issue at  https://github.com/edgi-govdata-archiving/wayback/issues/ '
                'with details about what happened.'
            )

    return None


def clean_memento_links(links, mode):
    """
    Clean up the links associated with a memento to make them more usable.
    Returns a new links dict and does not alter the original.

    Specifically, this updates the URLs of any memento references in a links
    object to URLs using the given mode. The Wayback Machine always returns
    links to the `view` mode version of a memento regardless of what mode it is
    sending the current memento in, but users will usually want links to use
    the same mode as the current memento.

    Parameters
    ----------
    links : dict
    current_mode : str

    Returns
    -------
    dict
    """
    if links is None:
        return {}
    elif not isinstance(links, dict):
        return TypeError(f'links should be a dict, not {type(links)}')

    result = {}
    for key, value in links.items():
        if 'memento' in key:
            try:
                result[key] = {  # fmt: skip
                    **value,
                    'url': _utils.set_memento_url_mode(value['url'], mode),
                }
            except Exception:
                logger.warn(
                    f'The link "{key}" should have had a memento URL in the '
                    f'`url` field, but instead it was: {value}'
                )
                result[key] = value
        else:
            result[key] = value

    return result


# Maybe a better implementation that just looks for the magic bytes.
class MaybeGzipDecoder(urllib3.response.GzipDecoder):
    """
    A response decoder for urllib3 that attempts to determine if content is
    gzipped and, if so, decode it as such. Otherwise it does not decoding at
    all and passes back the input bytes unaltered.
    """

    def __init__(self, *args, url: Optional[str] = None, **kwargs) -> None:
        self._url = url
        self._fallback_buffer = b''
        self._should_decode: Optional[bool] = None
        super().__init__(*args, **kwargs)

    # Note the urllib3 v1 and v2 signatures are slightly different here, and
    # the *args, **kwargs handle that. Luckily we don't need to care about the
    # new args for what we're doing here.
    def decompress(self, data: bytes, *args, **kwargs) -> bytes:
        if self._should_decode is None:
            self._fallback_buffer += data
            if len(self._fallback_buffer) >= 2:
                self._should_decode = self._fallback_buffer[:2] == b'\x1f\x8b'
                raw_data = self._fallback_buffer
                self._fallback_buffer = b''
                if self._should_decode:
                    return super().decompress(raw_data, **kwargs)
                else:
                    logger.warning(
                        'Response with "content-encoding gzip" header does not appear to be gzip-encoded: "%s"',
                        self._url or '<unknown url>',
                    )
                    return raw_data
            else:
                return b''
        elif self._should_decode:
            return super().decompress(data, **kwargs)
        else:
            return data

    def flush(self) -> bytes:
        if self._should_decode or self._should_decode is None:
            buffered = b''
            if self._fallback_buffer:
                buffered = super().decompress(self._fallback_buffer, 1024)
            return buffered + super().flush()
        else:
            return self._fallback_buffer


class WaybackRequestsAdapter(requests.adapters.HTTPAdapter):
    """
    Requests HTTP adapter that can handle malformed response data from the
    Wayback Machine. This cleans up several situations where Wayback sometimes
    has malformed records of gzipped responses, and replays them poorly.
    """

    def build_response(
        self, req: requests.PreparedRequest, resp: urllib3.response.HTTPResponse
    ) -> requests.Response:
        if 'vcr.' in resp.__class__.__module__:
            return super().build_response(req, resp)

        # When you send `Accept-Encoding: gzip` on a request for a memento,
        # Wayback will faithfully gzip the response body. However, some records
        # are malformed such that the responds winds up including two
        # `content-encoding` headers, with the first one blank. This leads most
        # clients to not decompress the gzipped body. Cleaning up these headers
        # helps us get the right results.
        #
        # More info in this issue:
        # https://github.com/edgi-govdata-archiving/web-monitoring-processing/issues/309
        #
        # Example broken Wayback URL:
        # http://web.archive.org/web/20181023233237id_/http://cwcgom.aoml.noaa.gov/erddap/griddap/miamiacidification.graph
        if resp.headers.getlist('content-encoding') == ['', 'gzip']:
            resp.headers.discard('content-encoding')
            resp.headers.add('content-encoding', 'gzip')

        # Wayback has some other malformed records where the original response
        # was gzipped, the record includes a gzip header, but the body is saved
        # in decompressed form. In the `original` (or `id_`) playback mode,
        # this leads to response with a gzip header but a non-gzipped body.
        #
        # To handle this, we preset the decoder on responses with gzip headers
        # so that it uses our own custom decoder, which will try to Un-gzip the
        # body, and fall back no decoding if it looks like the body is not
        # actually gzipped.
        #
        # Requests doesn't give you a way to read without decoding (the
        # content-encoding/compression; you *can* read without decoding text),
        # and urllib3 doesn't give you a nice way to set the decoder. In pure
        # urllib3, you'd read without decoding, and run that through your own
        # decoder before doing anything with it. But requests doesn't have any
        # good hook to get in the middle, so we can either do this or swizzle
        # the urllib3 response object's `read()` method, which is ultimately
        # more complicated.
        #
        # Example broken Wayback URLs:
        # https://web.archive.org/web/20260805021405id_/https://www.census.gov/naics/
        # https://web.archive.org/web/20260806182416id_/https://www.ncei.noaa.gov/archive
        # https://web.archive.org/web/20260811174019id_/https://www.fda.gov/safety/recalls-market-withdrawals-safety-alerts
        if resp.headers.get('content-encoding', '').lower() == 'gzip':
            resp._decoder = MaybeGzipDecoder(url=resp.geturl())

        return super().build_response(req, resp)


class WaybackSession(_utils.DisableAfterCloseSession, requests.Session):
    """
    A custom session object that pools network connections and resources for
    requests to the Wayback Machine.

    Parameters
    ----------
    retries : int, default: 6
        The maximum number of retries for requests.
    backoff : int or float, default: 2
        Number of seconds from which to calculate how long to back off and wait
        when retrying requests. The first retry is always immediate, but
        subsequent retries increase by powers of 2:

            seconds = backoff * 2 ^ (retry number - 1)

        So if this was `4`, retries would happen after the following delays:
        0 seconds, 4 seconds, 8 seconds, 16 seconds, ...
    timeout : int or float or tuple of (int or float, int or float), default: 60
        A timeout to use for all requests.
        See the Requests docs for more:
        https://docs.python-requests.org/en/master/user/advanced/#timeouts
    user_agent : str, optional
        A custom user-agent string to use in all requests. Defaults to:
        `wayback/{version} (+https://github.com/edgi-govdata-archiving/wayback)`
    search_calls_per_second : wayback.RateLimit or int or float, default: 0.4
        The maximum number of calls per second made to the CDX search API.
        To disable the rate limit, set this to 0.

        To have multiple sessions share a rate limit (so requests made by one
        session count towards the limit of the other session), use a
        single :class:`wayback.RateLimit` instance and pass it to each
        ``WaybackSession`` instance. If you do not set a limit, the default
        limit is shared globally across all sessions.
    memento_calls_per_second : wayback.RateLimit or int or float, default: 8
        The maximum number of calls per second made to the memento API.
        To disable the rate limit, set this to 0.

        To have multiple sessions share a rate limit (so requests made by one
        session count towards the limit of the other session), use a
        single :class:`wayback.RateLimit` instance and pass it to each
        ``WaybackSession`` instance. If you do not set a limit, the default
        limit is shared globally across all sessions.
    timemap_calls_per_second : wayback.RateLimit or int or float, default: 0.4
        **This parameter is deprecated.** The service it set a rate limit for
        now shares its limits with the one covered by
        ``search_calls_per_second``. Set that parameter instead.
    """

    # It seems Wayback sometimes produces 500 errors for transient issues, so
    # they make sense to retry here. Usually not in other contexts, though.
    retryable_statuses = frozenset((413, 421, 500, 502, 503, 504, 599))

    retryable_errors = (ConnectTimeoutError, MaxRetryError, ReadTimeoutError, ProxyError, RetryError, Timeout)
    # Handleable errors *may* be retryable, but need additional logic beyond
    # just the error type. See `should_retry_error()`.
    handleable_errors = (ConnectionError,) + retryable_errors

    def __init__(
        self,
        retries=6,
        backoff=2,
        timeout=60,
        user_agent=None,
        search_calls_per_second=DEFAULT_CDX_RATE_LIMIT,
        memento_calls_per_second=DEFAULT_MEMENTO_RATE_LIMIT,
        timemap_calls_per_second=None,
    ):
        super().__init__()
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout
        self.headers = {
            'User-Agent': (
                user_agent or f'wayback/{__version__} (+https://github.com/edgi-govdata-archiving/wayback)'
            ),
            'Accept-Encoding': 'gzip, deflate',
        }
        search_calls_per_second = _utils.RateLimit.make_limit(search_calls_per_second)
        if timemap_calls_per_second is None:
            timemap_calls_per_second = search_calls_per_second
        else:
            warn(
                'The `timemap_calls_per_second` parameter of WaybackSession() '
                'will be removed in wayback v0.6.0. The service it handled '
                'now shares rate limiting with `search_calls_per_second`.',
                DeprecationWarning,
                stacklevel=2,
            )

        self.rate_limts = {
            '/web/timemap': timemap_calls_per_second,
            '/cdx': search_calls_per_second,
            # The memento limit is actually a generic Wayback limit.
            '/': _utils.RateLimit.make_limit(memento_calls_per_second),
        }
        # NOTE: the nice way to accomplish retry/backoff is with a urllib3:
        #     adapter = requests.adapters.HTTPAdapter(
        #         max_retries=Retry(total=5, backoff_factor=2,
        #                           status_forcelist=(503, 504)))
        #     self.mount('http://', adapter)
        # But Wayback mementos can have errors, which complicates things. See:
        # https://github.com/urllib3/urllib3/issues/1445#issuecomment-422950868
        #
        # Also note that, if we are ever able to switch to that, we may need to
        # get more fancy with log filtering, since we *expect* lots of retries
        # with Wayback's APIs, but urllib3 logs a warning on every retry:
        # https://github.com/urllib3/urllib3/blob/5b047b645f5f93900d5e2fc31230848c25eb1f5f/src/urllib3/connectionpool.py#L730-L737
        self.reset()

    # Customize the built-in `send()` with retryability and rate limiting.
    def send(self, request: requests.PreparedRequest, **kwargs):
        start_time = time.time()
        maximum = self.retries
        retries = 0

        url = urlparse(request.url)
        for path, limit in self.rate_limts.items():
            if url.path.startswith(path):
                rate_limit = limit
                break
        else:
            rate_limit = DEFAULT_MEMENTO_RATE_LIMIT

        while True:
            retry_delay = 0
            try:
                logger.debug('sending HTTP request %s "%s", %s', request.method, request.url, kwargs)
                rate_limit.wait()
                response = super().send(request, **kwargs)
                retry_delay = self.get_retry_delay(retries, response)

                if is_memento_response(response):
                    # Mementos are necessarily successful responses, so just
                    # return them without any other checks.
                    return response
                elif retries >= maximum or not self.should_retry(response):
                    if response.status_code == 429:
                        read_and_close(response)
                        raise RateLimitError(response, retry_delay)
                    return response
                else:
                    logger.debug('Received error response (status: %s), will retry', response.status_code)
                    read_and_close(response)
            except WaybackSession.handleable_errors as error:
                response = getattr(error, 'response', None)
                if response is not None:
                    read_and_close(response)

                if retries >= maximum:
                    raise WaybackRetryError(retries, time.time() - start_time, error) from error
                elif self.should_retry_error(error):
                    retry_delay = self.get_retry_delay(retries, response)
                    logger.info('Caught exception during request, will retry: %s', error)
                else:
                    raise

            logger.debug('Will retry after sleeping for %s seconds...', retry_delay)
            time.sleep(retry_delay)
            retries += 1

    # Customize `request` in order to set a default timeout from the session.
    # We can't do this in `send` because `request` always passes a `timeout`
    # keyword to `send`. Inside `send`, we can't tell the difference between a
    # user explicitly requesting no timeout and not setting one at all.
    def request(self, method, url, **kwargs):
        """
        Perform an HTTP request using this session. For arguments and return
        values, see:
        https://requests.readthedocs.io/en/latest/api/#requests.Session.request

        If the ``timeout`` keyword argument is not set, it will default to the
        session's ``timeout`` attribute.
        """
        if 'timeout' not in kwargs:
            kwargs['timeout'] = self.timeout
        return super().request(method, url, **kwargs)

    def should_retry(self, response):
        return response.status_code in self.retryable_statuses

    def should_retry_error(self, error):
        if isinstance(error, WaybackSession.retryable_errors):
            return True
        elif isinstance(error, ConnectionError):
            # ConnectionErrors from requests actually wrap a whole family of
            # more detailed errors from urllib3 (which may wrap even
            # lower-level errors), so we need to look through the chain of
            # wrapped exceptions to determine whether the error is retryable.
            for wrapped in _utils.unwrap_exceptions(error):
                if isinstance(wrapped, (ConnectionResetError, NewConnectionError)):
                    # Note that `NewConnectionError` includes DNS errors, which
                    # are only sometimes worth retrying. But parsing those
                    # different urllib3 versions and system socket versions is
                    # complicated (Some BSD vs. Linux vs. Windows, etc. have
                    # different error constants and ways of categorizing
                    # address errors). For now, we just let them all retry.
                    # If/when we expand built-in support to more memento hosts,
                    # this might become more important.
                    return True

        return False

    def get_retry_delay(self, retries, response=None):
        delay = 0

        # As of 2023-11-27, the Wayback Machine does not set a `Retry-After`
        # header, so this parsing is just future-proofing.
        if response is not None:
            delay = _utils.parse_retry_after(response.headers.get('Retry-After')) or delay
            if response.status_code == 429 and delay == 0:
                delay = DEFAULT_RATE_LIMIT_DELAY

        # No default backoff on the first retry.
        if retries > 0:
            delay = max(self.backoff * 2 ** (retries - 1), delay)

        return delay

    def reset(self):
        "Reset any network connections the session is using."
        # Close really just closes all the adapters in `self.adapters`. We
        # could do that directly, but `self.adapters` is not documented/public,
        # so might be somewhat risky.
        self.close(disable=False)
        # Re-build the standard adapters. See:
        # https://github.com/kennethreitz/requests/blob/v2.22.0/requests/sessions.py#L415-L418
        self.mount('https://', WaybackRequestsAdapter())
        self.mount('http://', WaybackRequestsAdapter())


# TODO: add retry, backoff, cross_thread_backoff, and rate_limit options that
# create a custom instance of urllib3.utils.Retry
class WaybackClient(_utils.DepthCountedContext):
    """
    A client for retrieving data from the Internet Archive's Wayback Machine.

    You can use a WaybackClient as a context manager. When exiting, it will
    close the session it's using (if you've passed in a custom session, make
    sure not to use the context manager functionality unless you want to live
    dangerously).

    Parameters
    ----------
    session : WaybackSession, optional
    """

    def __init__(self, session=None):
        self.session = session or WaybackSession()

    def __exit_all__(self, type, value, traceback):
        self.close()

    def close(self):
        "Close the client's session."
        self.session.close()

    def search(
        self,
        url,
        *,
        match_type=None,
        limit=1000,
        offset=None,
        fast_latest=None,
        from_date=None,
        to_date=None,
        filter_field=None,
        collapse=None,
        resolve_revisits=True,
        skip_malformed_results=True,
        # Deprecated Parameters
        matchType=None,
        fastLatest=None,
        resolveRevisits=None,
    ):
        """
        Search archive.org's CDX API for all captures of a given URL. This
        returns an iterator of :class:`CdxRecord` objects. The `StopIteration`
        value is the total count of found captures.

        Results include captures with similar, but not exactly matching URLs.
        They are matched by a SURT-formatted, canonicalized URL that:

        * Does not differentiate between HTTP and HTTPS,
        * Is not case-sensitive, and
        * Treats ``www.`` and ``www*.`` subdomains the same as no subdomain at
          all.

        This will automatically page through all results for a given search. If
        you want fewer results, you can stop iterating early:

        .. code-block:: python

          from itertools import islice
          first10 = list(islice(client.search(...), 10))

        Parameters
        ----------
        url : str
            The URL to search for captures of.

            Special patterns in ``url`` imply a value for the ``match_type``
            parameter and match multiple URLs:

            * If the URL starts with `*.` (e.g. ``*.epa.gov``) OR
              ``match_type='domain'``, the search will include all URLs at the
              given domain and its subdomains.
            * If the URL ends with `/*` (e.g. ``https://epa.gov/*``) OR
              ``match_type='prefix'``, the search will include all URLs that
              start with the text up to the ``*``.
            * Otherwise, this returns matches just for the requeted URL.

        match_type : str, optional
            Determines how to interpret the ``url`` parameter. It must be one of
            the following:

            * ``exact`` (default) returns results matching the requested URL
              (see notes about SURT above; this is not an exact string match of
              the URL you pass in).
            * ``prefix`` returns results that start with the requested URL.
            * ``host`` returns results from all URLs at the host in the
              requested URL.
            * ``domain`` returns results from all URLs at the domain or any
              subdomain of the requested URL.

            The default value is calculated based on the format of ``url``.

        limit : int, default: 1000
            Maximum number of results per request to the API (not the maximum
            number of results this function yields).

            Negative values return the most recent N results.

            When querying for infrequently captured URLs or using
            ``filter_field`` values that skip a lot of results, it's possible to
            encounter timeouts because of the amount of data that servers need
            to load before reaching your ``limit``. If you are seeing frequent
            timeout (504 status code) errors, consider setting a lower
            ``limit``, or calling ``search`` multiple times with different,
            closer-together ``from_date`` and ``to_date`` values.

        offset : int, optional
            Skip the first N results.
        fast_latest : bool, optional
            Get faster results when using a negative value for ``limit``. It may
            return a variable number of results that doesn't match the value
            of ``limit``. For example,
            ``search('http://epa.gov', limit=-10, fast_latest=True)`` may return
            any number of results between 1 and 10.
        from_date : datetime or date, optional
            Only include captures after this date. Equivalent to the
            `from` argument in the CDX API. If it does not have a time zone, it
            is assumed to be in UTC.
        to_date : datetime or date, optional
            Only include captures before this date. Equivalent to the `to`
            argument in the CDX API. If it does not have a time zone, it is
            assumed to be in UTC.
        filter_field : str or list of str or tuple of str, optional
            A filter or list of filters for any field in the results. Equivalent
            to the ``filter`` argument in the CDX HTTP API. Format:
            ``[!]field:regex`` or ``~[!]field:substring``, e.g.
            ``'!statuscode:200'`` to select only captures with a non-2xx status
            code, or ``'~urlkey:feature'`` to select only captures where the
            SURT-formatted URL key has "feature" somewhere in it.

            To apply multiple filters, use a list or tuple of strings instead of
            a single string, e.g. ``['statuscode:200', 'urlkey:.*feature.*']``.

            Regexes are matched against the *entire* field value. For example,
            ``'statuscode:2'`` will never match, because all ``statuscode``
            values are three characters. Instead, to match all status codes with
            a "2" in them, use ``'statuscode:.*2.*'``. Add a ``!`` at before the
            field name to negate the match.

            Valid field names are: ``urlkey``, ``timestamp``, ``original``,
            ``mimetype``, ``statuscode``, ``digest``, ``length``.
        collapse : str, optional
            Collapse consecutive results that match on a given field. (format:
            `fieldname` or `fieldname:N` -- N is the number of chars to match.)
        resolve_revisits : bool, default: True
            Attempt to resolve ``warc/revisit`` records to their actual content
            type and response code. Not supported on all CDX servers.
        skip_malformed_results : bool, default: True
            If true, don't yield records that look like they have no actual
            memento associated with them. Some crawlers will erroneously
            attempt to capture bad URLs like
            ``http://mailto:someone@domain.com`` or
            ``http://data:image/jpeg;base64,AF34...`` and so on. This is a
            filter performed client side and is not a CDX API argument.

        Raises
        ------
        UnexpectedResponseFormat
            If the CDX response was not parseable.

        Yields
        ------
        version: CdxRecord
            A :class:`CdxRecord` encapsulating one capture or revisit

        References
        ----------
        * HTTP API Docs: https://github.com/internetarchive/wayback/tree/master/wayback-cdx-server
        * SURT formatting: http://crawler.archive.org/articles/user_manual/glossary.html#surt
        * SURT implementation: https://github.com/internetarchive/surt

        Notes
        -----
        Several CDX API parameters are not relevant or handled automatically
        by this function. This does not support: `output`, `fl`,
        `showDupeCount`, `showSkipCount`, `lastSkipTimestamp`, `showNumPages`,
        `showPagedIndex`.

        It also does not support `page` and `pageSize` for
        pagination because they work differently from the `resumeKey` method
        this uses, and results do not include recent captures when using them.
        """
        if matchType is not None:
            warn(
                'The `matchType` parameter for search() was renamed to '
                '`match_type`. Support for the old name will be removed in '
                'wayback v0.6.0; please update your code.',
                DeprecationWarning,
                stacklevel=2,
            )
            match_type = match_type or matchType
        if fastLatest is not None:
            warn(
                'The `fastLatest` parameter for search() was renamed to '
                '`fast_latest`. Support for the old name will be removed in '
                'wayback v0.6.0; please update your code.',
                DeprecationWarning,
                stacklevel=2,
            )
            fast_latest = fast_latest or fastLatest
        if resolveRevisits is not None:
            warn(
                'The `resolveRevisits` parameter for search() was renamed to '
                '`resolve_revisits`. Support for the old name will be removed '
                'in wayback v0.6.0; please update your code.',
                DeprecationWarning,
                stacklevel=2,
            )
            resolve_revisits = resolve_revisits or resolveRevisits

        # TODO: Check types (requires major update)
        query_args = {
            'url': url,
            'matchType': match_type,
            'limit': limit,
            'offset': offset,
            'from': from_date,
            'to': to_date,
            'filter': filter_field,
            'fastLatest': fast_latest,
            'collapse': collapse,
            'showResumeKey': True,
            'resolveRevisits': resolve_revisits,
        }

        query = {}
        for key, value in query_args.items():
            if value is not None:
                if isinstance(value, str):
                    query[key] = value
                elif isinstance(value, (list, tuple)):
                    query[key] = value
                elif isinstance(value, date):
                    query[key] = _utils.format_timestamp(value)
                else:
                    query[key] = str(value).lower()

        next_query = query
        count = 0
        previous_result = None
        while next_query:
            sent_query, next_query = next_query, None
            response = self.session.request('GET', CDX_SEARCH_URL, params=sent_query)
            try:
                # Read/cache the response and close straightaway. If we need
                # to raise for status, we want to pre-emptively close the
                # response so a user handling the error doesn't need to
                # worry about it. If we don't raise here, we still want to
                # close the connection so it doesn't leak when we move onto
                # the next of results or when this iterator ends.
                read_and_close(response)
                response.raise_for_status()
            except requests.exceptions.HTTPError as error:
                if 'AdministrativeAccessControlException' in response.text:
                    raise BlockedSiteError(query['url'])
                elif 'RobotAccessControlException' in response.text:
                    raise BlockedByRobotsError(query['url'])
                else:
                    raise WaybackException(str(error))

            lines = iter(response.content.splitlines())

            for line in lines:
                text = line.decode()

                # The resume key is delineated by a blank line.
                if text == '':
                    next_query = {**query, 'resumeKey': next(lines).decode()}
                    break
                elif text == previous_result:
                    # This result line is a repeat. Skip it.
                    continue
                else:
                    previous_result = text

                try:
                    # The CDX server returns 7 fields:
                    # urlkey, timestamp, original, mimetype, statuscode, digest, length
                    urlkey, raw_timestamp, original, mimetype, raw_status, digest, raw_length, *_ = text.split(' ')

                    statuscode = None if raw_status == '-' else int(raw_status)
                    length = None if raw_length == '-' else int(raw_length)
                    timestamp = _utils.parse_timestamp(raw_timestamp)
                except Exception as err:
                    if 'RobotAccessControlException' in text:
                        raise BlockedByRobotsError(query['url'])
                    raise UnexpectedResponseFormat(
                        f'Could not parse CDX output: "{text}" (query: {sent_query})'
                    ) from err

                original = REDUNDANT_HTTPS_PORT.sub(r'\1\2', REDUNDANT_HTTP_PORT.sub(r'\1\2', original))
                if skip_malformed_results and is_malformed_url(original):
                    continue

                # TODO: repeat captures have a status code of `-` and a mime type
                # of `warc/revisit`. These can only be resolved by requesting the
                # content and following redirects. Maybe nice to do so
                # automatically here.
                data = CdxRecord(
                    urlkey=urlkey,
                    timestamp=timestamp,
                    original=original,
                    mimetype=mimetype,
                    statuscode=statuscode,
                    digest=digest,
                    length=length,
                )
                count += 1
                yield data

        return count

    def get_memento(
        self,
        url,
        timestamp=None,
        mode=Mode.original,
        *,
        exact=True,
        exact_redirects=None,
        target_window=timedelta(hours=24),
        follow_redirects=True,
        # Deprecated Parameters
        datetime=None,
    ):
        """
        Fetch a memento (an archived HTTP response) from the Wayback Machine.

        Not all mementos can be successfully fetched (or “played back” in
        Wayback terms). In this case, ``get_memento`` can load the
        next-closest-in-time memento or it will raise
        :class:`wayback.exceptions.MementoPlaybackError` depending on the value
        of the ``exact`` and ``exact_redirects`` parameters (see more details
        below).

        Parameters
        ----------
        url : string or CdxRecord
            URL to retrieve a memento of. This can be any of:

            - A normal URL (e.g. ``http://www.noaa.gov/``). When using this
              form, you must also specify ``timestamp``.
            - A ``CdxRecord`` retrieved from
              :meth:`wayback.WaybackClient.search`.
            - A URL of the memento in Wayback, e.g.
              ``https://web.archive.org/web/20180816111911id_/http://www.noaa.gov/``

        timestamp : datetime.datetime or datetime.date or str, optional
            The time at which to retrieve a memento of ``url``. If ``url`` is
            a :class:`wayback.CdxRecord` or full memento URL, this parameter
            can be omitted.
        mode : wayback.Mode or str, default: wayback.Mode.original
            The playback mode of the memento. This determines whether the
            content of the returned memento is exactly as originally captured
            (the default) or modified in some way. See :class:`wayback.Mode`
            for a description of possible values.

            For more details, see:
            https://archive-access.sourceforge.net/projects/wayback/administrator_manual.html#Archival_URL_Replay_Mode

        exact : boolean, default: True
            If false and the requested memento either doesn't exist or can't be
            played back, this returns the closest-in-time memento to the
            requested one, so long as it is within ``target_window``. If there
            was no memento in the target window or if ``exact=True``, then this
            will raise :class:`wayback.exceptions.MementoPlaybackError`.
        exact_redirects : boolean, optional
            If false and the requested memento is a redirect whose *target*
            doesn't exist or can't be played back, this returns the
            closest-in-time memento to the intended target, so long as it is
            within ``target_window``. If unset, this will be the same as
            ``exact``.
        target_window : int or datetime.timedelta, default: 86400
            If the memento is of a redirect, allow up to this amount of time
            (in seconds if an integer) between the capture of the redirect
            and the capture of the redirect's target URL. This window also
            applies to the first memento if ``exact=False`` and the originally
            requested memento was not available.
            Defaults to 86,400 (24 hours).
        follow_redirects : boolean, default: True
            If true (the default), ``get_memento`` will follow historical
            redirects to return the content that a web browser would have
            ultimately displayed at the requested URL and time, rather than the
            memento of an HTTP redirect response (i.e. a 3xx status code).
            That is, if ``http://example.com/a`` redirected to
            ``http://example.com/b``, then this method returns the memento for
            ``/a`` when ``follow_redirects=False`` and the memento for ``/b``
            when ``follow_redirects=True``.

        Returns
        -------
        Memento
            A :class:`Memento` object with information about the archived HTTP
            response.
        """
        if datetime:
            warn(
                'The `datetime` parameter for get_memento() was renamed to '
                '`timestamp`. Support for the old name will be removed '
                'in wayback v0.6.0; please update your code.',
                DeprecationWarning,
                stacklevel=2,
            )
            timestamp = timestamp or datetime

        if isinstance(target_window, timedelta):
            target_window = target_window.total_seconds()

        if exact_redirects is None:
            exact_redirects = exact

        # Convert Mode enum values to strings rather than the other way around.
        # There is a very real possibility of other undocumented modes and we
        # don't want converting them via `Mode(str_value)` to raise an error
        # and make them impossible to use. Wayback folks have been unclear
        # about exactly what all the options are, and it sounds kind of like
        # this is an old and kind of messy part of the codebase, where things
        # may have been changed around a few times and the people who worked on
        # it are now off doing other things.
        if isinstance(mode, Mode):
            mode = mode.value
        elif not isinstance(mode, str):
            raise TypeError(f'`mode` must be a wayback.Mode or string (received {mode!r})')

        if isinstance(url, CdxRecord):
            original_date = url.timestamp
            original_url = url.original
        else:
            try:
                original_url, original_date, mode = _utils.memento_url_data(url)
            except ValueError:
                original_url = url
                if not timestamp:
                    raise TypeError('You must specify `timestamp` when using a normal URL for get_memento()')
                else:
                    original_date = _utils.ensure_utc_datetime(timestamp)

        original_date_wayback = _utils.format_timestamp(original_date)
        url = _utils.format_memento_url(url=original_url, timestamp=original_date_wayback, mode=mode)

        # Correctly following redirects is actually pretty complicated. In
        # the simplest case, a memento is a simple web page, and that's
        # no problem. However...
        #   1.  If the response was a >= 400 status, we have to determine
        #       whether that status is coming from the memento or from the
        #       the Wayback Machine itself.
        #   2.  If the response was a 3xx status (a redirect) we have to
        #       determine the same thing, but it's a little more complex...
        #       a) If the redirect *is* the memento, its target may be an
        #          actual memento (see #1) or it may be a redirect (#2).
        #          The targeted URL is frequently captured anywhere from
        #          the same second to a few hours later, so it is likely
        #          the target will result in case 2b (below).
        #       b) If there is no memento for the requested time, but there
        #          are mementos for the same URL at another time, Wayback
        #          *may* redirect to that memento.
        #          - If this was on the original request, that's *not* ok
        #            because it means we're getting a different memento
        #            than we asked for.
        #          - If the redirect came from a URL that was the target of
        #            of a memento redirect (2a), then this is expected.
        #            Before following the redirect, though, we first sanity
        #            check it to make sure the memento we are redirecting
        #            to actually came from nearby in time (sometimes
        #            Wayback will redirect to captures *months* away).
        history = []
        debug_history = []
        urls = set()
        previous_was_memento = False

        response = self.session.request('GET', url, allow_redirects=False)
        protocol_and_www = re.compile(r'^https?://(www\d?\.)?')
        memento = None
        while True:
            current_url, current_date, current_mode = _utils.memento_url_data(response.url)

            # In view mode, redirects need special handling.
            if current_mode == Mode.view.value:
                redirect_url = detect_view_mode_redirect(response, current_date)
                if redirect_url:
                    # Fix up response properties to be like other modes.
                    redirect = requests.Request('GET', redirect_url)
                    response._next = self.session.prepare_request(redirect)
                    response.headers['Memento-Datetime'] = current_date.strftime('%a, %d %b %Y %H:%M:%S %Z')

            is_memento = is_memento_response(response)

            # A memento URL will match possible captures based on its SURT
            # form, which means we might be getting back a memento captured
            # from a different URL than the one specified in the request.
            # If present, the `original` link will be the *captured* URL.
            if response.links and ('original' in response.links):
                current_url = response.links['original']['url']

            if is_memento:
                links = clean_memento_links(response.links, mode)
                memento = Memento(
                    url=current_url,
                    timestamp=current_date,
                    mode=current_mode,
                    memento_url=response.url,
                    status_code=response.status_code,
                    headers=Memento.parse_memento_headers(response.headers, response.url),
                    encoding=response.encoding,
                    raw=response,
                    raw_headers=response.headers,
                    links=links,
                    history=history,
                    debug_history=debug_history,
                )
                if not follow_redirects:
                    break
            else:
                memento = None
                # The exactness requirements for redirects from memento
                # playbacks and non-playbacks is different -- even with
                # strict matching, a memento that redirects to a non-
                # memento is normal and ok; the target of a redirect will
                # rarely have been captured at the same time as the
                # redirect itself. (See 2b)
                playable = False
                if response.next and (
                    (len(history) == 0 and not exact)
                    or (len(history) > 0 and (previous_was_memento or not exact_redirects))
                ):
                    target_url, target_date, _ = _utils.memento_url_data(response.next.url)
                    # A non-memento redirect is generally taking us to the
                    # closest-in-time capture of the same URL. Note that is
                    # NOT the next capture -- i.e. the one that would have
                    # been produced by an earlier memento redirect -- it's
                    # just the *closest* one. The first job here is to make
                    # sure it fits within our target window.
                    if abs(target_date - original_date).total_seconds() <= target_window:
                        # The redirect will point to the closest-in-time
                        # SURT URL, which will often not be an exact URL
                        # match. If we aren't looking for exact matches,
                        # then just assume wherever we're redirecting to is
                        # ok. Otherwise, try to sanity-check the URL.
                        if exact_redirects:
                            # FIXME: what should *really* happen here, if
                            # we want exactness, is a CDX search for the
                            # next-int-time capture of the exact URL we
                            # redirected to. I'm not totally sure how
                            # great that is (also it seems high overhead to
                            # do a search in the middle of this series of
                            # memento lookups), so just do a loose URL
                            # check for now.
                            current_nice_url = protocol_and_www.sub('', current_url).casefold()
                            target_nice_url = protocol_and_www.sub('', target_url).casefold()
                            playable = current_nice_url == target_nice_url
                        else:
                            playable = True

                if not playable:
                    read_and_close(response)
                    message = response.headers.get('X-Archive-Wayback-Runtime-Error', '')
                    if (
                        ('AdministrativeAccessControlException' in message)
                        or ('URL has been excluded' in response.text)
                    ):  # fmt: skip
                        raise BlockedSiteError(f'{url} is blocked from access')
                    elif (
                        ('RobotAccessControlException' in message)
                        or ('robots.txt' in response.text)
                    ):  # fmt: skip
                        raise BlockedByRobotsError(f'{url} is blocked by robots.txt')
                    elif message:
                        raise MementoPlaybackError(f'Memento at {url} could not be played: {message}')
                    elif response.ok:
                        # TODO: Raise more specific errors for the possible
                        # cases here. We *should* only arrive here when
                        # there's a redirect and:
                        # - `exact` is true.
                        # - `exact_redirects` is true and the redirect was
                        #   not exact.
                        # - The target URL is outside `target_window`.
                        raise MementoPlaybackError(f'Memento at {url} could not be played')
                    elif response.status_code == 404:
                        raise NoMementoError(f'The URL {url} has no mementos and was never archived')
                    else:
                        raise MementoPlaybackError(f'{response.status_code} error while loading memento at {url}')

            if response.next:
                previous_was_memento = is_memento
                read_and_close(response)

                # Wayback sometimes has circular memento redirects ¯\_(ツ)_/¯
                urls.add(response.url)
                if response.next.url in urls:
                    raise MementoPlaybackError(f'Memento at {url} is circular')

                # All requests are included in `debug_history`, but
                # `history` only shows redirects that were mementos.
                debug_history.append(response.url)
                if is_memento:
                    history.append(memento)
                response = self.session.send(response.next, allow_redirects=False)
            else:
                break

        return memento
