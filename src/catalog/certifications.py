"""Extract US content certifications from the verified course Movie API shape."""
import json
import os
import time
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit, urlunsplit
from urllib.request import Request, urlopen

US_RATINGS = ('G', 'PG', 'PG-13', 'R', 'NC-17')


def extract_us_certification(movie):
    """Most restrictive recognized US certificate; missing/unrated is unknown.

    Ignore empty release entries, not an explicit unrecognized US label. Such a
    label prevents returning G/PG/PG-13, while recognized R/NC-17 stays restrictive.
    Never infer a content certificate from adult=false, genres, or review scores.
    """
    dates = movie.get('release_dates')
    if dates is None:
        return None
    if not isinstance(dates, dict) or not isinstance(dates.get('results'), list):
        raise ValueError('Invalid release_dates metadata')
    recognized, unknown = set(), False
    for region in dates['results']:
        if not isinstance(region, dict):
            raise ValueError('Invalid release country metadata')
        if region.get('iso_3166_1') != 'US':
            continue
        releases = region.get('release_dates', [])
        if not isinstance(releases, list):
            raise ValueError('Invalid US releases')
        for release in releases:
            if not isinstance(release, dict):
                raise ValueError('Invalid US release metadata')
            value = release.get('certification')
            if value is None or value == '':
                continue
            if not isinstance(value, str):
                raise ValueError('Invalid certification label')
            value = value.strip().upper()
            value = {'PG13': 'PG-13', 'NC17': 'NC-17'}.get(value, value)
            if value in US_RATINGS:
                recognized.add(value)
            elif value:
                unknown = True
    rating = max(recognized, key=US_RATINGS.index) if recognized else None
    if unknown and rating not in ('R', 'NC-17'):
        return None
    return rating


def lookup_template():
    """Use an explicit movie URL or the verified course /movie/ route on the user API host."""
    explicit = os.getenv('MOVIE_LOOKUP_URL_TEMPLATE', '').strip()
    if explicit:
        template = explicit
    else:
        user = urlsplit(os.getenv('USER_LOOKUP_URL_TEMPLATE', ''))
        template = urlunsplit((user.scheme, user.netloc, '/movie/{movie_ids}', '', ''))
    parsed = urlsplit(template)
    if parsed.scheme not in ('http', 'https') or not parsed.netloc or '{movie_ids}' not in template:
        raise ValueError('Set MOVIE_LOOKUP_URL_TEMPLATE with {movie_ids}, or configure USER_LOOKUP_URL_TEMPLATE')
    return template


class LookupFailure(RuntimeError):
    def __init__(self, status=None):
        super().__init__('Movie metadata lookup failed')
        self.status = status


class MovieAPI:
    def __init__(self, template, *, token='', interval=1.0, timeout=10, opener=urlopen, sleeper=time.sleep):
        self.template, self.token = template, token
        self.interval, self.timeout = interval, timeout
        self.opener, self.sleep = opener, sleeper
        self.last_request = None

    def _request(self, ids):
        if self.last_request is not None:
            self.sleep(max(0, self.interval - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        # Encode each opaque ID, preserving '+' as an ID character, not a space.
        url = self.template.format(movie_ids=','.join(quote(i, safe='') for i in ids))
        headers = {'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = 'Bearer ' + self.token
        try:
            with self.opener(Request(url, headers=headers), timeout=self.timeout) as response:
                return json.load(response)
        except HTTPError as error:
            if len(ids) == 1:
                if error.code == 404:
                    return None
                if error.code == 400:
                    try:
                        missing = json.loads(error.read(4096)) == {'message': 'movie not found'}
                    except (ValueError, UnicodeDecodeError):
                        missing = False
                    if missing:
                        return None
            raise LookupFailure(error.code) from None

    def fetch(self, ids):
        """Bulk list/single object contract verified on the VM. Never match by position."""
        if not ids or len(ids) > 200 or len(set(ids)) != len(ids):
            raise ValueError('Request 1 to 200 distinct movie IDs')
        try:
            payload = self._request(ids)
        except LookupFailure as error:
            if len(ids) > 1 and error.status in (400, 404):
                result = {}
                for identifier in ids:
                    result.update(self.fetch([identifier]))
                return result
            raise
        if payload is None and len(ids) == 1:
            return {ids[0]: None}
        items = payload if isinstance(payload, list) else [payload]
        result = {}
        for item in items:
            if (not isinstance(item, dict) or item.get('id') not in ids
                    or item['id'] in result):
                raise ValueError('Movie API returned an unexpected or duplicate movie ID')
            result[item['id']] = item
        missing = set(ids) - result.keys()
        if len(ids) == 1 and missing:
            raise ValueError('Movie API omitted the requested movie')
        for identifier in sorted(missing):
            result.update(self.fetch([identifier]))
        return result
