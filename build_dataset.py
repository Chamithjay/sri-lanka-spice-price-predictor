"""
Build a dataset of weekly farm-gate pepper and clove prices in Sri Lanka.

Source: Economic Research Unit, Department of Export Agriculture (DEA)
        https://exagri.info/mkt/

How to run
    python build_dataset.py --sample     first try: about one report per year
    python build_dataset.py              all reports (can take 30+ minutes)

It is safe to stop and run again. Pages already saved in raw/ are not
downloaded a second time.

Output (in the data/ folder)
    spice_prices.csv            one row per date, district, crop and grade
    spice_prices_national.csv   the "National" rows, kept apart
    parse_log.csv               what happened to every report page
    removed_rows.csv            impossible prices that were taken out
    check_these_rows.csv        unusual prices that were kept
    DATA_CARD.md                description to publish with the dataset
"""

import argparse
import hashlib
import re
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse
from urllib.robotparser import RobotFileParser

import pandas as pd
import requests
from bs4 import BeautifulSoup

INDEX_URL = "https://exagri.info/mkt/"
USER_AGENT = "student-spice-price-dataset/1.0 (university assignment)"
DELAY_SECONDS = 3

RAW_DIR = Path("raw")
DATA_DIR = Path("data")

# Different spellings that may appear on the pages -> one clean name.
# Keys contain only lowercase letters, see clean_district().
DISTRICTS = {
    "kandy": "Kandy",
    "matale": "Matale",
    "nuwaraeliya": "Nuwara Eliya",
    "neliya": "Nuwara Eliya",
    "kegalle": "Kegalle",
    "kegalla": "Kegalle",
    "ratnapura": "Ratnapura",
    "rathnapura": "Ratnapura",
    "badulla": "Badulla",
    "kurunegala": "Kurunegala",
    "colombo": "Colombo",
    "gampaha": "Gampaha",
    "kalutara": "Kalutara",
    "kaluthara": "Kalutara",
    "galle": "Galle",
    "matara": "Matara",
    "hambantota": "Hambantota",
    "hambanthota": "Hambantota",
    "monaragala": "Monaragala",
    "moneragala": "Monaragala",
    "national": "National",
}

# The grades in each table, from left to right.
# Every grade has two columns: highest price, then average price.
# We use the position and not the heading, because in some reports
# (for example 07.01.2020) both WHITE columns are headed "Highest Price".
GRADES = {
    "Pepper": ["GR-1", "GR-2", "White"],
    "Clove": ["Clove", "Stem"],
}


# ---------------------------------------------------------------- download

def check_robots(session, index_url):
    """Stop if the website asks programs not to read this folder."""
    robots_url = urljoin(index_url, "/robots.txt")
    reply = session.get(robots_url, timeout=30)
    if reply.status_code == 404:
        print("robots.txt: none on this site, so no rule against downloading.")
        return
    if reply.status_code != 200:
        sys.exit(f"Could not read {robots_url} (code {reply.status_code}). "
                 "Stopping. Open it in your browser and check it first.")
    rules = RobotFileParser()
    rules.parse(reply.text.splitlines())
    if not rules.can_fetch(USER_AGENT, index_url):
        sys.exit("robots.txt asks programs not to read this folder. Stopping.")
    print("robots.txt: downloading this folder is allowed.")


def get_report_links(session, index_url):
    """Read the index page and return the link of every weekly report."""
    reply = session.get(index_url, timeout=60)
    reply.raise_for_status()
    soup = BeautifulSoup(reply.content, "html5lib")
    index_host = urlparse(index_url).netloc.removeprefix("www.")
    index_path = urlparse(index_url).path

    links = {}
    for tag in soup.find_all("a", href=True):
        url = urljoin(index_url, tag["href"].strip()).split("#")[0]
        parts = urlparse(url)
        path = unquote(parts.path)
        same_site = parts.netloc.removeprefix("www.") == index_host
        # Report pages look like /mkt/2025/11.02.2025.html
        is_report = re.match(re.escape(index_path) + r"20\d\d/.+\.html?$",
                             path, re.IGNORECASE)
        if same_site and is_report:
            links.setdefault(path, url)
    return list(links.values())


