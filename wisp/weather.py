"""Bounded Open-Meteo lookup. Every GET goes through the normal web_fetch tool."""
import json
import math
import re
from datetime import date
from urllib.parse import urlencode

GEOCODING_URL = 'https://geocoding-api.open-meteo.com/v1/search'
FORECAST_URL = 'https://api.open-meteo.com/v1/forecast'
FIELDS = ('weather_code', 'temperature_2m_max', 'temperature_2m_min', 'precipitation_probability_max')
CONDITIONS = {
    0: '晴', 1: '大部晴朗', 2: '局部多云', 3: '阴', 45: '雾', 48: '雾凇',
    51: '小毛毛雨', 53: '中毛毛雨', 55: '强毛毛雨', 56: '轻冻毛毛雨', 57: '强冻毛毛雨',
    61: '小雨', 63: '中雨', 65: '大雨', 66: '轻冻雨', 67: '强冻雨',
    71: '小雪', 73: '中雪', 75: '大雪', 77: '米雪', 80: '小阵雨', 81: '中阵雨',
    82: '强阵雨', 85: '小阵雪', 86: '强阵雪', 95: '雷暴', 96: '雷暴伴小冰雹',
    97: '强雷暴', 99: '雷暴伴大冰雹',
}


def validate(args):
    city, days = args.get('city'), args.get('days', 3)
    if not isinstance(city, str) or not 2 <= len(city.strip()) <= 120:
        return 'city must contain 2..120 characters'
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 7:
        return 'days must be a whole number from 1 to 7'
    return None


def _json_response(result):
    # The dispatcher already redacted secrets, scanned injection and attached the untrusted boundary.
    # Parse only the HTTP body, never its strings as instructions or destinations.
    if result.startswith(('ERROR:', 'DENIED:', 'PENDING:')):
        return None, result
    header = re.search(r'(?:^|\n)HTTP (\d{3}) [^\n]+\n', result)
    if not header or header[1] != '200':
        return None, 'ERROR: weather service did not return HTTP 200'
    body = result[header.end():]
    if result.startswith('<untrusted '):
        body = body.removesuffix('\n</untrusted>')
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        return None, 'ERROR: weather service returned invalid or truncated JSON'
    if not isinstance(data, dict) or data.get('error'):
        return None, 'ERROR: weather service returned an API error'
    return data, None


def _number(value, low, high):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and low <= value <= high)


async def lookup(ctx, args):
    if ctx.call_tool is None:
        return 'ERROR: weather requires the guarded tool dispatcher'
    city, days = args['city'].strip(), args.get('days', 3)
    async def get(url, params):
        return _json_response(await ctx.call_tool('web_fetch', {'url': url + '?' + urlencode(params)}))

    geo, error = await get(GEOCODING_URL, {'name': city, 'count': 1, 'language': 'zh', 'format': 'json'})
    if error:
        return error
    hits = geo.get('results')
    if not hits:
        return 'ERROR: no matching location; use a city plus country or region'
    if not isinstance(hits, list) or not isinstance(hits[0], dict):
        return 'ERROR: invalid weather location response'
    place = hits[0]
    lat, lon = place.get('latitude'), place.get('longitude')
    if not _number(lat, -90, 90) or not _number(lon, -180, 180):
        return 'ERROR: invalid weather coordinates'
    forecast, error = await get(FORECAST_URL, {'latitude': lat, 'longitude': lon, 'daily': ','.join(FIELDS),
                                            'forecast_days': days, 'timezone': 'auto', 'temperature_unit': 'celsius'})
    if error:
        return error
    daily, units = forecast.get('daily'), forecast.get('daily_units')
    if not isinstance(daily, dict) or not isinstance(units, dict):
        return 'ERROR: weather response is missing daily data or units'
    times = daily.get('time')
    if (not isinstance(times, list) or len(times) != days or
            any(not isinstance(daily.get(key), list) or len(daily[key]) != days for key in FIELDS)):
        return 'ERROR: weather response has incomplete daily data'
    if (units.get('temperature_2m_max') != '°C' or units.get('temperature_2m_min') != '°C'
            or units.get('precipitation_probability_max') != '%'):
        return 'ERROR: weather response has unexpected units'
    rows = []
    for i, day in enumerate(times):
        try:
            date.fromisoformat(day)
        except (TypeError, ValueError):
            return 'ERROR: weather response has an invalid date'
        code, high, low, rain = (daily[key][i] for key in FIELDS)
        if (any(v is not None and not _number(v, -150, 100) for v in (high, low))
                or (rain is not None and not _number(rain, 0, 100))
                or (code is not None and (isinstance(code, bool) or not isinstance(code, int)))
                or (high is not None and low is not None and high < low)):
            return 'ERROR: weather response has invalid daily values'
        rows.append({'date': day, 'weather_code': code, 'condition_zh': CONDITIONS.get(code, '未知'),
                     'temperature_max_c': high, 'temperature_min_c': low, 'precipitation_probability_percent': rain})
    if times != sorted(set(times)):
        return 'ERROR: weather response dates are repeated or out of order'
    return json.dumps({'source': 'Open-Meteo', 'requested_city': city,
                       'location': {k: place.get(k) for k in ('name', 'admin1', 'country', 'latitude', 'longitude')},
                       'timezone': forecast.get('timezone'), 'date_basis': 'location local dates, starting today',
                       'daily': rows}, ensure_ascii=False)
