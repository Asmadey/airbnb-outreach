#!/usr/bin/env python3
"""
Airbnb Villa Search & Host Outreach Pipeline
=============================================
Searches for villas on Bali with pool, filters by rating/price,
generates personalized messages via LLM, sends to hosts via Airbnb API.

Usage:
  python3 airbnb_villa_search.py                    # Full pipeline (search + send)
  python3 airbnb_villa_search.py --dry-run           # Search + generate messages, no send
  python3 airbnb_villa_search.py --max-results 5    # Limit results
  python3 airbnb_villa_search.py --skip-search       # Use cached results from last run
"""
import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

# Load .env
try:
    from dotenv import load_dotenv
    load_dotenv(os.path.expanduser("~/.hermes/.env"))
except ImportError:
    pass

# ─── Config ───────────────────────────────────────────────────────────────────

DATA_DIR = Path(os.path.expanduser("~/.hermes/data/airbnb"))
DATA_DIR.mkdir(parents=True, exist_ok=True)

TOKENS_PATH = Path(os.path.expanduser("~/.hermes/secrets/airbnb_tokens.json"))
RESULTS_CACHE = DATA_DIR / "last_search_results.json"
SENT_LOG = DATA_DIR / "sent_messages.jsonl"

# Search parameters
SEARCH_CONFIG = {
    "check_in": "2026-08-23",
    "check_out": "2026-08-25",  # 2 nights — most villas have min 2-night stay
    "price_min": 500,
    "price_max": 1500,
    "amenities": [7],          # 7 = Pool
    "adults": 1,
    "currency": "USD",
    "language": "en",
    # Bali bounding box
    "ne_lat": -8.15,
    "ne_long": 115.7,
    "sw_lat": -8.95,
    "sw_long": 114.4,
    "zoom": 10,
}

# Filter parameters
FILTER_CONFIG = {
    "min_rating": 4.8,
    "min_reviews": 10,
    "max_results": 15,
    "prefer_badges": ["GUEST_FAVORITE"],
    "exclude_zero_reviews": True,
}

# Airbnb API
CONTACT_HOST_URL = "https://api.airbnb.com/v3/StaysContactHostInquiry/70733b2a206cde4f4de8b2af2ec0295557d2ce59f22a5f591018b7238a0ef64b"
CONTACT_HOST_HASH = "70733b2a206cde4f4de8b2af2ec0295557d2ce59f22a5f591018b7238a0ef64b"

# Telegram
TG_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TG_CHAT_ID = "128204572"

# LLM API (Ollama Cloud)
OLLAMA_URL = os.environ.get("OLLAMA_BASE_URL", "https://ollama.com/v1")
OLLAMA_MODEL = os.environ.get("AIRBNB_LLM_MODEL", "gpt-oss:120b")
OLLAMA_API_KEY = os.environ.get("OLLAMA_API_KEY", "")


# ─── Few-shot template ───────────────────────────────────────────────────────

FEW_SHOT_EXAMPLE = """Hi [Host Name]!

My name is Anna, and I run a travel, fitness, and beauty blog. I'd love to offer a collaboration with your villa in an exchange format: 2 nights of stay in return for a villa review Reels + a series of Stories with your account tag and location tag.

I'll present the villa not as an ad, but as an appealing travel experience — the atmosphere, the details, the location, and the feeling that makes people want to stay there. This kind of content can give you not only visual assets, but also new inquiries from people who are genuinely interested in Bali and premium stays.

What I can offer:
- 1 Reels with a full villa review.
- 5–7 Stories with account tag and location tag.
- Natural, non-pushy presentation.
- Optional content handover for your future use.

My ideal dates are August 23–25, since it's my birthday and I'd love to create beautiful celebratory content around it. I'm also happy to consider nearby dates if that works better for you.

If this sounds interesting, I'd be happy to share examples and discuss the details.

Thank you!
Anna"""


# ─── Step 1: Search ──────────────────────────────────────────────────────────

def search_villas(config: dict) -> list:
    """Search Airbnb villas using pyairbnb."""
    try:
        import pyairbnb
    except ImportError:
        print("ERROR: pyairbnb not installed. Run: pip install pyairbnb", file=sys.stderr)
        sys.exit(1)

    print(f"[1/6] Searching Airbnb: Bali | {config['check_in']}→{config['check_out']} | "
          f"${config['price_min']}+ | pool(amenity=7)")

    results = pyairbnb.search_all(
        check_in=config["check_in"],
        check_out=config["check_out"],
        ne_lat=config["ne_lat"],
        ne_long=config["ne_long"],
        sw_lat=config["sw_lat"],
        sw_long=config["sw_long"],
        zoom_value=config["zoom"],
        price_min=config["price_min"],
        price_max=0,  # pyairbnb: 0 = no max, we filter ourselves
        place_type="",
        amenities=config["amenities"],
        currency=config["currency"],
        language=config["language"],
    )

    print(f"      Found {len(results)} raw results")
    return results


# ─── Step 2: Filter ──────────────────────────────────────────────────────────

