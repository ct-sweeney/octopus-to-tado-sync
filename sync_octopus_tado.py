import argparse
import asyncio
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_FLOOR
from zoneinfo import ZoneInfo
from urllib.parse import quote


import requests
from playwright.async_api import async_playwright
from PyTado.interface import Tado
from requests.auth import HTTPBasicAuth




def call_tado_method(tado, *method_names, **kwargs):
    """Call the first available Tado client method from a list of candidates."""
    for method_name in method_names:
        method = getattr(tado, method_name, None)
        if callable(method):
            return method(**kwargs)


    raise AttributeError(
        f"None of the Tado methods exist on the client: {', '.join(method_names)}"
    )




def parse_api_date(value):
    """Parse a date or datetime value from Octopus/Tado API responses."""
    if value is None:
        return None


    if isinstance(value, datetime):
        return value.date()


    if isinstance(value, date):
        return value


    if isinstance(value, str):
        normalized_value = value.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized_value).date()


    raise TypeError(f"Unsupported date value: {value!r}")




def format_api_date(value):
    """Format a date-like value as YYYY-MM-DD."""
    return parse_api_date(value).isoformat()




def fetch_paginated_results(url, api_key):
    """Fetch all results from a paginated Octopus endpoint."""
    results = []


    while url:
        response = requests.get(url, auth=HTTPBasicAuth(api_key, ""), timeout=30)


        if response.status_code != 200:
            raise RuntimeError(
                "Failed to retrieve data from Octopus. "
                f"Status code: {response.status_code}, Message: {response.text}"
            )


        payload = response.json()
        results.extend(payload.get("results", []))
        url = payload.get("next")


    return results




def get_octopus_account_details(api_key, account_number):
    """Retrieve Octopus account details, including active meter agreements."""
    url = f"https://api.octopus.energy/v1/accounts/{account_number}/"
    response = requests.get(url, auth=HTTPBasicAuth(api_key, ""), timeout=30)


    if response.status_code != 200:
        raise RuntimeError(
            "Failed to retrieve Octopus account details. "
            f"Status code: {response.status_code}, Message: {response.text}"
        )


    return response.json()




def derive_product_code_from_tariff_code(tariff_code):
    """Infer the Octopus product code from a tariff code."""
    parts = tariff_code.split("-")
    if len(parts) <= 2:
        return tariff_code


    product_parts = parts[2:]
    if product_parts and len(product_parts[-1]) == 1 and product_parts[-1].isalpha():
        product_parts = product_parts[:-1]


    return "-".join(product_parts)




def get_octopus_gas_agreements(account_details, mprn, gas_serial_number):
    """Extract matching gas agreements from Octopus account details."""
    matching_agreements = []


    for property_info in account_details.get("properties", []):
        for gas_meter_point in property_info.get("gas_meter_points", []):
            meter_point_mprn = gas_meter_point.get("mprn")
            if mprn and meter_point_mprn != mprn:
                continue


            meters = gas_meter_point.get("meters", [])
            if gas_serial_number:
                serial_numbers = {
                    meter.get("serial_number") or meter.get("serialNumber")
                    for meter in meters
                }
                serial_numbers.discard(None)
                if serial_numbers and gas_serial_number not in serial_numbers:
                    continue


            matching_agreements.extend(gas_meter_point.get("agreements", []))


    return matching_agreements




def get_octopus_standard_unit_rates(api_key, product_code, tariff_code):
    """Retrieve all unit-rate periods for a gas tariff."""
    encoded_tariff_code = quote(tariff_code, safe="")
    url = (
        f"https://api.octopus.energy/v1/products/{product_code}/gas-tariffs/"
        f"{encoded_tariff_code}/standard-unit-rates/"
    )
    return fetch_paginated_results(url, api_key)




def build_octopus_tariff_periods(agreement, unit_rates):
    """Convert Octopus unit-rate records into Tado-friendly tariff periods."""
    agreement_start = parse_api_date(agreement.get("valid_from")) or date.min
    agreement_end = parse_api_date(agreement.get("valid_to"))


    raw_periods = []
    for rate in unit_rates:
        tariff_pence = rate.get("value_inc_vat")
        rate_start = parse_api_date(rate.get("valid_from"))


        if tariff_pence is None or rate_start is None:
            continue


        start_date = max(agreement_start, rate_start)
        if agreement_end is not None and start_date > agreement_end:
            continue


        raw_periods.append(
            {
                "start_date": start_date,
                "tariff_pence_per_kwh": tariff_pence,
                "unit": "kWh",
            }
        )


    raw_periods.sort(key=lambda period: period["start_date"])


    merged_periods = []
    for period in raw_periods:
        if merged_periods and merged_periods[-1]["start_date"] == period["start_date"]:
            merged_periods[-1] = period
            continue


        if (
            merged_periods
            and merged_periods[-1]["tariff_pence_per_kwh"]
            == period["tariff_pence_per_kwh"]
        ):
            continue


        merged_periods.append(period)


    for index, period in enumerate(merged_periods):
        end_date = None
        if index + 1 < len(merged_periods):
            end_date = merged_periods[index + 1]["start_date"] - timedelta(days=1)
        elif agreement_end is not None:
            end_date = agreement_end


        period["end_date"] = end_date


    return merged_periods




