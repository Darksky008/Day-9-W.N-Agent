#!/usr/bin/env python3
"""
Weather & News Agent: Open-Meteo + Currents API -> Gmail (Python 3.8+, stdlib only).

SETUP (once)
  1. Turn on 2-Step Verification in your Google Account and create an App Password:
     https://myaccount.google.com/apppasswords
  2. For local runs, fill in the `.env` file next to this script (or configure
     GitHub Actions Secrets for automated workflow runs):
       GMAIL_ADDRESS=sender@gmail.com
       GMAIL_APP_PASSWORD=your16charpassword
       RECEIVER_EMAIL=receiver@example.com
       LATITUDE=11.0168
       LONGITUDE=76.9558
       CURRENTS_API_KEY=your_currents_api_key

USAGE
  python weather_agent.py
"""

import html
import json
import logging
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path

WEATHER_API_URL = "https://api.open-meteo.com/v1/forecast"
CURRENTS_API_URL = "https://api.currentsapi.services/v1/latest-news"
ENV_PATH = Path(__file__).resolve().with_name(".env")
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
logger = logging.getLogger("weather_agent")

WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Drizzle",
    55: "Heavy drizzle", 56: "Freezing drizzle", 57: "Heavy freezing drizzle",
    61: "Light rain", 63: "Rain", 65: "Heavy rain", 66: "Freezing rain",
    67: "Heavy freezing rain", 71: "Light snow", 73: "Snow", 75: "Heavy snow",
    77: "Snow grains", 80: "Light showers", 81: "Showers", 82: "Violent showers",
    85: "Snow showers", 86: "Heavy snow showers", 95: "Thunderstorm",
    96: "Thunderstorm with hail", 99: "Severe thunderstorm with hail",
}

HEADERS = ["Date", "Condition", "Min °C", "Max °C", "Rain %"]
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def load_env_file(path):
    """Parse KEY=VALUE pairs from a .env file without external dependencies."""
    values = {}
    if not path.is_file():
        return values

    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
            val = val[1:-1]
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        if key:
            values[key] = val
    return values


def validate_email(address):
    """Validate a single email address and return its stripped form."""
    cleaned = address.strip()
    if not EMAIL_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid email address: '{cleaned}'")
    return cleaned


def parse_recipients(raw):
    """Parse and validate a comma-separated list of receiver email addresses."""
    seen = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        addr = validate_email(item)
        if addr.lower() not in {x.lower() for x in seen}:
            seen.append(addr)
    if not seen:
        raise ValueError("At least one receiver email address is required.")
    return seen


def check_coords(lat, lon):
    """Validate and return (latitude, longitude) floats."""
    lat, lon = float(lat), float(lon)
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Latitude must be -90 to 90 and longitude -180 to 180.")
    return lat, lon


