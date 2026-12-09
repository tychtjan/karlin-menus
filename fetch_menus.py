#!/usr/bin/env python3
"""Fetch daily lunch menus from 7 Karlín restaurants and save as JSON."""

import base64
import json
import os
import re
from datetime import date, datetime, timedelta

import anthropic
import requests
from bs4 import BeautifulSoup

MENUS_DIR = os.path.join(os.path.dirname(__file__), "menus")
USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64; rv:148.0) Gecko/20100101 Firefox/148.0"
HEADERS = {"User-Agent": USER_AGENT}

# Czech day names (lowercase) indexed by weekday (0=Monday)
CZECH_DAYS = ["pondělí", "úterý", "středa", "čtvrtek", "pátek", "sobota", "neděle"]


def collapse_whitespace(text: str) -> str:
    """Collapse newlines/indentation from HTML source into single spaces."""
    return re.sub(r"\s+", " ", text).strip()


# EU allergen codes 1-14, sub-coded 1a-1e / 8a-8h, optionally led by "*"
_ALLERGEN = r"(?:1[0-4]|[1-9])[a-hA-H]?"
ALLERGENS_RE = re.compile(rf"(?:\s+\*?|\s*\*)\s*{_ALLERGEN}(?:(?:\s*[,;]\s*|\s+){_ALLERGEN})*\s*$")


def strip_allergens(name: str) -> str:
    """Remove a trailing allergen code list like "1a, 7, 9" or "*3, 6"."""
    return ALLERGENS_RE.sub("", name).strip()


def fetch_menicka(url: str, restaurant_name: str) -> dict:
    """Fetch and parse a daily menu from menicka.cz."""
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    resp = requests.get(url, headers=HEADERS, timeout=15)
    resp.raise_for_status()

    # Parse from raw bytes so BeautifulSoup picks up the charset declared in
    # the HTML (menicka.cz switched from windows-1250 to utf-8)
    soup_html = BeautifulSoup(resp.content, "html.parser")

    # menicka.cz structure:
    # <div class="menicka">
    #   <div class="nadpis">Pondělí 30.3.2026</div>
    #   <ul>
    #     <li class="polevka"><div class="polozka">...</div><div class="cena">55 Kč</div></li>
    #     <li class="jidlo"><div class="polozka">...</div><div class="cena">275 Kč</div></li>
    #   </ul>
    # </div>
    menicka_divs = soup_html.find_all("div", class_="menicka")

    today_weekday = CZECH_DAYS[today.weekday()]
    today_day = today.day
    today_month = today.month
    date_pattern = f"{today_day}.{today_month}."

    target_div = None
    for div in menicka_divs:
        nadpis = div.find("div", class_="nadpis")
        if not nadpis:
            continue
        heading_text = nadpis.get_text().lower().strip()
        if today_weekday in heading_text or date_pattern in heading_text:
            target_div = div
            break

    if not target_div:
        return {
            "date": today_str,
            "restaurant": restaurant_name,
            "available": False,
            "soup": None,
            "dishes": [],
        }

    # Extract menu items from <li> elements
    soup_item = None
    dishes = []

    for li in target_div.find_all("li"):
        polozka = li.find("div", class_="polozka")
        cena = li.find("div", class_="cena")

        if not polozka:
            continue

        # Remove allergen <em> tags before extracting text
        for em in polozka.find_all("em"):
            em.decompose()

        item_text = collapse_whitespace(polozka.get_text(" ", strip=True))
        price = None
        if cena:
            digits = re.search(r"(\d+)", cena.get_text(strip=True))
            if digits:
                price = int(digits.group(1))

        if not item_text:
            continue

        # Clean name: remove leading number + dot/weight prefix like "1.180g "
        clean_name = re.sub(r"^\d+\.\s*(?:\d+g\s+)?", "", item_text).strip()
        # Also handle "1. 180g ..." pattern
        clean_name = re.sub(r"^\d+g\s+", "", clean_name).strip()
        clean_name = strip_allergens(clean_name)
        if not clean_name:
            continue

        li_classes = " ".join(li.get("class", []))
        if "polevka" in li_classes and soup_item is None:
            soup_item = {"name": clean_name, "price": price}
        else:
            dishes.append({"name": clean_name, "price": price})

    return {
        "date": today_str,
        "restaurant": restaurant_name,
        "available": True,
        "soup": soup_item,
        "dishes": dishes,
    }