def filter_results(results: list, config: dict) -> list:
    """Filter search results by rating, reviews, price, badges."""
    print(f"[2/6] Filtering: rating≥{config['min_rating']}, reviews≥{config['min_reviews']}, "
          f"price≤${SEARCH_CONFIG['price_max']}")

    filtered = []
    for r in results:
        if not isinstance(r, dict):
            continue

        room_id = r.get("room_id")
        if not room_id:
            continue

        # Price
        price_info = r.get("price", {})
        unit = price_info.get("unit", {}) if isinstance(price_info, dict) else {}
        price = unit.get("amount", 0)
        if not price or price > SEARCH_CONFIG["price_max"]:
            continue

        # Rating
        rating_info = r.get("rating", {})
        rating_val = rating_info.get("value", 0) if isinstance(rating_info, dict) else 0
        review_count = int(rating_info.get("reviewCount", 0)) if isinstance(rating_info, dict) else 0

        if config["exclude_zero_reviews"] and review_count == 0:
            continue
        if rating_val < config["min_rating"]:
            continue
        if review_count < config["min_reviews"]:
            continue

        # Name
        name = r.get("name", "")
        title = r.get("title", "")

        # Badges
        badges = r.get("badges", [])
        has_guest_favorite = "GUEST_FAVORITE" in badges if isinstance(badges, list) else False

        # Coordinates
        coords = r.get("coordinates", {})
        lat = coords.get("latitude", 0) if isinstance(coords, dict) else 0
        lng = coords.get("longitude", 0) if isinstance(coords, dict) else 0

        # Images
        images = r.get("images", [])
        first_image = images[0].get("url", "") if images and isinstance(images[0], dict) else ""

        filtered.append({
            "room_id": str(room_id),
            "name": name,
            "title": title,
            "price": price,
            "rating": rating_val,
            "review_count": review_count,
            "badges": badges,
            "has_guest_favorite": has_guest_favorite,
            "latitude": lat,
            "longitude": lng,
            "image_url": first_image,
            "url": f"https://www.airbnb.com/rooms/{room_id}",
        })

    # Sort: Guest Favorite first, then by rating*review_count (social proof)
    filtered.sort(key=lambda x: (x["has_guest_favorite"], x["rating"] * min(x["review_count"], 100)), reverse=True)

    # Limit
    top = filtered[:config["max_results"]]
    print(f"      Filtered to {len(filtered)} matches, taking top {len(top)}")
    return top


# ─── Step 3: Get listing details ────────────────────────────────────────────

def get_listing_details(room_id: str, config: dict) -> dict:
    """Get detailed info for a listing using pyairbnb."""
    try:
        import pyairbnb
        data = pyairbnb.get_details(
            room_id=int(room_id),
            currency=config["currency"],
            proxy_url="",
            adults=1,
            language=config["language"],
        )
        return data
    except Exception as e:
        print(f"      Warning: get_details failed for {room_id}: {e}")
        return {}


# ─── GPStaysInitialSections: direct GraphQL for host name ───────────────────

GPSTAYS_HASH = "22a7a4b01ac942f4a7a451ef0f8d967d05372d1cf0ff121ebe28ef7a6de27769"
GPSTAYS_URL = f"https://api.airbnb.com/v3/GPStaysInitialSections/{GPSTAYS_HASH}"