def configure_logging():
    """Configure UTF-8 safe structured UTC logging for local and CI runs."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    handler = logging.StreamHandler(sys.stdout)
    formatter = logging.Formatter(
        fmt="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%SZ",
    )
    formatter.converter = time.gmtime
    handler.setFormatter(formatter)

    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def load_config():
    """Load and validate configuration from environment variables or the local .env file."""
    has_env_file = ENV_PATH.is_file()
    file_env = load_env_file(ENV_PATH) if has_env_file else {}

    def require_setting(key):
        val = (os.getenv(key) or file_env.get(key) or "").strip()
        if not val:
            source_hint = (
                f"{ENV_PATH} or environment variables"
                if has_env_file
                else f"GitHub Actions Secrets / environment variables or {ENV_PATH}"
            )
            raise ValueError(f"Missing required setting {key}. Configure it in {source_hint}.")
        return val

    sender = validate_email(require_setting("GMAIL_ADDRESS"))
    password = "".join(require_setting("GMAIL_APP_PASSWORD").split())
    if not password:
        raise ValueError("GMAIL_APP_PASSWORD cannot be empty.")

    recipients = parse_recipients(require_setting("RECEIVER_EMAIL"))
    lat, lon = check_coords(
        require_setting("LATITUDE"),
        require_setting("LONGITUDE"),
    )
    currents_api_key = require_setting("CURRENTS_API_KEY")

    return {
        "sender": sender,
        "password": password,
        "recipients": recipients,
        "lat": lat,
        "lon": lon,
        "currents_api_key": currents_api_key,
    }


def _extract_http_error_detail(body):
    """Extract a concise error message from an HTTP JSON error body when available."""
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict):
            if parsed.get("errors"):
                return "; ".join(map(str, parsed["errors"]))
            if parsed.get("message") or parsed.get("msg"):
                return str(parsed.get("message") or parsed.get("msg"))
    except json.JSONDecodeError:
        pass
    return body


def _fetch_json(url, headers=None, timeout=20, retries=2):
    """Fetch JSON from url with transient retry/backoff and readable error reporting."""
    req_headers = {"User-Agent": "WeatherNewsAgent/1.0"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers)
    host = urllib.parse.urlsplit(url).netloc

    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", errors="replace")
            if err.code in RETRYABLE_HTTP_CODES and attempt < retries:
                delay = 1.5 * (attempt + 1)
                logger.warning("HTTP %s from %s; retrying in %.1fs...", err.code, host, delay)
                time.sleep(delay)
                continue
            detail = _extract_http_error_detail(body)
            raise RuntimeError(f"HTTP {err.code} from {host}: {detail}") from err
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as err:
            if attempt < retries:
                delay = 1.5 * (attempt + 1)
                logger.warning("Request to %s failed (%s); retrying in %.1fs...", host, err, delay)
                time.sleep(delay)
                continue
            raise RuntimeError(f"Request to {host} failed: {err}") from err


# ---------- Tool 1: get weather ----------
def fetch_weather(lat, lon):
    """Fetch current weather and 5-day daily forecast from Open-Meteo."""
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,apparent_temperature,relative_humidity_2m,"
                   "precipitation,weather_code,wind_speed_10m",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,"
                 "precipitation_probability_max,uv_index_max,sunrise,sunset",
        "timezone": "auto",
        "forecast_days": 5,
    }
    url = f"{WEATHER_API_URL}?{urllib.parse.urlencode(params)}"
    data = _fetch_json(url)
    if not isinstance(data, dict) or data.get("error"):
        reason = data.get("reason", "Invalid weather response") if isinstance(data, dict) else "Invalid weather response"
        raise RuntimeError(f"Open-Meteo error: {reason}")
    for key in ("current", "daily"):
        if key not in data:
            raise RuntimeError(f"Open-Meteo response missing '{key}' data.")
    return data


# ---------- Tool 2: get news (Currents API) ----------
def _fetch_currents_feed(api_key, category=None, country=None, page_size=10):
    """Fetch latest news from Currents API with optional category and country filters."""
    params = {
        "language": "en",
        "page_size": page_size,
    }
    if category:
        params["category"] = category
    if country:
        params["country"] = country
    url = f"{CURRENTS_API_URL}?{urllib.parse.urlencode(params)}"
    headers = {"Authorization": f"Bearer {api_key}"}
    data = _fetch_json(url, headers=headers)
    if not isinstance(data, dict) or data.get("status") != "ok":
        detail = (
            data.get("message") or data.get("msg") or data.get("status")
            if isinstance(data, dict)
            else "Invalid news response"
        )
        raise RuntimeError(f"Currents API error: {detail or 'Unknown error'}")
    news = data.get("news", [])
    if not isinstance(news, list):
        raise RuntimeError("Currents API response field 'news' is not a list.")
    return news


def _select_unique_articles(articles, seen, count=2):
    """Pick up to `count` unique articles not already present in `seen`."""
    selected = []
    for article in articles:
        title_key = (article.get("title") or "").strip().lower()
        url_key = (article.get("url") or "").strip().lower()
        if not title_key:
            continue
        if title_key in seen or (url_key and url_key in seen):
            continue
        seen.add(title_key)
        if url_key:
            seen.add(url_key)
        selected.append(article)
        if len(selected) == count:
            break
    return selected


def fetch_news(api_key):
    """Fetch top 2 International news and top 2 Indian news from Currents API."""
    raw_international = _fetch_currents_feed(api_key, category="world", page_size=10)
    raw_indian = _fetch_currents_feed(api_key, country="IN", page_size=10)

    seen = set()
    international = _select_unique_articles(raw_international, seen, count=2)
    indian = _select_unique_articles(raw_indian, seen, count=2)
    return {"international": international, "indian": indian}


def forecast_rows(data):
    """Build 5-day forecast rows from Open-Meteo daily payload."""
    d = data["daily"]
    rows = []
    for i, date in enumerate(d["time"]):
        rain = d["precipitation_probability_max"][i]
        rows.append([
            date,
            WEATHER_CODES.get(d["weather_code"][i], "Unknown"),
            d["temperature_2m_min"][i],
            d["temperature_2m_max"][i],
            "N/A" if rain is None else rain,
        ])
    return rows


def _format_published_at(raw_ts):
    """Format an API timestamp string into a compact readable UTC label."""
    text = (raw_ts or "").strip()
    if not text:
        return ""
    for fmt in ("%Y-%m-%d %H:%M:%S %z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S%z"):
        try:
            dt = datetime.strptime(text, fmt)
            if dt.tzinfo is not None:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            continue
    return text


def _safe_http_url(raw_url):
    """Allow only http/https links in HTML href attributes."""
    url = (raw_url or "").strip()
    parsed = urllib.parse.urlsplit(url)
    return url if parsed.scheme in ("http", "https") else ""


def _article_source(article):
    """Return a clean publisher/source label from article metadata or URL."""
    source = article.get("source")
    source_name = (source.get("name") or "").strip() if isinstance(source, dict) else ""
    if source_name:
        return source_name
    hostname = urllib.parse.urlsplit((article.get("url") or "").strip()).hostname or ""
    if hostname.startswith("www."):
        hostname = hostname[4:]
    if hostname:
        return hostname
    author = (article.get("author") or "").strip()
    if author and author.lower() != "none":
        return author
    return "Unknown source"


def _extract_article_fields(article):
    """Normalize headline, source, timestamp, summary, and URL from an article."""
    return {
        "title": " ".join((article.get("title") or "").split()) or "Untitled",
        "source_name": _article_source(article),
        "published": _format_published_at(article.get("published") or article.get("publishedAt") or ""),
        "description": " ".join((article.get("description") or "").split()),
        "url": (article.get("url") or "").strip(),
    }


def _format_news_text(heading, articles):
    """Render a news section as plain text lines."""
    lines = ["", f"{heading}:"]
    if not articles:
        lines.append("  No articles available.")
        return lines
    for idx, article in enumerate(articles, start=1):
        fields = _extract_article_fields(article)
        meta = f"{fields['source_name']} | {fields['published']}" if fields["published"] else fields["source_name"]

        lines.append(f"{idx}. {fields['title']}")
        lines.append(f"   Source: {meta}")
        if fields["description"]:
            lines.append(f"   {fields['description']}")
        if fields["url"]:
            lines.append(f"   Link: {fields['url']}")
    return lines


def _format_news_html(heading, articles):
    """Render a news section as clean HTML."""
    if not articles:
        return f"<h3>{html.escape(heading)}</h3><p>No articles available.</p>"

    items = []
    for article in articles:
        fields = _extract_article_fields(article)
        title = html.escape(fields["title"])
        source_name = html.escape(fields["source_name"])
        published = html.escape(fields["published"])
        description = html.escape(fields["description"])
        safe_url = _safe_http_url(fields["url"])

        # Wrap the source domain in an explicit article link so mail clients don't auto-link to the site homepage.
        source_html = (
            f'<a href="{html.escape(safe_url)}" style="color:#1a56db;text-decoration:underline">'
            f"{source_name}</a>"
            if safe_url
            else source_name
        )
        meta = f"{source_html} &middot; {published}" if published else source_html

        headline_html = (
            f'<a href="{html.escape(safe_url)}" style="color:#1a365d;text-decoration:none">'
            f"<strong>{title}</strong></a>"
            if safe_url
            else f"<strong>{title}</strong>"
        )
        desc_html = f'<p style="margin:6px 0 0;color:#333;font-size:14px">{description}</p>' if description else ""
        items.append(
            f'<li style="margin-bottom:14px">'
            f"{headline_html}"
            f'<div style="color:#666;font-size:12px;margin-top:3px">{meta}</div>'
            f"{desc_html}"
            f"</li>"
        )

    return (
        f"<h3>{html.escape(heading)}</h3>"
        f'<ol style="padding-left:20px;margin:8px 0">{"".join(items)}</ol>'
    )


# ---------- Tool 3: compose the email ----------
def build_email(weather_data, news_data, lat, lon, sender, recipients):
    """Build plain-text + HTML email containing weather details, 5-day forecast, and top news."""
    now = weather_data["current"]
    day = weather_data["daily"]
    condition = WEATHER_CODES.get(now["weather_code"], "Unknown")
    rows = forecast_rows(weather_data)

    rain_prob = (day.get("precipitation_probability_max") or [None])[0]
    uv_max = (day.get("uv_index_max") or [None])[0]

    details = [
        ("Condition", condition),
        ("Temperature", f"{now['temperature_2m']} °C"),
        ("Feels like", f"{now['apparent_temperature']} °C"),
        ("Humidity", f"{now['relative_humidity_2m']} %"),
        ("Wind", f"{now['wind_speed_10m']} km/h"),
        ("Precipitation", f"{now['precipitation']} mm"),
        ("Rain chance (today)", "N/A" if rain_prob is None else f"{rain_prob} %"),
        ("Max UV index", "N/A" if uv_max is None else f"{uv_max}"),
        ("Sunrise", day["sunrise"][0].split("T")[1]),
        ("Sunset", day["sunset"][0].split("T")[1]),
    ]
    local_time = now["time"].replace("T", " ")

    msg = EmailMessage()
    msg["From"] = f"Weather & News Agent <{sender}>"
    msg["To"] = ", ".join(recipients)
    msg["Subject"] = f"Weather & News Report: {condition}, {now['temperature_2m']} °C ({lat}, {lon})"

    text = [f"Weather at {lat}, {lon} (local time {local_time})", ""]
    text += [f"{k}: {v}" for k, v in details]
    text += ["", "5-day forecast:", " | ".join(HEADERS)]
    text += [" | ".join(map(str, r)) for r in rows]
    text += _format_news_text("Top 2 International News", news_data.get("international", []))
    text += _format_news_text("Top 2 Indian News", news_data.get("indian", []))
    msg.set_content("\n".join(text))

    def table(table_rows):
        cell = 'style="border:1px solid #ccc;padding:6px 10px"'
        return '<table style="border-collapse:collapse">' + "".join(
            "<tr>" + "".join(f"<td {cell}>{html.escape(str(c))}</td>" for c in r) + "</tr>"
            for r in table_rows
        ) + "</table>"

    map_link = f"https://www.google.com/maps?q={lat},{lon}"
    intl_html = _format_news_html("Top 2 International News", news_data.get("international", []))
    india_html = _format_news_html("Top 2 Indian News", news_data.get("indian", []))

    msg.add_alternative(f"""\