PIVO_SITE_URL = "https://www.pivokarlin.cz/"
PIVO_MENICKA_URL = "https://www.menicka.cz/6912-pivo-karlin.html"


def parse_pivo_site(html: bytes, today: date) -> dict:
    """Parse today's lunch from pivokarlin.cz.

    Each weekday is its own column headed by a hand-typed <h5> such as
    "26.ŘÍJEN 2026 Pondělí" (month spelling varies), followed by food items
    whose first entry is the soup. The à la carte and drinks lists use the
    same item markup, so only the column under today's heading is read.
    """
    page = BeautifulSoup(html, "html.parser")
    weekday = CZECH_DAYS[today.weekday()]
    day_re = re.compile(rf"^0?{today.day}\.")

    column = None
    for h5 in page.find_all("h5"):
        heading = h5.get_text(" ", strip=True).lower()
        if day_re.match(heading) and weekday in heading:
            column = h5.find_parent("div", class_="vc_column-inner")
            break

    items = []
    for item in column.find_all("div", class_="nectar_food_menu_item") if column else []:
        name_el = item.select_one(".item_name h4")
        price_el = item.select_one(".item_price h4")
        name = collapse_whitespace(name_el.get_text(" ", strip=True)) if name_el else ""
        name = strip_allergens(re.sub(r"^\d+\s*g\s+", "", name))
        if not name:
            continue
        digits = re.search(r"\d+", price_el.get_text()) if price_el else None
        items.append({"name": name, "price": int(digits.group()) if digits else None})

    return {
        "date": today.isoformat(),
        "restaurant": "Pivo Karlín",
        "available": bool(items),
        "soup": items[0] if items else None,
        "dishes": items[1:],
    }


def fetch_pivo() -> dict:
    """Fetch Pivo Karlín from its own site, falling back to menicka.cz.

    The restaurant's site usually carries prices sooner; menicka.cz is used
    when the site is down, lacks today's column, or is missing any price.
    """
    try:
        resp = requests.get(PIVO_SITE_URL, headers=HEADERS, timeout=15)
        resp.raise_for_status()
        menu = parse_pivo_site(resp.content, date.today())
        items = [menu["soup"], *menu["dishes"]] if menu["available"] else []
        if items and all(i["price"] is not None for i in items):
            return menu
        print("  Pivo Karlín: site menu missing or unpriced, using menicka.cz")
    except Exception as e:
        print(f"  Pivo Karlín: site fetch failed ({e}), using menicka.cz")
    return fetch_menicka(PIVO_MENICKA_URL, "Pivo Karlín")


