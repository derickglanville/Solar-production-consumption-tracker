"""Add daylight duration to existing Pages grid snapshots when source CSV is absent."""

from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from solar_tracker.routes import yorktown_daylight_minutes  # noqa: E402

PAGES = ("index.html", "nyseg-usage-file-daily.html", "nyseg-usage-file.html")
ROW = re.compile(r'<tr class="nyseg-file-row\b.*?</tr>', re.DOTALL)
CELL = re.compile(r'<td\b[^>]*>.*?</td>', re.DOTALL)
HEADER = re.compile(r'<th\b[^>]*title="Sun elevation above the horizon.*?</th>', re.DOTALL)


def update(path):
    html = path.read_text(encoding="utf-8")
    if 'Daylight (h:m)' in html:
        return
    header = HEADER.search(html)
    if not header:
        raise RuntimeError(f"Sun height header missing in {path}")
    html = html[:header.end()] + (
        '<th class="text-end" title="Time from sunrise to sunset in Yorktown Heights, including atmospheric refraction.">'
        'Daylight (h:m)</th>'
    ) + html[header.end():]
    count = 0

    def add_cell(match):
        nonlocal count
        row = match.group()
        cells = list(CELL.finditer(row))
        date_match = re.match(r'<td[^>]*>(\d{4}-\d{2}-\d{2})', cells[0].group())
        if not date_match:
            raise RuntimeError(f"Missing row date in {path}")
        sun_index = 6 if path.name == "nyseg-usage-file.html" else 4
        minutes = yorktown_daylight_minutes(date_match.group(1))
        value = f"{minutes // 60}:{minutes % 60:02d}" if minutes else "—"
        end = cells[sun_index].end()
        count += 1
        return row[:end] + f'<td class="text-end nyseg-daylight-cell">{value}</td>' + row[end:]

    html = ROW.sub(add_cell, html)
    if not count:
        raise RuntimeError(f"No grid rows found in {path}")
    path.write_text(html, encoding="utf-8")
    print(f"{path.name}: {count} daylight values")


if __name__ == "__main__":
    for filename in PAGES:
        update(ROOT / "docs" / filename)