<html><body style="font-family:Arial,sans-serif;line-height:1.45;color:#222">
<h2>Weather Report</h2>
<p><a href="{map_link}">{lat}, {lon}</a> &middot; local time {html.escape(local_time)}</p>
{table(details)}
<h3>5-Day Forecast</h3>
{table([HEADERS] + rows)}
<hr style="border:none;border-top:1px solid #ddd;margin:20px 0">
<h2>News Highlights</h2>
{intl_html}
{india_html}
<p style="color:#777;font-size:12px">Weather: Open-Meteo.com &middot; News: Currents API</p>
</body></html>""", subtype="html")
    return msg


# ---------- Tool 4: send through Gmail ----------
def send_email(msg, sender, password, recipients=None):
    """Send an EmailMessage through Gmail SMTP over SSL."""
    context = ssl.create_default_context()
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=30) as smtp:
        smtp.login(sender, password)
        smtp.send_message(msg, from_addr=sender, to_addrs=recipients)


def run_agent(config):
    """Fetch weather and news, compose the report, and email it once."""
    lat, lon = config["lat"], config["lon"]
    logger.info("Fetching weather for %.4f, %.4f ...", lat, lon)
    weather_data = fetch_weather(lat, lon)
    now = weather_data["current"]
    condition = WEATHER_CODES.get(now["weather_code"], "Unknown")
    logger.info("Current weather: %s, %s °C", condition, now["temperature_2m"])

    logger.info("Fetching top 2 International and top 2 Indian news ...")
    news_data = fetch_news(config["currents_api_key"])
    logger.info(
        "Fetched %d international and %d Indian news articles.",
        len(news_data["international"]),
        len(news_data["indian"]),
    )

    msg = build_email(
        weather_data,
        news_data,
        lat,
        lon,
        config["sender"],
        config["recipients"],
    )
    logger.info("Sending report email via Gmail SMTP ...")
    send_email(msg, config["sender"], config["password"], config["recipients"])
    logger.info("Report sent from %s to %d recipient(s).", config["sender"], len(config["recipients"]))


def main():
    configure_logging()
    try:
        config = load_config()
        run_agent(config)
    except smtplib.SMTPAuthenticationError as error:
        logger.error(
            "Gmail authentication failed: %s. Verify GMAIL_ADDRESS and GMAIL_APP_PASSWORD.",
            error,
        )
        sys.exit(1)
    except (smtplib.SMTPException, OSError, RuntimeError, ValueError, KeyError) as error:
        logger.error("%s", error)
        sys.exit(1)
    except Exception:
        logger.exception("Unexpected error during agent execution.")
        sys.exit(1)


if __name__ == "__main__":
    main()
