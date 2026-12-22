import html
import itertools
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

MCP_URL = "https://mcp-server.pr-cy.ru/mcp/"
TOP = 5
MIN_CLICKS = 10
SOURCES = {"Google": "Gsc", "Яндекс": "Webmaster"}


class PrCy:
    def __init__(self, api_key):
        self.headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        self.ids = itertools.count(1)
        self._send("initialize", {
            "protocolVersion": "2025-03-26",
            "capabilities": {},
            "clientInfo": {"name": "seo-weekly-report", "version": "1.0"},
        })
        self._send("notifications/initialized", notification=True)

    def _send(self, method, params=None, notification=False):
        body = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            body["params"] = params
        if not notification:
            body["id"] = next(self.ids)
        request = urllib.request.Request(MCP_URL, json.dumps(body).encode(), self.headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    self.headers["Mcp-Session-Id"] = session
                text = response.read().decode()
        except urllib.error.HTTPError as error:
            if error.code == 401:
                sys.exit("PR-CY не принял ключ: проверьте PR_CY_API_KEY")
            raise
        if notification:
            return None
        lines = [line[5:] for line in text.splitlines() if line.startswith("data:")] or [text]
        for line in lines:
            message = json.loads(line)
            if message.get("id") == body["id"]:
                if "error" in message:
                    sys.exit(f"Ошибка MCP: {message['error'].get('message')}")
                return message["result"]
        sys.exit(f"MCP не ответил на {method}")

    def call(self, tool, **arguments):
        result = self._send("tools/call", {"name": tool, "arguments": arguments})
        texts = [item["text"] for item in result.get("content", []) if item["type"] == "text"]
        if result.get("isError"):
            if tool == "get_user_project_by_domain" and "404" in " ".join(texts):
                sys.exit(f"В вашем аккаунте PR-CY нет проекта {arguments['domain']}")
            sys.exit(f"{tool}: {' '.join(texts)}")
        return [json.loads(text) for text in texts]


def number(value):
    return f"{value:,.0f}".replace(",", " ")


def change(now, before):
    if not before:
        return ""
    percent = round((now - before) / before * 100)
    if percent == 0:
        return " (без изменений)"
    return f" ({'▲' if percent > 0 else '▼'} {abs(percent)} %)"


def last_full_day(days, sources):
    for day in reversed(days):
        if all(day.get(f"sum{key}Impressions") for key in sources.values()):
            return date.fromisoformat(day["period"])
    return None


def totals(days, start, end, metric):
    return sum(day.get(metric) or 0 for day in days if str(start) <= day["period"] <= str(end))


def movers(client, tool, period, field, project_id, growth):
    rows = client.call(tool, project_id=project_id, limit=50, sort="-diffClicks" if growth else "diffClicks", **period)
    result = []
    for row in rows:
        now, before = row.get("clicks") or 0, row.get("prevClicks") or 0
        if (now > before) == growth and now != before and max(now, before) >= MIN_CLICKS:
            result.append((row[field], now, before))
    return result[:TOP]


def block(title, rows, link=False):
    if not rows:
        return []
    lines = ["", f"<b>{title}</b>"]
    for name, now, before in rows:
        label = html.escape(name)
        if link:
            path = urllib.parse.unquote(urllib.parse.urlsplit(name).path) or "/"
            label = f'<a href="{html.escape(name)}">{html.escape(path[:60])}</a>'
        lines.append(f"{label}: {number(before)} → {number(now)}")
    return lines


def build_report(client, domain):
    project = client.call("get_user_project_by_domain", domain=domain)[0]
    project_id = project["id"]
    sources = {
        name: key for name, key in SOURCES.items()
        if project["gsc_connected" if key == "Gsc" else "webmaster_connected"]
    }
    if not sources:
        sys.exit("Подключите к проекту в PR-CY Search Console или Яндекс Вебмастер")

    today = date.today()
    days = client.call(
        "get_pages_summary_by_dates",
        project_id=project_id,
        date_from=str(today - timedelta(28)),
        date_to=str(today - timedelta(3)),
    )
    days.sort(key=lambda day: day["period"])
    end = last_full_day(days, sources)
    if end is None:
        sys.exit("За последний месяц нет данных из поиска: проверьте доступы в проекте")
    start, prev_end = end - timedelta(6), end - timedelta(7)
    prev_start = prev_end - timedelta(6)

    lines = [f"<b>{html.escape(domain)}</b>, {start:%d.%m}–{end:%d.%m} к прошлой неделе", ""]
    for name, key in sources.items():
        clicks = [totals(days, *span, f"sum{key}Clicks") for span in ((start, end), (prev_start, prev_end))]
        shows = [totals(days, *span, f"sum{key}Impressions") for span in ((start, end), (prev_start, prev_end))]
        lines.append(f"{name}: {number(clicks[0])} кликов{change(*clicks)}, {number(shows[0])} показов{change(*shows)}")

    period = {
        "date_from": str(start),
        "date_to": str(end),
        "prev_date_from": str(prev_start),
        "prev_date_to": str(prev_end),
    }
    pages, keywords = "get_pages_summary", "get_keywords_pages_summary"
    lines += block("Просели страницы", movers(client, pages, period, "url", project_id, False), link=True)
    lines += block("Выросли страницы", movers(client, pages, period, "url", project_id, True), link=True)
    lines += block("Просели запросы", movers(client, keywords, period, "keyword", project_id, False))
    lines += block("Выросли запросы", movers(client, keywords, period, "keyword", project_id, True))

    events = client.call("get_project_events", domain=domain, date_from=str(today - timedelta(7)), limit=100)[0]["events"]
    problems = list(dict.fromkeys(event["text"] for event in events if event["status"] in ("fail", "warning")))
    if problems:
        lines += ["", "<b>Проверьте на сайте</b>"] + [f"• {html.escape(text)}" for text in problems[:TOP]]
    return "\n".join(lines)


def send_to_telegram(text, token, chat_id):
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=30).close()
    except urllib.error.HTTPError as error:
        sys.exit(f"Telegram не принял сообщение: {json.load(error).get('description')}")


def main():
    api_key, domain = os.environ.get("PR_CY_API_KEY"), os.environ.get("DOMAIN")
    if not api_key or not domain:
        sys.exit("Задайте переменные PR_CY_API_KEY и DOMAIN")
    report = build_report(PrCy(api_key), domain)
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat_id:
        send_to_telegram(report, token, chat_id)
        print("Отчёт отправлен в Telegram")
    elif os.environ.get("GITHUB_ACTIONS"):
        sys.exit("Добавьте секреты TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID")
    else:
        print(report)


if __name__ == "__main__":
    main()