def raw_file_for(url):
    """Where the downloaded page is stored on this computer."""
    path = unquote(urlparse(url).path)
    year = re.search(r"/(20\d\d)/", path).group(1)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", path.split("/")[-1])
    return RAW_DIR / year / name


def download(session, urls):
    """Save every page. Wait between pages so the site is not overloaded."""
    failed = {}
    failures_in_a_row = 0
    for number, url in enumerate(urls, start=1):
        target = raw_file_for(url)
        if target.exists():
            continue
        problem = None
        try:
            reply = session.get(url, timeout=60)
            if reply.status_code in (403, 429):
                sys.exit(f"The site refused a page (code {reply.status_code}). "
                         "Stopping. Wait some hours before you run this again.")
            if reply.status_code != 200:
                problem = f"code {reply.status_code}"
        except requests.RequestException as error:
            problem = type(error).__name__

        if problem:
            failed[url] = problem
            failures_in_a_row += 1
            print(f"  [{number}/{len(urls)}] FAILED {url} ({problem})")
            if failures_in_a_row == 5:
                print("Five failures in a row. Continuing with the saved pages.")
                break
        else:
            failures_in_a_row = 0
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(reply.content)
            print(f"  [{number}/{len(urls)}] saved {target}")
        time.sleep(DELAY_SECONDS)
    return failed


# ------------------------------------------------------------------- parse

def clean_district(text):
    return DISTRICTS.get(re.sub(r"[^a-z]", "", text.lower()))


def clean_price(text):
    """'1,850.00' -> 1850.0   '-' or empty -> None (missing)"""
    text = text.replace(",", "").replace("\xa0", "").strip()
    if text.strip("-– ") == "":
        return None
    value = float(text)                 # an error here is written to the log
    return value if value > 0 else None


def looks_like_price(text):
    """True for '1,850.00', '-' and empty cells, False for words."""
    return re.match(r"[A-Za-z(]", text.strip()) is None