def get_tado_last_tariff_checkpoint(tado):
    """Return the most recent tariff start date stored in Tado, if any."""
    try:
        tariff_data = call_tado_method(tado, "get_eiq_tariffs", "getEIQTariffs")


        if isinstance(tariff_data, dict):
            tariffs = tariff_data.get("tariffs", [])
        elif isinstance(tariff_data, list):
            tariffs = tariff_data
        else:
            tariffs = []


        latest_start_date = None
        for tariff in tariffs:
            start_value = (
                tariff.get("startDate")
                or tariff.get("start_date")
                or tariff.get("date")
                or tariff.get("fromDate")
                or tariff.get("from_date")
            )


            if not start_value:
                continue


            start_date = parse_api_date(start_value)
            if latest_start_date is None or start_date > latest_start_date:
                latest_start_date = start_date


        if latest_start_date is not None:
            print(f"Last Tado tariff starts on: {latest_start_date.isoformat()}")


        return latest_start_date
    except Exception as e:
        print(f"Could not retrieve Tado tariff history: {e}")
        return None




def discover_octopus_tariff_periods(
    api_key, account_number, mprn, gas_serial_number, since_date=None
):
    """Discover Octopus gas tariff periods that should be sent to Tado."""
    account_details = get_octopus_account_details(api_key, account_number)
    agreements = get_octopus_gas_agreements(account_details, mprn, gas_serial_number)


    if not agreements:
        raise RuntimeError(
            "No matching gas agreements found in Octopus account details for the "
            "provided MPRN / gas serial number."
        )


    periods_to_sync = []
    sorted_agreements = sorted(
        agreements,
        key=lambda agreement: parse_api_date(agreement.get("valid_from")) or date.min,
    )


    for agreement in sorted_agreements:
        tariff_code = agreement.get("tariff_code") or agreement.get("tariffCode")
        if not tariff_code:
            continue


        product_code = agreement.get("product_code") or derive_product_code_from_tariff_code(
            tariff_code
        )
        unit_rates = get_octopus_standard_unit_rates(api_key, product_code, tariff_code)
        agreement_periods = build_octopus_tariff_periods(agreement, unit_rates)


        for period in agreement_periods:
            if since_date is not None and period["start_date"] <= since_date:
                continue
            periods_to_sync.append(period)


    periods_to_sync.sort(key=lambda period: period["start_date"])
    return periods_to_sync




def sync_octopus_tariffs_to_tado(
    tado, api_key, account_number, mprn, gas_serial_number
):
    """Sync missing Octopus gas tariff periods into Tado Energy IQ."""
    last_tado_tariff_start = get_tado_last_tariff_checkpoint(tado)
    tariff_periods = discover_octopus_tariff_periods(
        api_key,
        account_number,
        mprn,
        gas_serial_number,
        since_date=last_tado_tariff_start,
    )


    if not tariff_periods:
        print("No Octopus tariff changes need to be synced to Tado")
        return []


    synced_periods = []
    for period in tariff_periods:
        payload = {
            "from_date": format_api_date(period["start_date"]),
            "tariff": period["tariff_pence_per_kwh"] / 100,
            "unit": period["unit"],
        }


        if period["end_date"] is not None:
            payload["to_date"] = format_api_date(period["end_date"])
            payload["is_period"] = True
        else:
            payload["is_period"] = False


        result = call_tado_method(tado, "set_eiq_tariff", "setEIQTariff", **payload)
        print(f"Synced tariff period to Tado: {payload} -> {result}")
        synced_periods.append(payload)


    return synced_periods




def _get_tado_readings(tado):
    """Do not treat an API error as an empty history and initialise again."""
    payload = call_tado_method(tado, "get_eiq_meter_readings", "getEIQMeterReadings")
    if not isinstance(payload, dict) or not isinstance(payload.get("readings"), list):
        raise RuntimeError("Unexpected Tado readings response; no update sent")
    readings = payload["readings"]
    for item in readings:
        if item.get("reading") is None or not item.get("date"):
            raise RuntimeError("Invalid Tado reading; no update sent")
    return sorted(readings, key=lambda item: parse_api_date(item["date"]))

def get_tado_last_meter_reading(tado):
    readings = _get_tado_readings(tado)
    if not readings:
        return None, None
    latest = readings[-1]
    return Decimal(str(latest["reading"])), latest["date"]




