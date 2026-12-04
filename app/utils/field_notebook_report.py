import datetime
import logging
import os

from fastapi import HTTPException
from geopy.geocoders import Nominatim

from core import settings
from schemas import IrrigationOperation, FertilizationOperation, CropProtectionOperation
from schemas.compost import CropObservation
from utils import decode_dates_filters, notify_stress_test_callback
from utils.json_handler import make_get_request
from utils.report_context import (
    Names, ParcelContext, farm_and_parcel, fc_list, irrigation_system_text, load_parcel,
)
from utils.report_style import (
    DASH, MONTHS, LocalTime, ReportPDF, day, amount, as_datetime, day_long, field_total, hectares_text, number,
    period_text, plain, span, unit_text,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

geolocator = Nominatim(user_agent="reporting_open_agri_app", timeout=5)

# Farm Calendar's crop season records (activity types 15-18). An older Farm Calendar without them gives
# empty lists, and the notebook simply has no crop season section then.
SEASON_LISTS = (
    ("start_cultivation", "start"),
    ("crop_planting", "planting"),
    ("crop_harvest", "harvest"),
    ("end_cultivation", "end"),
)


def _fetch_list(url_key: str, token: str, params: dict) -> list:
    """Generic list fetch from farmcalendar. Returns [] on any failure."""
    result = make_get_request(
        url=f"{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS[url_key]}",
        token=token,
        params=params,
    )
    return result if isinstance(result, list) else []


def _base_params(parcel_id: str, from_date, to_date) -> dict:
    params = {"format": "json"}
    if parcel_id:
        params["parcel"] = parcel_id
    decode_dates_filters(params, from_date, to_date)
    return params


def _number(value) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _season_entries(season_records: dict | None, clock: LocalTime) -> list[dict]:
    entries = []
    for kind, records in (season_records or {}).items():
        for r in records or []:
            if not isinstance(r, dict):
                continue
            entries.append({
                "kind": kind,
                "start": clock(as_datetime(r.get("hasStartDatetime"))),
                "end": clock(as_datetime(r.get("hasEndDatetime"))),
                "title": r.get("title") or "",
                "details": r.get("details") or "",
                "by": r.get("responsibleAgent") or "",
                "crop": r.get("hasAgriCrop"),
                "area_m2": _number(r.get("hasArea")),
                "applied": r.get("hasAppliedAmount") or None,
                "produced": r.get("productionAmount") or None,
                "planting_from": r.get("plantingFrom") or "",
                "season": r.get("cultivationSeason") or "",
            })
    entries.sort(key=lambda e: e["start"] or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc))
    return entries


def _date_or_text(value):
    """A date typed as 2026-03-01 is shown as 1 Mar 2026; anything else as typed."""
    if not value:
        return value
    try:
        return day(datetime.date.fromisoformat(str(value).strip()[:10]))
    except ValueError:
        return plain(value)


def _from_seed(entry: dict) -> bool:
    return (entry.get("planting_from") or "seed").strip().lower() in ("seed", "seeds", "sowing")


def _when_cell(start, end, now, with_times=True) -> str:
    text = span(start, end, with_times=with_times)
    if start and start > now:
        text += "\nPlanned"
    return text


def _needs(pdf: ReportPDF, rows: list, widths) -> float:
    """Space to keep free under a section title: the whole table when it fits on a page, else a few rows."""
    if not rows:
        return 30
    height = pdf.table_height(rows, widths) + 12
    return height if height < 200 else 60


def _table_section(pdf: ReportPDF, title: str, kind: str, count_text: str, headings: list, rows: list,
                   widths, aligns, empty_text: str, note: str | None = None) -> None:
    """A section title, then its table (kept with the title when short) or a box saying there is nothing."""
    pdf.section(title, kind, count_text if rows else "", needs=_needs(pdf, rows, widths) if rows else 26)
    if not rows:
        pdf.nothing(empty_text)
        return
    pdf.data_table(headings, rows, widths, aligns)
    if note:
        pdf.note(note)