def fetch_host_name_via_graphql(room_id: str, config: dict, tokens: dict) -> dict:
    """Fetch host name and listing details via direct GraphQL GPStaysInitialSections."""
    listing_encoded = base64.b64encode(f"StayListing:{room_id}".encode()).decode()
    demand_encoded = base64.b64encode(f"DemandStayListing:{room_id}".encode()).decode()

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Airbnb-API-Key": tokens["api_key"],
        "X-Airbnb-OAuth-Token": tokens["oauth_token"],
        "X-Airbnb-Device-ID": tokens["device_id"],
        "X-Airbnb-Currency": config["currency"],
        "X-Airbnb-Locale": "en",
        "User-Agent": "Airbnb/26.27 Name/GLOBAL_TRAVEL AppVersion/26.27 ReleaseStage/live iPhone/26.5.2 Type/Phone",
        "X-Airbnb-Supports-Airlock-V2": "true",
        "x-airbnb-graphql-platform": "ios",
    }

    body = {
        "extensions": {"persistedQuery": {"sha256Hash": GPSTAYS_HASH, "version": 1}},
        "operationName": "GPStaysInitialSections",
        "operationType": "query",
        "variables": {
            "checkIn": config["check_in"],
            "checkOut": config["check_out"],
            "dateRange": {"endDate": config["check_out"], "startDate": config["check_in"]},
            "demandStayListingId": demand_encoded,
            "federatedSearchId": "",
            "guestCounts": {"numberOfAdults": 1, "numberOfChildren": 0, "numberOfInfants": 0, "numberOfPets": 0},
            "id": listing_encoded,
            "includeEntityAccessibilityFeaturesSectionQuery": False,
            "includeEntityAmenitiesSectionQuery": True,
            "includeEntityBathroomSectionQuery": False,
            "includeEntityGuestFavoriteBannerSectionQuery": True,
            "includeEntityHeroSectionQuery": True,
            "includeEntityHighlightsSectionQuery": True,
            "includeEntityHostOverviewSectionQuery": True,
            "includeEntityLocationSectionQuery": False,
            "includeEntityLuxeServicesSectionQuery": True,
            "includeEntityMeetYourHostSectionQuery": True,
            "includeEntityNavigationSectionQuery": True,
            "includeEntityOverviewSectionQuery": True,
            "includeEntityPdpEducationSectionQuery": True,
            "includeEntityPriceHeatmapSectionQuery": True,
            "includeEntityReportListingSectionQuery": True,
            "includeEntitySleepingArrangementSectionQuery": False,
            "includeEntityThingsToKnowSectionQuery": True,
            "includeGPAccessibilityFeaturesSectionQuery": True,
            "includeGPAmenitiesSectionQuery": False,
            "includeGPAvailabilityCalendarSectionQuery": False,
            "includeGPBathroomSectionQuery": True,
            "includeGPCompactHighlightsSectionQuery": False,
            "includeGPGuestFavoriteBannerSectionQuery": False,
            "includeGPHeroSectionQuery": False,
            "includeGPHighlightsSectionQuery": False,
            "includeGPHostOverviewSectionQuery": False,
            "includeGPLocationSectionQuery": True,
            "includeGPLuxeServicesSectionQuery": False,
            "includeGPMeetYourHostSectionQuery": False,
            "includeGPNavigationSectionQuery": False,
            "includeGPOverviewSectionQuery": False,
            "includeGPPropertyAvailableRoomsSectionQuery": True,
            "includeGPReportListingSectionQuery": False,
            "includeGPSleepingArrangementSectionQuery": True,
            "includeGPThingsToKnowSectionQuery": False,
            "includeGPUGCTranslationSectionQuery": True,
            "includeHotelEntityQueries": True,
            "mediaContextualizationParameters": {"federatedSearchId": "", "p3ImpressionId": "pdp_ios_hermes"},
            "numberOfChildren": 0,
            "numberOfInfants": 0,
            "numberOfPets": 0,
            "pdpSurface": "PDP",
            "priceHeatmapDateRange": {"endDate": config["check_out"], "startDate": config["check_in"]},
            "request": {
                "adults": "1",
                "checkIn": config["check_in"],
                "checkOut": config["check_out"],
                "children": "0",
                "federatedSearchId": "",
                "hostPreview": False,
                "infants": "0",
                "interactionType": "pageload",
                "isChinaPrefillFlexibleDateFlow": False,
                "layouts": ["SINGLE_COLUMN"],
                "p3ImpressionId": "pdp_ios_hermes",
                "pets": 0,
                "searchId": "",
                "sectionIds": []
            }
        }
    }

    params = {"operationName": "GPStaysInitialSections"}

    try:
        resp = requests.post(GPSTAYS_URL, headers=headers, json=body, params=params, timeout=30)
        data = resp.json()

        node = data.get("data", {}).get("node", {})
        host_info = node.get("hostInfoPdpPresentation", {}).get("hostInfo", {})
        passport = host_info.get("passportData", {})

        result = {
            "host_name": passport.get("name", ""),
            "is_superhost": passport.get("isSuperhost", False),
            "host_response_rate": host_info.get("responseRateText", ""),
            "host_response_time": host_info.get("responseTimeText", ""),
        }

        # Also try to get amenities from sections
        sections = node.get("sections", {})
        if isinstance(sections, dict):
            amenity_section = sections.get("amenities", {})
            if isinstance(amenity_section, dict):
                items = amenity_section.get("items", [])
                if isinstance(items, list):
                    result["amenities"] = [i.get("name", str(i)) for i in items if isinstance(i, (dict, str))]

        return result
    except Exception as e:
        print(f"      Warning: GraphQL host fetch failed for {room_id}: {e}")
        return {"host_name": "", "is_superhost": False}


def enrich_listings(listings: list, config: dict, tokens: dict = None) -> list:
    """Add details (amenities, host info, bedrooms) to each listing."""
    print(f"[3/6] Fetching details for {len(listings)} listings...")

    if tokens is None:
        try:
            tokens = load_tokens()
        except Exception:
            tokens = None

    for i, listing in enumerate(listings):
        # Primary: GraphQL GPStaysInitialSections (gets host name)
        if tokens:
            graphql_data = fetch_host_name_via_graphql(listing["room_id"], config, tokens)
            listing["host_name"] = graphql_data.get("host_name", "")
            listing["is_superhost"] = graphql_data.get("is_superhost", False)
            listing["host_response_rate"] = graphql_data.get("host_response_rate", "")
            listing["host_response_time"] = graphql_data.get("host_response_time", "")
            if graphql_data.get("amenities"):
                listing["amenities_str"] = ", ".join(graphql_data["amenities"][:15])
            else:
                listing["amenities_str"] = "pool (search filter)"
            listing["bedrooms"] = "N/A"
            listing["city"] = listing.get("title", "").replace("Home in ", "").replace("Villa in ", "") if " in " in listing.get("title", "") else "Bali"
            listing["details"] = graphql_data
        else:
            # Fallback: pyairbnb
            details = get_listing_details(listing["room_id"], config)
            listing["details"] = details
            listing["amenities_str"] = extract_amenities(details)
            listing["host_name"] = extract_host_name(details)
            listing["bedrooms"] = extract_bedrooms(details)
            listing["city"] = extract_city(details, listing)

        print(f"      [{i+1}/{len(listings)}] {listing['name'][:50]} | "
              f"host={listing['host_name'] or '?'} | "
              f"amenities={listing['amenities_str'][:60]}")
        time.sleep(1)  # Rate limit
    return listings