def fetch_tankovna() -> dict:
    """Fetch daily menu from Tankovna Karlín via Sanity CMS API."""
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    api_url = (
        "https://8xyahh9y.api.sanity.io/v2024-01-01/data/query/production"
        f'?query=*%5B_type+%3D%3D+%22lunchMenu%22+%26%26+date+%3D%3D+%24today%5D%5B0%5D'
        f"&%24today=%22{today_str}%22&returnQuery=false"
    )

    resp = requests.get(api_url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    result = data.get("result")
    if not result:
        return {
            "date": today_str,
            "restaurant": "Tankovna Karlín",
            "available": False,
            "soup": None,
            "dishes": [],
        }

    soup_data = result.get("soup")
    soup_item = None
    if soup_data:
        soup_item = {
            "name": collapse_whitespace(soup_data.get("name", "")).title(),
            "price": soup_data.get("price"),
        }

    dishes = []
    for dish in result.get("dishes") or []:
        dishes.append({
            "name": collapse_whitespace(dish.get("name", "")).title(),
            "price": dish.get("price"),
        })

    return {
        "date": today_str,
        "restaurant": "Tankovna Karlín",
        "available": True,
        "soup": soup_item,
        "dishes": dishes,
    }


def fetch_jidlovice() -> dict:
    """Fetch daily menu from Jídlovice Karlín via REST API."""
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")

    api_url = (
        f"https://www.jidlovice.cz/api/v1/branch/2/menu/{today_str}"
        "?include_internal_tags=false"
    )

    resp = requests.get(api_url, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    data = resp.json()

    menu_items = data.get("menu_items", [])
    if not menu_items:
        return {
            "date": today_str,
            "restaurant": "Jídlovice Karlín",
            "available": False,
            "soup": None,
            "dishes": [],
        }

    soup_item = None
    dishes = []

    for item in menu_items:
        meal = item.get("meal", {})
        name = (meal.get("name") or "").strip()
        desc = (meal.get("description") or "").strip()
        full_name = f"{name}, {desc}" if desc else name
        price = meal.get("price")
        category_id = meal.get("category_id")

        if category_id == 1 and soup_item is None:
            soup_item = {"name": full_name, "price": price}
        elif category_id == 4 and price is not None:
            dishes.append({"name": full_name, "price": price})

    return {
        "date": today_str,
        "restaurant": "Jídlovice Karlín",
        "available": bool(soup_item or dishes),
        "soup": soup_item,
        "dishes": dishes,
    }


CHINKALNIA_URL = "https://chinkalnia.cz/lunch_menu/"


def parse_chinkalnia(html: bytes, today: date) -> dict:
    """Parse the lunch offer from chinkalnia.cz.

    The page is one undated list of lunch cards, so whatever is published is
    taken as today's menu. The soup is the card portioned in ml.
    """
    page = BeautifulSoup(html, "html.parser")
    soup_item = None
    dishes = []
    for card in page.select("article.lunch-menu-item"):
        def text(selector):
            el = card.select_one(selector)
            return collapse_whitespace(el.get_text(" ", strip=True)) if el else ""

        name = text(".lunch-menu-name")
        if not name:
            continue
        description = text(".lunch-menu-description").rstrip(".")
        if description and description.lower() != name.lower():
            name = f"{name} — {description}"
        digits = re.search(r"\d+", text(".lunch-menu-price"))
        item = {"name": name, "price": int(digits.group()) if digits else None}
        if soup_item is None and re.search(r"\bml\b", text(".lunch-menu-weight")):
            soup_item = item
        else:
            dishes.append(item)

    return {
        "date": today.isoformat(),
        "restaurant": "Chinkalnia",
        "available": bool(soup_item or dishes),
        "soup": soup_item,
        "dishes": dishes,
    }


def fetch_chinkalnia() -> dict:
    """Fetch the lunch offer from chinkalnia.cz."""
    resp = requests.get(CHINKALNIA_URL, headers=HEADERS, timeout=15)
    resp.raise_for_status()
    return parse_chinkalnia(resp.content, date.today())


# San Carlo pre-uploads a batch of weekly menu images in one go, one image per
# week: menu.png is the first week of the batch, menu_1.png the next, and so on.
# The batch size varies (the July 2026 batch was menu.png..menu_10.png), so the
# filenames are discovered at runtime instead of hardcoded — a fixed list silently
# stops finding menus as soon as the current week moves past its last entry.
SANCARLO_BASE_URL = "https://www.sancarlo.cz"
SANCARLO_MAX_CANDIDATES = 60  # ~a year of weekly menus; hard stop on probing


def sancarlo_image_name(index: int) -> str:
    """Filename of the Nth weekly menu image (0 -> menu.png, 1 -> menu_1.png)."""
    return "menu.png" if index == 0 else f"menu_{index}.png"


def discover_sancarlo_indices(image_exists, max_candidates: int = SANCARLO_MAX_CANDIDATES) -> list:
    """Probe menu.png, menu_1.png, ... and return the indices that are published.

    Every candidate is probed: batches have gaps of any length (the live site had
    menu.png, then nothing until menu_20.png), so there is no safe point to stop early.
    """
    return [index for index in range(max_candidates) if image_exists(index)]


def _parse_day_month(value) -> tuple | None:
    """Parse a 'DD.MM' or 'DD.MM.' string into (day, month), or None."""
    if not isinstance(value, str):
        return None
    match = re.match(r"\s*(\d{1,2})\.\s*(\d{1,2})\.?\s*$", value)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2))