def _season_row(e: dict, ha: float, names: Names, several_crops: bool, now) -> list[str]:
    what = {"start": "Start of cultivation", "end": "End of cultivation", "harvest": "Harvest"}.get(e["kind"])
    if e["kind"] == "planting":
        what = "Sowing" if _from_seed(e) else "Planting" + (f" ({e['planting_from'].lower()})" if e["planting_from"] else "")
    lines = [f"**{what}**"]
    title = plain(e["title"])
    if title and not title.lower().startswith(what.lower().split(" (")[0]):
        lines.append(title)
    if e["season"]:
        lines.append(f"Season {e['season'].replace('-', chr(0x2013))}")
    if several_crops and e["crop"]:
        crop = names.crop(e["crop"])
        if crop:
            lines.append(crop)
    if e["details"]:
        lines.append(plain(e["details"]))
    area_ha = (e["area_m2"] or 0) / 10000 or ha
    quantity = DASH
    if e["applied"]:
        value, unit = e["applied"].get("numericValue"), e["applied"].get("unit")
        quantity = f"**{amount(value, unit)}**"
        total = field_total(value, unit, area_ha)
        if total:
            quantity += f"\n{total} in all"
    elif e["produced"]:
        value, unit = e["produced"].get("hasValue", e["produced"].get("numericValue")), e["produced"].get("unit")
        quantity = f"**{amount(value, unit)}**"
        if area_ha and _number(value) is not None and unit and "/" not in unit:
            quantity += f"\n{number(_number(value) / area_ha)} {unit_text(unit)}/ha"
    return [_when_cell(e["start"], e["end"], now, with_times=False), "\n".join(lines), quantity, plain(e["by"]) or DASH]