def get_consumption_since_date(api_key, mprn, gas_serial_number, since_datetime, allow_leading_missing=False):
    """Return (m3, last complete day), stopping before gaps, never skipping them."""
    start_day = parse_api_date(since_datetime) + timedelta(days=1)
    today = datetime.now(ZoneInfo("Europe/London")).date()
    if start_day >= today:
        return Decimal("0"), None
    if (today - start_day).days > 730:
        raise RuntimeError("Reference is over two years old; establish a newer verified reference.")
    local_zone = ZoneInfo("Europe/London")
    def boundary(day):
        return datetime.combine(day, datetime.min.time(), local_zone).astimezone(timezone.utc)
    begin, end = boundary(start_day), boundary(today)
    url = (f"https://api.octopus.energy/v1/gas-meter-points/{mprn}/meters/"
           f"{gas_serial_number}/consumption/")
    # Raw half-hours let us detect partial days hidden by daily aggregation.
    params = {"period_from": begin.isoformat(), "period_to": end.isoformat(),
              "order_by": "period", "page_size": 25000}
    slots, pages = {}, set()
    while url:
        if url in pages:
            raise RuntimeError("Repeated Octopus pagination URL")
        pages.add(url)
        response = requests.get(url, auth=HTTPBasicAuth(api_key, ""), params=params, timeout=60)
        response.raise_for_status()
        payload = response.json(parse_float=Decimal)
        for item in payload["results"]:
            a = datetime.fromisoformat(item["interval_start"].replace("Z", "+00:00"))
            b = datetime.fromisoformat(item["interval_end"].replace("Z", "+00:00"))
            if a.tzinfo is None or b.tzinfo is None:
                raise RuntimeError("Octopus timestamp has no timezone")
            a, b = a.astimezone(timezone.utc), b.astimezone(timezone.utc)
            if b <= begin or a >= end:
                continue
            if a < begin or b > end or b - a != timedelta(minutes=30) or a.minute not in (0, 30) or a.second or a.microsecond:
                raise RuntimeError(f"Unexpected Octopus interval: {a} to {b}")
            if a in slots:
                raise RuntimeError(f"Duplicate Octopus interval: {a}")
            value = Decimal(str(item["consumption"]))
            if not value.is_finite() or value < 0:
                raise RuntimeError(f"Invalid Octopus consumption: {a}")
            slots[a] = value
        url, params = payload.get("next"), None
    daily = {}
    day = start_day
    while day < today:
        cursor, stop, expected = boundary(day), boundary(day + timedelta(days=1)), []
        while cursor < stop:
            expected.append(cursor)
            cursor += timedelta(minutes=30)
        if all(slot in slots for slot in expected):
            daily[day] = sum((slots[slot] for slot in expected), Decimal("0"))
        day += timedelta(days=1)
    if allow_leading_missing:
        if not daily:
            print("No complete Octopus day available yet; skipping normally and retrying next run.")
            return Decimal("0"), None
        # Empty Tado history: use the most recent contiguous complete run in the
        # recent window. Its cumulative starting offset is arbitrary.
        latest = max(daily)
        first = latest
        while first - timedelta(days=1) in daily:
            first -= timedelta(days=1)
        total = sum((value for day, value in daily.items() if first <= day <= latest), Decimal("0"))
        print(f"Initialising synthetic m3 reading from complete days {first} through {latest}; no historical backfill.")
        return total, latest
    total, through, day = Decimal("0"), None, start_day
    while day < today and day in daily:
        total += daily[day]
        through = day
        day += timedelta(days=1)
    if day < today:
        later = any(available > day for available in daily)
        print(f"Waiting for missing/incomplete Octopus day {day}. "
              + ("Later days exist; this gap blocks further progress until filled. " if later else "Recent data may still be arriving. ")
              + "The next scheduled run will retry; missing usage is never treated as zero.")
    if through:
        print(f"Complete Octopus consumption available through {through}")
    return total, through


def get_meter_reading_total_consumption(api_key, mprn, gas_serial_number, tado=None):
    """Return (precise cumulative m3, actual end date) from a stable reference."""
    readings = _get_tado_readings(tado) if tado is not None else []
    if readings:
        anchor = readings[0]
        # Tado stores integer API readings as hundredths of m3 (e.g. 23100 = 231.00 m3)
        reference = Decimal(str(anchor["reading"])) / Decimal("100")
        reference_day = parse_api_date(anchor["date"])
        print(f"Recalculating from saved m3 reference dated {reference_day} ({reference} m3)")
    else:
        reference_day = datetime.now(ZoneInfo("Europe/London")).date() - timedelta(days=31)
        reference = Decimal("0")
        print("No Tado history: finding recent complete data in the last 30 days")
    delta, through = get_consumption_since_date(api_key, mprn, gas_serial_number, reference_day,
                                               allow_leading_missing=not readings)
    return reference + delta, through