def extract_amenities(details: dict) -> str:
    """Extract amenities list from details response."""
    try:
        amens = details.get("amenities", [])
        if isinstance(amens, list) and amens:
            # Could be strings or dicts
            names = []
            for a in amens:
                if isinstance(a, str):
                    names.append(a)
                elif isinstance(a, dict):
                    names.append(a.get("name", a.get("title", str(a))))
            if names:
                return ", ".join(names[:15])
    except Exception:
        pass
    # Fallback: check highlights
    try:
        highlights = details.get("highlights", [])
        if isinstance(highlights, list) and highlights:
            names = [h.get("title", "") for h in highlights if isinstance(h, dict) and h.get("title")]
            if names:
                return ", ".join(names[:10])
    except Exception:
        pass
    return "pool (search filter)"


def extract_host_name(details: dict) -> str:
    """Extract host name from details."""
    try:
        host = details.get("host", {})
        if isinstance(host, dict):
            name = host.get("name", "")
            if name:
                return name
        # Try co_hosts
        co_hosts = details.get("co_hosts", [])
        if isinstance(co_hosts, list) and co_hosts:
            for ch in co_hosts:
                if isinstance(ch, dict) and ch.get("name"):
                    return ch["name"]
    except Exception:
        pass
    return ""


def extract_bedrooms(details: dict) -> str:
    """Extract bedroom count from details."""
    try:
        # pyairbnb may return room_type or person_capacity
        capacity = details.get("person_capacity", "")
        if capacity:
            return f"capacity {capacity}"
        # Try sub_description
        sub = details.get("sub_description", "")
        if sub:
            return str(sub)[:50]
    except Exception:
        pass
    return "N/A"


def extract_city(details: dict, listing: dict) -> str:
    """Extract city from details or listing."""
    try:
        # Check location_descriptions for area info
        locs = details.get("location_descriptions", [])
        if isinstance(locs, list) and locs:
            for loc in locs:
                if isinstance(loc, dict) and loc.get("title") == "Getting around":
                    content = loc.get("content", "")
                    # Often mentions the area name
                    if content:
                        return content.split(".")[0][:60]
    except Exception:
        pass
    # Fallback: extract from title (e.g. "Home in South Kuta")
    title = listing.get("title", "")
    if " in " in title:
        return title.split(" in ", 1)[1]
    return "Bali"


# ─── Step 4: LLM Message Generation ─────────────────────────────────────────

def generate_message(listing: dict) -> str:
    """Generate personalized host message using LLM."""
    host_name = listing.get("host_name", "") or ""
    host_greeting = f"Hi {host_name}!" if host_name else "Hi!"

    # Build context
    name = listing.get("name", "your villa")
    city = listing.get("city", "Bali")
    price = listing.get("price", 0)
    rating = listing.get("rating", 0)
    review_count = listing.get("review_count", 0)
    beds = listing.get("bedrooms", "N/A")
    amenities = listing.get("amenities_str", "pool, WiFi")
    has_gf = listing.get("has_guest_favorite", False)

    # Try LLM generation
    message = try_llm_generation(listing, host_greeting)
    if message:
        return message

    # Fallback: template-based (no LLM)
    return build_template_message(listing, host_greeting)