def create_field_notebook_pdf(
    parcel_id: str,
    token: str,
    from_date=None,
    to_date=None,
    irrigation_ops: list = None,
    fertilization_ops: list = None,
    pesticide_ops: list = None,
    observations: list = None,
    crops: list = None,
    cert_type: str = None,
    cert_number: str = None,
    cert_issuing_body: str = None,
    cert_issue_date: str = None,
    cert_expiry_date: str = None,
    cert_notes: str = None,
    include_irrigation: bool = True,
    include_fertilization: bool = True,
    include_pesticides: bool = True,
    include_observations: bool = True,
    season_records: dict = None,
    report_id: str = None,
    parcel: ParcelContext = None,
) -> ReportPDF:
    irrigation_ops = irrigation_ops or []
    fertilization_ops = fertilization_ops or []
    pesticide_ops = pesticide_ops or []
    observations = observations or []

    ctx = parcel or (load_parcel(parcel_id, token, geolocator) if parcel_id else None)
    if ctx and not ctx.crops and crops:
        ctx.crops = crops
    clock = ctx.clock if ctx else LocalTime()
    ha = ctx.hectares if ctx else 0.0
    names = Names(token)
    now = datetime.datetime.now(datetime.timezone.utc)
    season = _season_entries(season_records, clock)

    def start_of(op):
        return clock(op.hasStartDatetime) if op.hasStartDatetime else None

    def obs_time(o):
        return clock(o.hasStartDatetime or o.phenomenonTime)

    def by_start(items, key):
        return sorted(items, key=lambda x: key(x) or datetime.datetime.min.replace(tzinfo=datetime.timezone.utc))

    pesticide_ops = by_start(pesticide_ops, start_of) if include_pesticides else []
    fertilization_ops = by_start(fertilization_ops, start_of) if include_fertilization else []
    irrigation_ops = by_start(irrigation_ops, start_of) if include_irrigation else []
    observations = by_start(observations, obs_time) if include_observations else []

    pdf = ReportPDF("Field notebook", report_id=report_id, created=clock.today())
    pdf.add_page()

    starts = [e["start"] for e in season if e["start"]]
    starts += [start_of(o) for o in pesticide_ops + fertilization_ops + irrigation_ops if o.hasStartDatetime]
    starts += [obs_time(o) for o in observations if obs_time(o)]
    period = period_text(from_date, to_date, today=clock.today())
    if starts and not from_date:
        period += f" (the first is from {day_long(min(starts))})"
    pdf.title_block(ctx.title if ctx else "All parcels", ctx.subtitle if ctx else "",
                    [f"{period}. Times are {clock.label}."])

    # key figures
    done_plantings = [e for e in season if e["kind"] == "planting" and e["start"] and e["start"] <= now]
    done_harvests = [e for e in season if e["kind"] == "harvest" and e["start"] and e["start"] <= now and e["produced"]]
    tiles = []
    if ctx and ctx.area_m2:
        tiles.append(("Field area", hectares_text(ctx.area_m2), f"{ctx.area_m2:,.0f} m²"))
    if ctx and ctx.crops:
        first = ctx.crops[0]
        species = first.get("cropSpecies") or {}
        variety = species.get("variety")
        sub = f"Variety {variety}" if variety else ""
        if len(ctx.crops) > 1:
            sub = f"and {len(ctx.crops) - 1} more"
        tiles.append(("Crop", first.get("name") or species.get("name") or DASH, sub))
    if done_plantings:
        p = done_plantings[-1]
        rate = amount(p["applied"].get("numericValue"), p["applied"].get("unit")) if p["applied"] else ""
        label = "Sown" if _from_seed(p) else "Planted"
        tiles.append((label, span(p["start"], p["end"]), rate))
    else:
        tiles.append(("Sown", "Not recorded", ""))
    if done_harvests:
        units = {e["produced"].get("unit") for e in done_harvests}
        if len(units) == 1:
            unit = units.pop()
            total = sum(_number(e["produced"].get("hasValue")) or 0 for e in done_harvests)
            sub = f"{number(total / ha)} {unit_text(unit)}/ha" if ha and "/" not in (unit or "") else ""
            sub += ("  ·  " if sub else "") + (span(done_harvests[0]["start"], done_harvests[-1]["end"])
                                                   if len(done_harvests) == 1 else f"{len(done_harvests)} harvests")
            tiles.append(("Harvested", amount(total, unit), sub))
        else:
            tiles.append(("Harvests", str(len(done_harvests)), "see Crop season"))
    else:
        tiles.append(("Treatments", str(len(pesticide_ops)), "crop protection records"))
    pdf.key_figures(tiles)

    # season at a glance
    starts_c = [e for e in season if e["kind"] == "start" and e["start"]]
    ends_c = [e for e in season if e["kind"] == "end" and e["start"]]
    band = (min(e["start"] for e in starts_c), max(e["start"] for e in ends_c)) if starts_c and ends_c else None
    season_events = []
    plantings = [e for e in season if e["kind"] == "planting" and e["start"]]
    harvests = [e for e in season if e["kind"] == "harvest" and e["start"]]
    for i, e in enumerate(plantings):
        label = (f"{'Sown' if _from_seed(e) else 'Planted'} {e['start'].day} {MONTHS[e['start'].month - 1]}"
                 if i == 0 and len(plantings) == 1 else None)
        season_events.append({"when": e["start"], "marker": "diamond", "kind": "sowing", "label": label})
    for i, e in enumerate(harvests):
        label = f"Harvested {e['start'].day} {MONTHS[e['start'].month - 1]}" if len(harvests) == 1 else None
        season_events.append({"when": e["start"], "marker": "diamond", "kind": "harvest", "label": label})
    lanes = [{"label": "Crop season", "kind": "season", "band": band, "events": season_events}]
    if include_pesticides:
        lanes.append({"label": "Crop protection", "kind": "protection",
                      "events": [{"when": start_of(o)} for o in pesticide_ops if o.hasStartDatetime]})
    if include_fertilization:
        lanes.append({"label": "Fertilisation", "kind": "fertilisation",
                      "events": [{"when": start_of(o)} for o in fertilization_ops if o.hasStartDatetime]})
    if include_irrigation:
        lanes.append({"label": "Irrigation", "kind": "irrigation",
                      "events": [{"when": start_of(o)} for o in irrigation_ops if o.hasStartDatetime]})
    if include_observations:
        lanes.append({"label": "Observations", "kind": "observation",
                      "events": [{"when": obs_time(o)} for o in observations if obs_time(o)]})
    pdf.timeline(lanes)

    if ctx:
        farm_and_parcel(pdf, ctx)
    else:
        pdf.nothing("The parcel couldn't be read, so its details and map are left out.")

    pdf.add_page()

    # crop season
    several = bool(ctx and len(ctx.crops) > 1)
    season_rows = [_season_row(e, ha, names, several, now) for e in season]
    widths = (24, 80, 34, 40)
    pdf.section("Crop season", "season", f"{len(season)} records" if season else "",
                needs=_needs(pdf, season_rows, widths))
    if season:
        pdf.data_table(["Date", "What happened", "Amount", "Done by"], season_rows, widths,
                       ("LEFT", "LEFT", "RIGHT", "LEFT"))
    else:
        pdf.nothing("No start of cultivation, sowing, harvest or end of cultivation was recorded in this period.")

    if include_pesticides:
        rows = []
        for op in pesticide_ops:
            product, substance = names.product("pest", op.usesPesticide)
            value = op.hasAppliedAmount.numericValue if op.hasAppliedAmount else None
            unit = op.hasAppliedAmount.unit if op.hasAppliedAmount else None
            reason = "\n".join(p for p in (plain(op.title), plain(op.details)) if p)
            rows.append([_when_cell(start_of(op), clock(op.hasEndDatetime), now),
                         (f"**{plain(product)}**" if product else DASH) + (f"\n{plain(substance)}" if substance else ""),
                         reason or DASH, f"**{amount(value, unit)}**", field_total(value, unit, ha) or DASH,
                         plain(op.responsibleAgent) or DASH])
        _table_section(
            pdf, "Crop protection", "protection", f"{len(rows)} treatments",
            ["Date and time", "Product and active substance", "Reason", "Dose", "Total", "Applied by"], rows,
            (24, 38, 46, 19, 19, 32), ("LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "LEFT"),
            "No crop protection treatment was recorded in this period.",
            f"Totals are the dose times the parcel area ({ha:.2f} ha), assuming the whole parcel was treated."
            if ha else None)

    if include_fertilization:
        rows = []
        for op in fertilization_ops:
            product, kind = names.product("fertilizers", op.usesFertilizer)
            value = op.hasAppliedAmount.numericValue if op.hasAppliedAmount else None
            unit = op.hasAppliedAmount.unit if op.hasAppliedAmount else None
            purpose = "\n".join(p for p in (plain(op.title), plain(op.details)) if p)
            rows.append([_when_cell(start_of(op), clock(op.hasEndDatetime), now),
                         (f"**{plain(product)}**" if product else DASH) + (f"\n{plain(kind)}" if kind else ""),
                         purpose or DASH, plain(op.hasApplicationMethod) or DASH, f"**{amount(value, unit)}**",
                         field_total(value, unit, ha) or DASH, plain(op.responsibleAgent) or DASH])
        _table_section(
            pdf, "Fertilisation", "fertilisation", f"{len(rows)} applications",
            ["Date and time", "Fertiliser", "Purpose", "Method", "Rate", "Total", "Applied by"], rows,
            (24, 34, 30, 24, 19, 17, 30), ("LEFT", "LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "LEFT"),
            "No fertiliser application was recorded in this period.",
            f"Totals are the rate times the parcel area ({ha:.2f} ha)." if ha else None)

    if include_irrigation:
        rows = []
        total_m3 = 0.0
        for op in irrigation_ops:
            value = op.hasAppliedAmount.numericValue if op.hasAppliedAmount else None
            unit = op.hasAppliedAmount.unit if op.hasAppliedAmount else None
            dose = f"**{amount(value, unit)}**"
            total = field_total(value, unit, ha)
            if value is not None and unit_text(unit) == "m\u00b3/ha":
                dose += f"\n{number(value / 10)} mm"
                total_m3 += value * ha
            elif value is not None and unit_text(unit) == "m\u00b3":
                total_m3 += value
            rows.append([_when_cell(start_of(op), clock(op.hasEndDatetime), now),
                         irrigation_system_text(op.usesIrrigationSystem),
                         "\n".join(p for p in (plain(op.title), plain(op.details)) if p) or DASH,
                         dose, total or DASH, plain(op.responsibleAgent) or DASH])
        note = None
        if total_m3:
            note = (f"In all {number(total_m3)} m\u00b3 of water" + (f" on {ha:.2f} ha" if ha else "")
                    + ". 1 mm of water is 10 m\u00b3 per hectare.")
        _table_section(
            pdf, "Irrigation", "irrigation", f"{len(rows)} irrigations",
            ["Date and time", "System", "Notes", "Water", "Total", "Applied by"], rows,
            (24, 22, 48, 24, 24, 36), ("LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "LEFT"),
            "No irrigation was recorded for this parcel in this period.", note)

    if include_observations:
        rows = []
        for o in observations:
            prop = plain(o.observedProperty) or plain(o.title) or DASH
            result = DASH
            if o.hasResult and o.hasResult.hasValue not in (None, ""):
                unit = unit_text(o.hasResult.unit)
                result = f"**{plain(o.hasResult.hasValue)}**" + (
                    ("\n" if len(unit) > 6 else " ") + unit if unit else "")
            notes = [plain(o.details)] if o.details else []
            title = plain(o.title)
            if title and o.observedProperty and title.lower() != prop.lower() and not (
                    o.hasResult and o.hasResult.hasValue and str(o.hasResult.hasValue) in title):
                notes.insert(0, title)
            rows.append([_when_cell(obs_time(o), None, now, with_times=False), prop, result,
                         "\n".join(notes) or DASH])
        _table_section(
            pdf, "Observations", "observation", f"{len(rows)} observations",
            ["Date", "Observed", "Result", "Notes"], rows, (24, 52, 32, 70), ("LEFT", "LEFT", "LEFT", "LEFT"),
            "No observation was recorded in this period.")

    certification = [
        ("Certification", cert_type), ("Number or reference", cert_number), ("Issued by", cert_issuing_body),
        ("Issued on", cert_issue_date), ("Valid until", cert_expiry_date), ("Notes", cert_notes),
    ]
    if any(value for _, value in certification):
        certification = [(label, _date_or_text(value)) for label, value in certification]
        filled = [item for item in certification if item[1]]
        half = (len(filled) + 1) // 2
        pdf.section("Quality certification", "season", needs=40)
        top = pdf.get_y()
        left = pdf.facts(filled[:half], x=16, y=top, w=86)
        right = pdf.facts(filled[half:], x=110, y=top, w=84)
        pdf.set_y(max(left, right) + 2)

    pdf.ln(3)
    pdf.paragraph("About this notebook: it lists what was recorded for this parcel in OpenAgri's farm calendar. "
                  "Product names come from the registers loaded into OpenAgri. Check the records with the people "
                  "who did the work before handing the notebook on.", size=7.6, color=(80, 91, 102))
    return pdf


def process_field_notebook_data(
    token: str,
    pdf_file_name: str,
    parcel_id: str = None,
    from_date: datetime.date = None,
    to_date: datetime.date = None,
    cert_type: str = None,
    cert_number: str = None,
    cert_issuing_body: str = None,
    cert_issue_date: str = None,
    cert_expiry_date: str = None,
    cert_notes: str = None,
    include_irrigation: bool = True,
    include_fertilization: bool = True,
    include_pesticides: bool = True,
    include_observations: bool = True,
) -> None:
    """
    Fetch all field activity data for a parcel and generate a unified Field Notebook PDF.
    """
    if not settings.REPORTING_USING_GATEKEEPER:
        raise HTTPException(
            status_code=400,
            detail="Field Notebook report requires Gatekeeper mode (data is fetched from Farm Calendar service).",
        )

    params = _base_params(parcel_id, from_date, to_date)

    raw_irrigations = _fetch_list("irrigations", token, params) if include_irrigation else []
    raw_fertilizations = _fetch_list("fertilization", token, params) if include_fertilization else []
    raw_pesticides = _fetch_list("pesticides", token, params) if include_pesticides else []
    raw_observations = _fetch_list("observations", token, params) if include_observations else []
    season_records = {kind: fc_list(key, token, {k: v for k, v in params.items() if k != "format"})
                      for key, kind in SEASON_LISTS}

    try:
        irrigation_ops = [IrrigationOperation.model_validate(item) for item in raw_irrigations]
    except Exception as e:
        logger.error(f"Error parsing irrigation operations: {e}")
        irrigation_ops = []

    try:
        fertilization_ops = [FertilizationOperation.model_validate(item) for item in raw_fertilizations]
    except Exception as e:
        logger.error(f"Error parsing fertilization operations: {e}")
        fertilization_ops = []

    try:
        pesticide_ops = [CropProtectionOperation.model_validate(item) for item in raw_pesticides]
    except Exception as e:
        logger.error(f"Error parsing pesticide operations: {e}")
        pesticide_ops = []

    try:
        observations = [CropObservation.model_validate(item) for item in raw_observations]
    except Exception as e:
        logger.error(f"Error parsing observations: {e}")
        observations = []

    try:
        pdf = create_field_notebook_pdf(
            parcel_id=parcel_id,
            token=token,
            from_date=from_date,
            to_date=to_date,
            irrigation_ops=irrigation_ops,
            fertilization_ops=fertilization_ops,
            pesticide_ops=pesticide_ops,
            observations=observations,
            cert_type=cert_type,
            cert_number=cert_number,
            cert_issuing_body=cert_issuing_body,
            cert_issue_date=cert_issue_date,
            cert_expiry_date=cert_expiry_date,
            cert_notes=cert_notes,
            include_irrigation=include_irrigation,
            include_fertilization=include_fertilization,
            include_pesticides=include_pesticides,
            include_observations=include_observations,
            season_records=season_records,
            report_id=pdf_file_name.split("/")[-1],
        )
    except Exception as e:
        logger.exception(f"Field Notebook PDF generation failed: {e}")
        raise HTTPException(
            status_code=400,
            detail=f"Field Notebook PDF generation failed: {e}",
        )

    pdf_dir = f"{settings.PDF_DIRECTORY}{pdf_file_name}"
    os.makedirs(os.path.dirname(f"{pdf_dir}.pdf"), exist_ok=True)
    pdf.output(f"{pdf_dir}.pdf")

    notify_stress_test_callback(pdf_file_name)