def date_from_text(text):
    match = re.search(r"(\d{1,2})\s*[./-]\s*(\d{1,2})\s*[./-]\s*(20\d\d)", text)
    if not match:
        return None
    day, month, year = map(int, match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def which_crop(heading):
    """Recognise a table from the grade names in its heading rows."""
    heading = heading.upper()
    if re.search(r"GR\s*-?\s*1", heading) and "WHITE" in heading:
        return "Pepper"
    if "CLOVE" in heading and "STEM" in heading:
        return "Clove"
    return None


def compare_with_national(rows):
    """Compare our rows with DEA's own National row, to find lost rows."""
    notes = []
    for crop, grades in GRADES.items():
        for grade in grades:
            table = [r for r in rows if (r["crop"], r["grade"]) == (crop, grade)]
            dea = [r for r in table if r["district"] == "National"]
            ours = [r for r in table if r["district"] != "National"]
            if bool(dea) != bool(ours):
                notes.append(f"CHECK {crop}/{grade}: district or National "
                             "prices are missing")
            if not dea or not ours:
                continue
            highs = [r["high_price_lkr_kg"] for r in ours
                     if r["high_price_lkr_kg"]]
            avgs = [r["avg_price_lkr_kg"] for r in ours if r["avg_price_lkr_kg"]]
            dea_high = dea[0]["high_price_lkr_kg"]
            dea_avg = dea[0]["avg_price_lkr_kg"]
            if highs and dea_high and max(highs) != dea_high:
                notes.append(f"CHECK {crop}/{grade}: highest price is "
                             f"{max(highs):g}, DEA says {dea_high:g}")
            if avgs and dea_avg:
                mean = sum(avgs) / len(avgs)
                if abs(mean - dea_avg) / dea_avg > 0.01:
                    notes.append(f"CHECK {crop}/{grade}: mean of districts is "
                                 f"{mean:.2f}, DEA says {dea_avg:g}")
    return notes


def parse_page(html, url):
    """Return (report date, rows, notes) for one weekly report."""
    soup = BeautifulSoup(html, "html5lib")   # reads HTML like a browser
    text = soup.get_text(" ", strip=True)
    notes = []

    # 1. The date: trust the page heading more than the file name.
    heading = re.search(r"Date\s+of\s+collection\s*:?\s*(.{0,20})", text,
                        re.IGNORECASE)
    page_date = date_from_text(heading.group(1)) if heading else None
    file_date = date_from_text(unquote(urlparse(url).path).split("/")[-1])
    folder_year = int(re.search(r"/(20\d\d)/", url).group(1))
    report_date = page_date or file_date
    if page_date is None:
        notes.append("no date in page heading, used file name")
    elif page_date.year != folder_year:
        # Some headings show the wrong year, for example the report of
        # 22.02.2022 says 2021. Then the file name is right.
        if file_date and file_date.year == folder_year:
            report_date = file_date
            notes.append(f"heading has wrong year ({page_date}), "
                         "used file name")
        else:
            notes.append(f"CHECK date: heading says {page_date}, but the "
                         f"page is in folder {folder_year}")
    elif file_date and file_date != page_date:
        notes.append(f"file name says {file_date}")
    if report_date is None:
        return None, [], ["no date found"]

    # 2. Go through the table cells in reading order. We do not rely on the
    #    page's own rows, because a row tag can be missing in the HTML, and
    #    then a whole district would be lost.
    #    A cell holding a district name starts a row; text before it is heading.
    cells = [c.get_text(" ", strip=True) for c in soup.find_all(["td", "th"])
             if not c.find(["td", "th"])]
    rows = []
    already_read = {}                   # some pages show a table twice
    heading_text = ""
    crop = None
    position = 0
    while position < len(cells):
        district = clean_district(cells[position])
        position += 1
        if district is None:
            heading_text += " " + cells[position - 1]
            continue

        # Collect the price cells that follow the district name.
        prices = []
        while position < len(cells) and looks_like_price(cells[position]):
            prices.append(cells[position])
            position += 1

        if heading_text.strip():
            crop = which_crop(heading_text)
            heading_text = ""
        if crop is None:
            continue                    # a crop we do not collect

        grades = GRADES[crop]
        while len(prices) > 2 * len(grades) and prices[-1] == "":
            prices.pop()                # empty layout cells after the row
        if len(prices) != 2 * len(grades):
            notes.append(f"{crop}/{district}: {len(prices)} price cells, "
                         f"expected {2 * len(grades)}, row skipped")
            continue
        for i, grade in enumerate(grades):
            try:
                highest = clean_price(prices[2 * i])
                average = clean_price(prices[2 * i + 1])
            except ValueError:
                notes.append(f"{crop}/{district}/{grade}: could not read "
                             f"{prices[2 * i]!r}, {prices[2 * i + 1]!r}")
                continue
            if highest is None and average is None:
                continue                # no price reported this week
            key = (district, crop, grade)
            if key in already_read:
                if already_read[key] != (highest, average):
                    notes.append(f"CHECK {crop}/{district}/{grade}: shown "
                                 "twice with different prices, kept the first")
                continue
            already_read[key] = (highest, average)
            rows.append({
                "date": report_date,
                "district": district,
                "crop": crop,
                "grade": grade,
                "avg_price_lkr_kg": average,
                "high_price_lkr_kg": highest,
                "source_url": url,
            })

    notes.extend(compare_with_national(rows))
    for name in GRADES:
        if not any(r["crop"] == name for r in rows):
            notes.append(f"no {name} prices found")
    return report_date, rows, notes


def parse_all(urls, failed):
    """Read every saved page. Skip pages that repeat an earlier one."""
    all_rows, log = [], []
    seen_dates, seen_prices = {}, {}
    for url in urls:
        file = raw_file_for(url)
        if not file.exists():
            log.append({"url": url, "status": "not downloaded",
                        "notes": failed.get(url, "")})
            continue
        report_date, rows, notes = parse_page(file.read_bytes(), url)
        entry = {"url": url, "date": report_date, "rows": len(rows)}

        if report_date in seen_dates and rows:
            entry.update(status="skipped: date already read", rows=0)
            notes.append(f"same date as {seen_dates[report_date]}")
        elif rows:
            entry["status"] = "ok"
            seen_dates[report_date] = url
            all_rows.extend(rows)
            # The same prices under a different date may be a website mistake.
            prices = str([(r["district"], r["grade"], r["avg_price_lkr_kg"],
                           r["high_price_lkr_kg"]) for r in rows])
            key = hashlib.md5(prices.encode()).hexdigest()
            if key in seen_prices:
                notes.append(f"all prices identical to {seen_prices[key]}")
            seen_prices.setdefault(key, report_date)
        else:
            entry["status"] = "NO ROWS"
        entry["notes"] = "; ".join(notes)
        log.append(entry)
    return pd.DataFrame(all_rows), pd.DataFrame(log)


# ------------------------------------------------------------------- check

def split_impossible(df):
    """Separate rows where the average is above the highest price.

    One of the two prices must be wrong in the report, and we cannot know
    which one, so the row is removed instead of guessing a new price.
    """
    impossible = df["avg_price_lkr_kg"] > df["high_price_lkr_kg"]
    removed = df[impossible].assign(reason="average is above highest")
    return df[~impossible], removed


def find_unusual(df):
    """List rows to compare with the original page. Nothing is changed."""
    df = df.sort_values(["district", "crop", "grade", "date"]).copy()
    # Middle value of 5 reports around each row = the normal price level.
    normal = (df.groupby(["district", "crop", "grade"])["avg_price_lkr_kg"]
              .transform(lambda s: s.rolling(5, center=True,
                                             min_periods=3).median()))
    ratio = df["avg_price_lkr_kg"] / normal
    reasons = pd.DataFrame({
        "far from nearby weeks": (ratio > 1.5) | (ratio < 0.67),
        "only one of the two prices":
            df["avg_price_lkr_kg"].isna() | df["high_price_lkr_kg"].isna(),
    })
    df["reason"] = reasons.apply(
        lambda row: "; ".join(reasons.columns[row.to_numpy(dtype=bool)]), axis=1)
    return df[df["reason"] != ""]


# --------------------------------------------------------------- data card

def write_data_card(df, log, unusual, removed):
    counts = (df.groupby(["crop", "grade"]).size()
              .rename("Rows").reset_index())
    table = "\n".join(f"| {r.crop} | {r.grade} | {r.Rows:,} |"
                      for r in counts.itertuples())
    dates = pd.Series(sorted(pd.to_datetime(df["date"]).unique()))
    gaps = dates.diff().dt.days
    long_gaps = "\n".join(
        f"  - {dates[i - 1].date()} to {dates[i].date()} ({int(gaps[i])} days)"
        for i in gaps[gaps > 21].index) or "  - none longer than 21 days"
    notes = log["notes"].fillna("")
    wrong_year = notes.str.contains("wrong year").sum()
    error_pages = notes.str.contains("#REF!", regex=False).sum()
    no_data = (log["status"] != "ok").sum()
    text = f"""# Sri Lanka Weekly Farm-Gate Pepper and Clove Prices

## Source
Weekly "Producers' Prices (Farm Gate) of EAC" reports, collected and web
published by the Economic Research Unit, Department of Export Agriculture
(DEA), Sri Lanka: {INDEX_URL}

This is a student dataset built from those pages. It is not an official DEA
product. Collected on {date.today()}.

## Size
- Records: {len(df):,}
- Weekly reports: {df['date'].nunique():,}
- Period: {df['date'].min()} to {df['date'].max()}
- Districts: {df['district'].nunique()}

| Crop | Grade | Rows |
|---|---|---|
{table}

## Columns
| Column | Meaning |
|---|---|
| date | Date of collection shown on the report |
| district | District where the price was collected |
| crop | Pepper or Clove |
| grade | Pepper: GR-1, GR-2, White. Clove: Clove, Stem |
| avg_price_lkr_kg | Average farm-gate price, Rs. per kg |
| high_price_lkr_kg | Highest farm-gate price, Rs. per kg |
| source_url | The report page this row came from |

## How it was made
Each weekly page was downloaded once and its pepper and clove tables were read
with Python (requests, BeautifulSoup, pandas). "-" means no price was reported,
so no row was created. The "National" rows are in spice_prices_national.csv.

Cleaning steps:
- Tables shown more than once on the same page were read once.
- {wrong_year} reports have the wrong year in their heading. For these the date
  in the file name was used, because it matches the folder on the website.
- {len(removed)} rows were removed because the average price was above the highest
  price. They are listed in removed_rows.csv.
- No price was changed or estimated.

## Known limitations
- {no_data} of {len(log)} report pages gave no data, mostly broken links on the
  website (see parse_log.csv).
- {error_pages} reports contain spreadsheet errors (#REF!) instead of some prices.
  Those prices are missing.
- {len(unusual)} rows are far from the prices of nearby weeks. They were kept,
  because they may be real. They are listed in check_these_rows.csv.
- Stem, White and GR-2 prices are missing in many districts.
- Prices are not adjusted for inflation.
- Periods with no report for more than 21 days:
{long_gaps}

## Licence and permission
No licence was seen on the report pages that were checked.
TODO: write the result of your permission request to DEA.
"""
    (DATA_DIR / "DATA_CARD.md").write_text(text, encoding="utf-8")


# -------------------------------------------------------------------- main

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sample", action="store_true",
                        help="only try about one report per year")
    parser.add_argument("--index", default=INDEX_URL, help=argparse.SUPPRESS)
    args = parser.parse_args()

    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT

    print("Step 1: check the site rules and read the index page")
    try:
        check_robots(session, args.index)
        urls = get_report_links(session, args.index)
    except requests.RequestException as error:
        sys.exit(f"Could not open the site: {error}")
    print(f"Found {len(urls)} report links.")
    if not urls:
        sys.exit("No report links found. The index page may have changed.")
    if args.sample:
        one_per_year = {}
        for url in urls:
            one_per_year.setdefault(raw_file_for(url).parent.name, url)
        urls = list(one_per_year.values())

    print(f"Step 2: download {len(urls)} pages")
    failed = download(session, urls)

    print("Step 3: read the tables")
    everything, log = parse_all(urls, failed)
    DATA_DIR.mkdir(exist_ok=True)
    log.to_csv(DATA_DIR / "parse_log.csv", index=False)
    if everything.empty:
        sys.exit("No prices found. Look at data/parse_log.csv.")

    order = ["date", "crop", "grade", "district"]
    everything = everything.sort_values(order)
    national = everything[everything["district"] == "National"]
    df = everything[everything["district"] != "National"]

    print("Step 4: check and save")
    df, removed = split_impossible(df)
    unusual = find_unusual(df)
    if args.sample:
        # Sample reports are a year apart, so comparing nearby weeks is useless.
        unusual = unusual[unusual["reason"] != "far from nearby weeks"]
    df.to_csv(DATA_DIR / "spice_prices.csv", index=False)
    national.to_csv(DATA_DIR / "spice_prices_national.csv", index=False)
    unusual.to_csv(DATA_DIR / "check_these_rows.csv", index=False)
    removed.to_csv(DATA_DIR / "removed_rows.csv", index=False)
    write_data_card(df, log, unusual, removed)

    print("\n===== RESULT =====")
    print(f"Rows:              {len(df):,}")
    print(f"Weekly reports:    {df['date'].nunique()}")
    print(f"Period:            {df['date'].min()} to {df['date'].max()}")
    print(f"Districts:         {df['district'].nunique()}")
    doubtful = log["notes"].fillna("").str.contains("CHECK").sum()
    print(f"Differ from DEA's National row: {doubtful} of {len(log)} reports "
          "(see CHECK in parse_log.csv)")
    print(f"Removed rows:      {len(removed)} (average above highest)")
    print(f"Unusual rows kept: {len(unusual)}")
    print("\nPages:")
    print(log["status"].value_counts().to_string())
    print("\nRows per district and grade:")
    print(pd.crosstab(df["district"], [df["crop"], df["grade"]]).to_string())
    print("\nReports per year:")
    print(df.groupby(pd.to_datetime(df["date"]).dt.year)["date"]
          .nunique().to_string())


if __name__ == "__main__":
    main()