async def browser_login(url, username, password):


    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True
        )  # Set to True if you don't want a browser window
        context = await browser.new_context()
        page = await context.new_page()


        await page.goto(url)


        # Click the "Submit" button before login
        await page.wait_for_selector('text="Submit"', timeout=5000)
        await page.click('text="Submit"')


        # Wait for the login form to appear
        await page.wait_for_selector('input[name="loginId"]')


        # Replace with actual selectors for your site
        await page.fill('input[id="loginId"]', username)
        await page.fill('input[name="password"]', password)


        await page.click('button.c-btn--primary:has-text("Sign in")')


        # Optionally take a screenshot
        await page.screenshot(path="screenshot.png")


        await page.wait_for_selector(
            ".text-center.message-screen.b-bubble-screen__spaced", timeout=10000
        )


        # Take a screenshot (optional)
        await page.screenshot(path="after-message.png")
        await browser.close()




def tado_login(username, password):
    tado = Tado(token_file_path="/tmp/tado_refresh_token")


    status = tado.device_activation_status()


    if status == "PENDING":
        url = tado.device_verification_url()


        asyncio.run(browser_login(url, username, password))


        tado.device_activation()


        status = tado.device_activation_status()


    if status == "COMPLETED":
        print("Login successful")
    else:
        print(f"Login status is {status}")


    return tado




def send_reading_to_tado(username, password, reading):
    send_reading_to_tado_client(tado_login(username, password), reading)

def send_reading_to_tado_client(tado, reading, reading_date=None):
    if reading_date is None:
        reading_date = (datetime.now(ZoneInfo("Europe/London")).date() - timedelta(days=1)).isoformat()
    # Multiply by 100 so Tado's hundredths-of-m3 parser records exact 0.01 m3 precision
    formatted_reading = int((Decimal(str(reading)) * Decimal("100")).to_integral_value(rounding=ROUND_FLOOR))
    result = call_tado_method(
        tado,
        "set_eiq_meter_readings",
        "setEIQMeterReadings",
        reading=formatted_reading,
        date=reading_date,
    )
    print(f"Tado m3 reading submission response: {result}")

def parse_args():
    """
    Parses command-line arguments for Tado and Octopus API credentials and meter details.
    """
    parser = argparse.ArgumentParser(
        description="Tado and Octopus API Interaction Script"
    )


    # Tado API arguments
    parser.add_argument("--tado-email", required=True, help="Tado account email")
    parser.add_argument("--tado-password", required=True, help="Tado account password")


    # Octopus API arguments
    parser.add_argument(
        "--mprn",
        required=True,
        help="MPRN (Meter Point Reference Number) for the gas meter",
    )
    parser.add_argument(
        "--gas-serial-number", required=True, help="Gas meter serial number"
    )
    parser.add_argument("--octopus-api-key", required=True, help="Octopus API key")
    parser.add_argument(
        "--octopus-account-number",
        default=os.getenv("OCTOPUS_ACCOUNT_NUMBER"),
        help=(
            "Octopus account number. Required when --update-tariff is enabled; "
            "can also be supplied via OCTOPUS_ACCOUNT_NUMBER."
        ),
    )
    parser.add_argument(
        "--update-tariff",
        action="store_true",
        help="Also sync Octopus gas tariff periods to Tado Energy IQ.",
    )


    return parser.parse_args()


def main():
    args = parse_args()
    tado = tado_login(args.tado_email, args.tado_password)
    last_reading, last_date = get_tado_last_meter_reading(tado)
    yesterday = datetime.now(ZoneInfo("Europe/London")).date() - timedelta(days=1)

    if last_date and parse_api_date(last_date) >= yesterday:
        print("Tado already has a reading for yesterday or later; nothing to send.")
    else:
        total, reading_day = get_meter_reading_total_consumption(
            args.octopus_api_key, args.mprn, args.gas_serial_number, tado=tado
        )
        if reading_day is None or (last_date and reading_day <= parse_api_date(last_date)):
            print("No newer complete consumption available. Skipping successfully; next run will retry.")
        else:
            scaled_units = (total * Decimal("100")).to_integral_value(rounding=ROUND_FLOOR)
            if last_reading is not None and scaled_units <= last_reading:
                print("No new 0.01 m3 to submit; fractions will be recovered by recalculation.")
            else:
                send_reading_to_tado_client(tado, total, reading_day.isoformat())

    if args.update_tariff:
        if not args.octopus_account_number:
            print("Tariff sync requires --octopus-account-number")
        else:
            sync_octopus_tariffs_to_tado(
                tado,
                args.octopus_api_key,
                args.octopus_account_number,
                args.mprn,
                args.gas_serial_number,
            )





if __name__ == "__main__":
    main()