def try_llm_generation(listing: dict, host_greeting: str) -> str:
    """Try to generate message via Ollama Cloud API."""
    if not OLLAMA_URL or not OLLAMA_API_KEY:
        print("      LLM: No API key configured, using template fallback")
        return ""

    prompt = build_llm_prompt(listing, host_greeting)

    try:
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {OLLAMA_API_KEY}",
        }
        payload = {
            "model": OLLAMA_MODEL,
            "messages": [
                {"role": "system", "content": "You are a helpful assistant that writes booking inquiry messages for Airbnb hosts. Output only the message, no preamble, no quotes around it."},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "options": {"temperature": 0.7},
        }

        # Ollama Cloud uses OpenAI-compatible endpoint
        resp = requests.post(f"{OLLAMA_URL}/chat/completions", json=payload, headers=headers, timeout=60)
        resp.raise_for_status()
        data = resp.json()
        # OpenAI format: choices[0].message.content
        message = data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()

        if message and len(message) > 50:
            print(f"      LLM: Generated {len(message)} chars message")
            return message
        else:
            print(f"      LLM: Response too short ({len(message)} chars), using template")
            return ""
    except Exception as e:
        print(f"      LLM: Error: {e}, using template fallback")
        return ""


def build_llm_prompt(listing: dict, host_greeting: str) -> str:
    """Build LLM prompt with listing context and few-shot example."""
    name = listing.get("name", "your villa")
    city = listing.get("city", "Bali")
    price = listing.get("price", 0)
    rating = listing.get("rating", 0)
    review_count = listing.get("review_count", 0)
    beds = listing.get("bedrooms", "N/A")
    amenities = listing.get("amenities_str", "pool")
    has_gf = listing.get("has_guest_favorite", False)
    host_name = listing.get("host_name", "")

    # Use actual available dates
    check_in = listing.get("selected_check_in", "August 23")
    check_out = listing.get("selected_check_out", "August 25")
    # Format for human-readable message
    try:
        ci = datetime.strptime(check_in, "%Y-%m-%d")
        co = datetime.strptime(check_out, "%Y-%m-%d")
        dates_str = f"{ci.strftime('%B %-d')}-{co.strftime('%-d')}"
    except Exception:
        dates_str = "August 23-25"

    listing_context = f"""Listing details:
- Name: {name}
- Location: {city}, Bali
- Price: ${price}/night
- Rating: {rating}/5 ({review_count} reviews)
- Bedrooms: {beds}
- Key amenities: {amenities}
- Guest Favorite: {"Yes" if has_gf else "No"}
- Host name: {host_name or "Unknown"}
- Available dates: {dates_str}"""

    prompt = f"""Write a personalized Airbnb host inquiry message for a collaboration offer.

{listing_context}

The sender is Anna, a travel/fitness/beauty blogger offering a barter collaboration:
- 2 nights free stay in exchange for content (1 Reels + 5-7 Stories with tags)
- Target dates: {dates_str} (birthday celebration content)
- Tone: warm, professional, not pushy
- Length: 150-200 words
- Language: English

Reference example (DO NOT copy verbatim, adapt the tone and structure):

{FEW_SHOT_EXAMPLE}

Now write a NEW message for THIS specific listing. Personalize:
1. Use the host name if known: "{host_greeting}"
2. Reference something specific from the listing (name, location, amenities, or view)
3. Keep the same structure and offer, but make it feel written for THIS villa
4. Use the available dates: {dates_str}
5. Sign as "Anna"

Write only the message:"""

    return prompt


def build_template_message(listing: dict, host_greeting: str) -> str:
    """Fallback: generate message from template (no LLM)."""
    name = listing.get("name", "your villa")
    city = listing.get("city", "Bali")
    has_pool = "pool" in listing.get("amenities_str", "").lower()
    has_gf = listing.get("has_guest_favorite", False)
    rating = listing.get("rating", 0)
    review_count = listing.get("review_count", 0)

    # Personalized opening
    opening_options = []
    if has_gf:
        opening_options.append(f"I came across your stunning villa in {city} and I can see why it's a Guest Favorite!")
    if has_pool:
        opening_options.append(f"Your villa \"{name}\" in {city} with its beautiful pool caught my eye immediately.")
    if rating >= 4.9:
        opening_options.append(f"I noticed your villa in {city} has an outstanding {rating}/5 rating from {review_count} guests — that's incredibly impressive.")

    opening = opening_options[0] if opening_options else f"I came across your villa \"{name}\" in {city} and it looks absolutely beautiful."

    message = f"""{host_greeting}

{opening}

My name is Anna, and I run a travel, fitness, and beauty blog. I'd love to offer a collaboration with your villa in an exchange format: 2 nights of stay in return for a villa review Reels + a series of Stories with your account tag and location tag.

I'll present the villa not as an ad, but as an appealing travel experience — the atmosphere, the details, the location, and the feeling that makes people want to stay there. This kind of content can give you not only visual assets, but also new inquiries from people who are genuinely interested in Bali and premium stays.

What I can offer:
- 1 Reels with a full villa review.
- 5–7 Stories with account tag and location tag.
- Natural, non-pushy presentation.
- Optional content handover for your future use.

My ideal dates are August 23–25, since it's my birthday and I'd love to create beautiful celebratory content around it. I'm also happy to consider nearby dates if that works better for you.

If this sounds interesting, I'd be happy to share examples and discuss the details.

Thank you!
Anna"""

    return message


# ─── Availability Calendar ──────────────────────────────────────────────────

CALENDAR_URL = "https://api.airbnb.com/v2/homes_pdp_availability_calendar/"

# Date window for availability search (around target dates)
DATE_SEARCH_WINDOW = {
    "start": "2026-08-20",
    "end": "2026-08-31",
    "nights": 2,
    "target": "2026-08-23",  # preferred check-in
}


def fetch_availability_calendar(room_id: str, tokens: dict, month: int = 8, year: int = 2026) -> dict:
    """Fetch availability calendar from Airbnb API."""
    headers = {
        "Accept": "application/json",
        "X-Airbnb-API-Key": tokens["api_key"],
        "X-Airbnb-OAuth-Token": tokens["oauth_token"],
        "X-Airbnb-Device-ID": tokens["device_id"],
        "X-Airbnb-Currency": "USD",
        "X-Airbnb-Locale": "en",
        "User-Agent": "Airbnb/26.27 Name/GLOBAL_TRAVEL AppVersion/26.27 ReleaseStage/live iPhone/26.5.2 Type/Phone",
    }

    params = {
        "count": 3,
        "listing_id": room_id,
        "month": month,
        "year": year,
        "return_property_level_calendar_if_applicable": "true",
    }

    try:
        resp = requests.get(CALENDAR_URL, headers=headers, params=params, timeout=30)
        data = resp.json()
        return data.get("calendar_months", [])
    except Exception as e:
        print(f"      Calendar API error for {room_id}: {e}")
        return []


def find_available_dates(room_id: str, tokens: dict, window: dict = None) -> list:
    """Find available 2-night windows within the search window.
    Returns list of {check_in, check_out, min_nights} sorted by closeness to target date.
    """
    if window is None:
        window = DATE_SEARCH_WINDOW

    target = datetime.strptime(window["target"], "%Y-%m-%d")
    start = datetime.strptime(window["start"], "%Y-%m-%d")
    end = datetime.strptime(window["end"], "%Y-%m-%d")
    nights = window["nights"]

    months = fetch_availability_calendar(room_id, tokens, month=start.month, year=start.year)

    # Build day map
    all_days = {}
    for m in months:
        for d in m.get("days", []):
            date_str = d.get("date", "")
            try:
                dt = datetime.strptime(date_str, "%Y-%m-%d")
                all_days[dt] = d
            except Exception:
                pass

    # Find available windows
    available = []
    current = start
    while current + timedelta(days=nights) <= end:
        all_free = True
        min_nights_required = 1
        for n in range(nights):
            day = current + timedelta(days=n)
            day_data = all_days.get(day, {})
            if not day_data.get("available", False):
                all_free = False
                break
            mn = day_data.get("min_nights", 1)
            if mn > nights:
                all_free = False
                break
            min_nights_required = max(min_nights_required, mn)

        if all_free:
            check_in = current
            check_out = current + timedelta(days=nights)
            # Distance from target date
            distance = abs((check_in - target).days)
            available.append({
                "check_in": check_in.strftime("%Y-%m-%d"),
                "check_out": check_out.strftime("%Y-%m-%d"),
                "min_nights": min_nights_required,
                "distance_from_target": distance,
            })

        current += timedelta(days=1)

    # Sort by distance from target date
    available.sort(key=lambda x: x["distance_from_target"])
    return available


def get_best_available_dates(room_id: str, tokens: dict, window: dict = None) -> tuple:
    """Get best available dates for a listing.
    Returns (check_in_str, check_out_str, all_available_dates_list).
    """
    dates = find_available_dates(room_id, tokens, window)
    if dates:
        best = dates[0]
        return best["check_in"], best["check_out"], dates
    return None, None, []



def load_tokens() -> dict:
    """Load Airbnb API tokens."""
    if not TOKENS_PATH.exists():
        print("ERROR: Airbnb tokens not found at ~/.hermes/secrets/airbnb_tokens.json", file=sys.stderr)
        sys.exit(1)
    return json.loads(TOKENS_PATH.read_text())


def send_host_message(room_id: str, message: str, config: dict, tokens: dict) -> dict:
    """Send message to Airbnb host via API."""
    # Encode listing ID
    listing_encoded = base64.b64encode(f"StayListing:{room_id}".encode()).decode()

    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-Airbnb-API-Key": tokens["api_key"],
        "X-Airbnb-OAuth-Token": tokens["oauth_token"],
        "X-Airbnb-Device-ID": tokens["device_id"],
        "X-Airbnb-Currency": config["currency"],
        "X-Airbnb-Locale": "en",
        "User-Agent": "Airbnb/26.27 Name/GLOBAL_TRAVEL AppVersion/26.27 ReleaseStage/live iPhone/26.5.2 Type/Phone",
        "X-Airbnb-Supports-Airlock-V2": "true",
        "x-airbnb-graphql-platform": "ios",
    }

    body = {
        "extensions": {
            "persistedQuery": {
                "sha256Hash": CONTACT_HOST_HASH,
                "version": 1
            }
        },
        "operationName": "StaysContactHostInquiry",
        "operationType": "mutation",
        "variables": {
            "inquiryInputs": {
                "adults": config.get("adults", 1),
                "checkIn": config["check_in"],
                "checkOut": config["check_out"],
                "children": 0,
                "infants": 0,
                "pets": 0,
                "message": message,
                "stayListingId": listing_encoded
            },
            "sectionsInputs": {
                "adults": str(config.get("adults", 1)),
                "checkIn": config["check_in"],
                "checkOut": config["check_out"],
                "children": "0",
                "infants": "0",
                "pets": 0,
                "message": message
            }
        }
    }

    params = {"operationName": "StaysContactHostInquiry"}

    resp = requests.post(CONTACT_HOST_URL, headers=headers, json=body, params=params, timeout=30)

    # Parse response
    result = {
        "status_code": resp.status_code,
        "success": False,
        "thread_id": None,
        "error": None,
    }

    try:
        data = resp.json()
        begin = data.get("data", {}).get("beginInquiry", {})
        if begin:
            result["thread_id"] = begin.get("bessieThreadId")
            error = begin.get("error")
            if error:
                result["error"] = str(error.get("localizedTitle", error.get("debugMessage", str(error))))
                # Known non-fatal errors: dates unavailable, min nights
                err_lower = result["error"].lower()
                if "unavailable" in err_lower or "minimum" in err_lower or "below" in err_lower:
                    result["skip"] = True
            else:
                # Check for success sections
                sections = begin.get("presentation", {}).get("sections", {}).get("screens", [])
                for screen in sections:
                    placements = screen.get("sectionPlacements", [])
                    for p in placements:
                        details = p.get("sectionDetails", [])
                        for d in details:
                            if d.get("sectionId") == "CONTACT_HOST_SUCCESS_OVERVIEW":
                                result["success"] = True
                                break
        if not result["success"] and not result["error"]:
            # Check for GraphQL-level errors
            errs = data.get("errors", [])
            if errs:
                msg = errs[0].get("message", "Unknown error")
                result["error"] = msg
                # "Sorry, something went wrong" = listing not messageable
                if "something went wrong" in msg.lower():
                    result["skip"] = True
            else:
                result["error"] = f"Unexpected response: {resp.text[:300]}"
    except Exception as e:
        result["error"] = f"Parse error: {e}"

    return result