def resolve_menu_start(valid_from, today: date) -> date | None:
    """Turn a printed 'DD.MM' start date into a real date, or None if unusable.

    The images omit the year, so pick the year that puts the start date closest
    to today.
    """
    parsed = _parse_day_month(valid_from)
    if not parsed:
        return None

    candidates = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            candidates.append(date(year, parsed[1], parsed[0]))
        except ValueError:
            pass
    if not candidates:
        return None
    return min(candidates, key=lambda d: abs((d - today).days))


def weeks_between(start: date, today: date) -> int:
    """Whole weeks from the week containing `start` to the week containing `today`."""
    start_monday = start - timedelta(days=start.weekday())
    today_monday = today - timedelta(days=today.weekday())
    return (today_monday - start_monday).days // 7


def menu_covers_today(valid_from, valid_to, today: date) -> bool:
    """Check whether a menu's printed 'DD.MM – DD.MM' validity range covers today.

    The images omit the year, so pick the year that puts the start date closest
    to today, and let the end date roll into the next year for ranges that wrap
    (e.g. 29.12 – 02.01).
    """
    parsed_to = _parse_day_month(valid_to)
    if not parsed_to:
        return False

    start = resolve_menu_start(valid_from, today)
    if not start:
        return False

    try:
        end = date(start.year, parsed_to[1], parsed_to[0])
        if end < start:
            end = date(start.year + 1, parsed_to[1], parsed_to[0])
    except ValueError:
        return False

    return start <= today <= end


def _extract_sancarlo_menu(client, image_b64: str) -> dict | None:
    """Run Claude vision on one menu image; return parsed JSON or None."""
    message = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=1024,
        messages=[{
            "role": "user",
            "content": [
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": image_b64},
                },
                {
                    "type": "text",
                    "text": (
                        "Extract the menu items from this restaurant menu image. "
                        "Under the MENU title there is a validity date range like '01.06 – 05.06.'. "
                        "Each item has an Italian name and a Czech description below it. "
                        "Return ONLY valid JSON in this exact format, nothing else:\n"
                        '{"valid_from": "01.06", "valid_to": "05.06", '
                        '"soup": {"name": "Italian name — Czech description", "price": 75}, '
                        '"dishes": [{"name": "Italian name — Czech description", "price": 215}]}\n'
                        "Rules:\n"
                        "- valid_from/valid_to are the DD.MM dates printed on the image; "
                        "if no date range is visible, use null for both\n"
                        "- Combine the Italian name and Czech description with ' — ' separator\n"
                        "  Example: 'Penne al Forno — těstoviny penne, rajčata, mozzarella, bazalka'\n"
                        "- Prices are integers in CZK\n"
                        "- If there's a soup/zuppa, put it in soup field\n"
                        "- Put pasta, pizza, and other items in dishes array\n"
                        "- Remove allergen numbers like (1, 7) from names\n"
                        "- If the menu image is blank or unreadable, return: "
                        '{"valid_from": null, "valid_to": null, "soup": null, "dishes": []}'
                    ),
                },
            ],
        }],
    )

    try:
        raw = message.content[0].text.strip()
        # Handle markdown code blocks
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        return json.loads(raw)
    except (json.JSONDecodeError, IndexError) as e:
        print(f"  San Carlo: failed to parse Claude response: {e}")
        return None