def log_sent_message(room_id: str, listing_name: str, message: str, result: dict):
    """Log sent message to JSONL."""
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "room_id": room_id,
        "listing_name": listing_name,
        "message_length": len(message),
        "message_preview": message[:200],
        "status_code": result["status_code"],
        "success": result["success"],
        "thread_id": result["thread_id"],
        "error": result["error"],
    }
    with open(SENT_LOG, "a") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")


# ─── Step 6: Telegram Notification ──────────────────────────────────────────

def send_telegram(text: str, parse_mode: str = "HTML"):
    """Send notification to Telegram."""
    if not TG_BOT_TOKEN:
        print(f"[TG] No bot token, skipping. Message preview:\n{text[:200]}")
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage",
            json={
                "chat_id": TG_CHAT_ID,
                "text": text,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            },
            timeout=20,
        )
        resp.raise_for_status()
        return True
    except Exception as e:
        print(f"[TG] Send failed: {e}", file=sys.stderr)
        return False


def build_tg_report(listings: list, messages: list, send_results: list, dry_run: bool) -> str:
    """Build Telegram report message."""
    mode = "🔍 DRY RUN" if dry_run else "✅ SENT"
    report = f"🏖 <b>[Airbnb] Villa Outreach — {mode}</b>\n\n"
    report += f"<b>Search:</b> Bali | Aug 23-24 | $500+ | Pool\n"
    report += f"<b>Found:</b> {len(listings)} villas\n"

    if send_results:
        sent = sum(1 for r in send_results if r["success"])
        failed = len(send_results) - sent
        report += f"<b>Messages sent:</b> {sent} ✅ | {failed} ❌\n\n"
    else:
        report += f"<b>Messages generated:</b> {len(messages)}\n\n"

    for i, (listing, msg, result) in enumerate(zip(listings, messages, send_results or [{}]*len(listings))):
        name = listing.get("name", "?")[:40]
        price = listing.get("price", 0)
        rating = listing.get("rating", 0)
        reviews = listing.get("review_count", 0)
        url = listing.get("url", "")
        gf = " ⭐" if listing.get("has_guest_favorite") else ""

        status = ""
        if result:
            if result.get("success"):
                status = " ✅"
            else:
                status = f" ❌ ({result.get('error', 'unknown')[:30]})"

        report += f"<b>{i+1}.</b> <a href=\"{url}\">{name}</a>{gf}{status}\n"
        report += f"   ${price}/night | ⭐ {rating} ({reviews} reviews)\n"

    report += f"\n<i>{datetime.now().strftime('%Y-%m-%d %H:%M')}</i>"
    return report


# ─── Main ────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Airbnb Villa Search & Host Outreach")
    parser.add_argument("--dry-run", action="store_true", help="Generate messages but don't send")
    parser.add_argument("--max-results", type=int, default=None, help="Max results to process")
    parser.add_argument("--skip-search", action="store_true", help="Use cached search results")
    parser.add_argument("--no-details", action="store_true", help="Skip get_details (faster, less personalization)")
    args = parser.parse_args()

    # Override max_results
    if args.max_results:
        FILTER_CONFIG["max_results"] = args.max_results

    # Step 1: Search
    if args.skip_search and RESULTS_CACHE.exists():
        print("[1/6] Using cached search results")
        results = json.loads(RESULTS_CACHE.read_text())
    else:
        results = search_villas(SEARCH_CONFIG)
        # Cache results
        RESULTS_CACHE.write_text(json.dumps(results, ensure_ascii=False, indent=2))

    if not results:
        print("No results found. Exiting.")
        return

    # Step 2: Filter
    filtered = filter_results(results, FILTER_CONFIG)
    if not filtered:
        print("No listings passed filter. Exiting.")
        return

    # Step 3: Enrich with details
    if not args.no_details:
        filtered = enrich_listings(filtered, SEARCH_CONFIG)
    else:
        print("[3/6] Skipping details (--no-details)")
        for f in filtered:
            f["amenities_str"] = "pool (search filter)"
            f["host_name"] = ""
            f["bedrooms"] = "N/A"
            f["city"] = f["title"].replace("Home in ", "").replace("Villa in ", "") if " in " in f.get("title","") else "Bali"
            f["details"] = {}

    # Step 4: Check availability & Generate messages
    print(f"[4/6] Checking availability & generating personalized messages...")
    messages = []
    date_info_list = []
    tokens_for_availability = None
    if not args.dry_run or True:  # Always check availability
        try:
            tokens_for_availability = load_tokens()
        except Exception:
            pass

    for i, listing in enumerate(filtered):
        # Check calendar for available dates
        check_in = SEARCH_CONFIG["check_in"]
        check_out = SEARCH_CONFIG["check_out"]
        available_dates = []

        if tokens_for_availability:
            best_in, best_out, all_dates = get_best_available_dates(
                listing["room_id"], tokens_for_availability, DATE_SEARCH_WINDOW
            )
            if best_in:
                check_in = best_in
                check_out = best_out
                available_dates = all_dates
                listing["available_dates"] = [d["check_in"] for d in all_dates[:5]]
                listing["selected_check_in"] = check_in
                listing["selected_check_out"] = check_out
                print(f"      [{i+1}/{len(filtered)}] {listing['name'][:40]} | "
                      f"dates: {check_in}→{check_out} ({len(all_dates)} options)")
            else:
                listing["available_dates"] = []
                listing["selected_check_in"] = None
                listing["selected_check_out"] = None
                print(f"      [{i+1}/{len(filtered)}] {listing['name'][:40]} | "
                      f"❌ no availability in Aug 20-31")
                messages.append(None)  # Will be skipped
                date_info_list.append(None)
                continue
        else:
            listing["selected_check_in"] = check_in
            listing["selected_check_out"] = check_out

        date_info_list.append({
            "check_in": check_in,
            "check_out": check_out,
            "available_dates": available_dates,
        })

        # Generate message with actual dates
        msg = generate_message(listing)
        messages.append(msg)
        print(f"      [{i+1}/{len(filtered)}] {listing['name'][:40]} | {len(msg)} chars | "
              f"dates: {check_in}→{check_out}")

    # Step 5: Send messages (skip listings with no availability)
    send_results = []
    if args.dry_run:
        print("[5/6] DRY RUN — messages not sent")
        # Print first message as sample
        first_valid = next((m for m in messages if m), None)
        if first_valid:
            print(f"\n{'='*60}")
            print(f"SAMPLE MESSAGE (first available listing):\n{'='*60}")
            print(first_valid)
            print(f"{'='*60}\n")
    else:
        tokens = load_tokens()
        sent_count = 0
        skipped_count = 0
        for i, (listing, msg, date_info) in enumerate(zip(filtered, messages, date_info_list)):
            if msg is None or date_info is None:
                print(f"      [{i+1}/{len(filtered)}] ⏭ Skipped (no availability)")
                send_results.append({"success": False, "skip": True, "error": "No availability", "thread_id": None, "status_code": 0})
                skipped_count += 1
                continue

            print(f"      [{i+1}/{len(filtered)}] Sending to {listing['name'][:40]} "
                  f"(dates: {date_info['check_in']}→{date_info['check_out']})...")

            # Use actual available dates for the message
            send_config = {**SEARCH_CONFIG,
                           "check_in": date_info["check_in"],
                           "check_out": date_info["check_out"]}

            result = send_host_message(listing["room_id"], msg, send_config, tokens)
            send_results.append(result)
            log_sent_message(listing["room_id"], listing["name"], msg, result)

            if result["success"]:
                sent_count += 1
                print(f"            ✅ Sent! Thread ID: {result['thread_id']}")
            elif result.get("skip"):
                skipped_count += 1
                print(f"            ⏭ Skipped: {result['error'][:80]}")
            else:
                print(f"            ❌ Failed: {result['error'][:80]}")

            # Rate limit: 20 seconds between messages (Airbnb airlock triggers on rapid sends)
            if i < len(filtered) - 1:
                time.sleep(20)

        print(f"\n      Summary: {sent_count} sent ✅ | {skipped_count} skipped ⏭ | "
              f"{len(filtered) - sent_count - skipped_count} failed ❌")

    # Step 6: Telegram notification
    print("[6/6] Sending Telegram report...")
    report = build_tg_report(filtered, messages, send_results, args.dry_run)
    send_telegram(report)

    # Save final results
    final = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "search_config": SEARCH_CONFIG,
        "filter_config": FILTER_CONFIG,
        "total_found": len(results),
        "total_filtered": len(filtered),
        "dry_run": args.dry_run,
        "listings": filtered,
        "messages": messages,
        "send_results": send_results,
    }
    output_path = DATA_DIR / f"outreach_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
    output_path.write_text(json.dumps(final, ensure_ascii=False, indent=2))
    print(f"\nDone! Results saved to {output_path}")


if __name__ == "__main__":
    main()