def select_sancarlo_index(read_range, indices, today: date):
    """Pick the index of the menu image whose printed range covers today.

    `read_range(index)` returns that image's (valid_from, valid_to) pair, or None
    if it could not be read. Reading an image costs a vision call, so instead of
    checking every week in the batch we read the first one, work out how many
    weeks separate it from today, and jump straight at that index — falling back
    to a plain scan if the batch is not perfectly consecutive.
    """
    if not indices:
        return None

    seen = {}

    def covers_today(index):
        if index not in seen:
            seen[index] = read_range(index)
        printed = seen[index]
        return bool(printed) and menu_covers_today(printed[0], printed[1], today)

    anchor = indices[0]
    if covers_today(anchor):
        return anchor

    anchor_start = resolve_menu_start((seen[anchor] or (None, None))[0], today)
    if anchor_start:
        target = anchor + weeks_between(anchor_start, today)
        if target in indices and covers_today(target):
            return target

    for index in indices:
        if index in seen:
            continue
        if covers_today(index):
            return index

    return None


def _sancarlo_image_exists(index: int) -> bool:
    """Cheap HEAD probe for one menu image, so discovery costs no downloads."""
    url = f"{SANCARLO_BASE_URL}/{sancarlo_image_name(index)}"
    try:
        resp = requests.head(url, headers=HEADERS, timeout=15)
    except requests.RequestException as e:
        print(f"  San Carlo: probing {sancarlo_image_name(index)} failed: {e}")
        return False
    return resp.status_code == 200 and "image" in resp.headers.get("content-type", "")


def _download_sancarlo_image(index: int) -> bytes | None:
    """Download one menu image, or None if it is missing or not an image."""
    url = f"{SANCARLO_BASE_URL}/{sancarlo_image_name(index)}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
    except requests.RequestException as e:
        print(f"  San Carlo: downloading {sancarlo_image_name(index)} failed: {e}")
        return None
    if resp.status_code != 200 or "image" not in resp.headers.get("content-type", ""):
        return None
    return resp.content


def fetch_sancarlo() -> dict:
    """Fetch weekly menu from San Carlo by reading their menu PNGs with Claude vision.

    Discovers how many weekly images are published, picks the one whose printed
    validity range covers today, and marks the menu unavailable if none does
    (e.g. the restaurant hasn't uploaded this week's menu yet).
    """
    today = date.today()
    today_str = today.strftime("%Y-%m-%d")
    unavailable = {"date": today_str, "restaurant": "San Carlo", "available": False, "soup": None, "dishes": []}

    api_key = os.environ.get("CLAUDE_API_KEY")
    if not api_key:
        print("  San Carlo: CLAUDE_API_KEY not set, skipping")
        return unavailable

    indices = discover_sancarlo_indices(_sancarlo_image_exists)
    if not indices:
        print("  San Carlo: no menu images published")
        return unavailable
    print(f"  San Carlo: {len(indices)} weekly images published "
          f"({sancarlo_image_name(indices[0])}…{sancarlo_image_name(indices[-1])})")

    client = anthropic.Anthropic(api_key=api_key)
    menus = {}

    def read_range(index):
        image = _download_sancarlo_image(index)
        if image is None:
            return None
        data = _extract_sancarlo_menu(client, base64.b64encode(image).decode("utf-8"))
        if data is None:
            return None
        menus[index] = data
        print(f"  San Carlo: {sancarlo_image_name(index)} covers "
              f"{data.get('valid_from')}–{data.get('valid_to')}")
        return data.get("valid_from"), data.get("valid_to")

    index = select_sancarlo_index(read_range, indices, today)
    if index is None:
        print("  San Carlo: no menu image covers today")
        return unavailable

    data = menus[index]
    print(f"  San Carlo: using {sancarlo_image_name(index)} "
          f"(valid {data.get('valid_from')}–{data.get('valid_to')})")
    return {
        "date": today_str,
        "restaurant": "San Carlo",
        "available": bool(data.get("soup") or data.get("dishes")),
        "soup": data.get("soup"),
        "dishes": data.get("dishes") or [],
    }


def save_menu(filename: str, data: dict) -> None:
    """Save menu data to JSON file."""
    os.makedirs(MENUS_DIR, exist_ok=True)
    filepath = os.path.join(MENUS_DIR, filename)
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    print(f"Saved {filepath}")


def main():
    today = date.today()
    weekday = today.weekday()

    if weekday >= 5:
        print(f"Today is {CZECH_DAYS[weekday]}, skipping (no lunch menus on weekends).")
        return

    print(f"Fetching menus for {today.isoformat()} ({CZECH_DAYS[weekday]})...")

    # Fetch Pivo Karlín
    try:
        pivo = fetch_pivo()
        print(f"  Pivo Karlín: {len(pivo['dishes'])} dishes")
    except Exception as e:
        print(f"  Pivo Karlín FAILED: {e}")
        pivo = {"date": today.isoformat(), "restaurant": "Pivo Karlín", "available": False, "soup": None, "dishes": []}

    # Fetch Diego Pivní Bar
    try:
        diego = fetch_menicka("https://www.menicka.cz/7191-diego-pivni-bar.html", "Diego Pivní Bar")
        print(f"  Diego Pivní Bar: {len(diego['dishes'])} dishes")
    except Exception as e:
        print(f"  Diego Pivní Bar FAILED: {e}")
        diego = {"date": today.isoformat(), "restaurant": "Diego Pivní Bar", "available": False, "soup": None, "dishes": []}

    # Fetch Tankovna Karlín
    try:
        tankovna = fetch_tankovna()
        print(f"  Tankovna Karlín: {len(tankovna['dishes'])} dishes")
    except Exception as e:
        print(f"  Tankovna Karlín FAILED: {e}")
        tankovna = {"date": today.isoformat(), "restaurant": "Tankovna Karlín", "available": False, "soup": None, "dishes": []}

    # Fetch Dvorek Karlín
    try:
        dvorek = fetch_menicka("https://www.menicka.cz/2427-dvorek-karlin.html", "Dvorek Karlín")
        # Filter out section headers (items with no price like "Týdenní speciály")
        dvorek["dishes"] = [d for d in dvorek["dishes"] if d["price"] is not None]
        # Normalize ALLCAPS dish names to sentence case
        if dvorek.get("soup"):
            dvorek["soup"]["name"] = dvorek["soup"]["name"].capitalize()
        for d in dvorek["dishes"]:
            d["name"] = d["name"].capitalize()
        print(f"  Dvorek Karlín: {len(dvorek['dishes'])} dishes")
    except Exception as e:
        print(f"  Dvorek Karlín FAILED: {e}")
        dvorek = {"date": today.isoformat(), "restaurant": "Dvorek Karlín", "available": False, "soup": None, "dishes": []}

    # Fetch Jídlovice Karlín
    try:
        jidlovice = fetch_jidlovice()
        print(f"  Jídlovice Karlín: {len(jidlovice['dishes'])} dishes")
    except Exception as e:
        print(f"  Jídlovice Karlín FAILED: {e}")
        jidlovice = {"date": today.isoformat(), "restaurant": "Jídlovice Karlín", "available": False, "soup": None, "dishes": []}

    # Fetch San Carlo
    try:
        sancarlo = fetch_sancarlo()
        print(f"  San Carlo: {len(sancarlo['dishes'])} dishes")
    except Exception as e:
        print(f"  San Carlo FAILED: {e}")
        sancarlo = {"date": today.isoformat(), "restaurant": "San Carlo", "available": False, "soup": None, "dishes": []}

    # Fetch Chinkalnia
    try:
        chinkalnia = fetch_chinkalnia()
        print(f"  Chinkalnia: {len(chinkalnia['dishes'])} dishes")
    except Exception as e:
        print(f"  Chinkalnia FAILED: {e}")
        chinkalnia = {"date": today.isoformat(), "restaurant": "Chinkalnia", "available": False, "soup": None, "dishes": []}

    save_menu("pivo.json", pivo)
    save_menu("diego.json", diego)
    save_menu("tankovna.json", tankovna)
    save_menu("dvorek.json", dvorek)
    save_menu("jidlovice.json", jidlovice)
    save_menu("sancarlo.json", sancarlo)
    save_menu("chinkalnia.json", chinkalnia)

    print("Done!")


if __name__ == "__main__":
    main()
