import datetime as dt
import json
import logging
import os
from datetime import datetime
from typing import Optional, List

from fastapi import HTTPException

from core import settings
from schemas import IrrigationOperation, FertilizationOperation, CropProtectionOperation
from utils import decode_dates_filters, notify_stress_test_callback
from utils.farm_calendar_report import geolocator
from utils.generate_aggregation_data import bar_chart
from utils.json_handler import make_get_request
from utils.report_context import Names, farm_and_parcel, irrigation_system_text, load_parcel, ref_id
from utils.report_style import (
    CONTENT_WIDTH, DASH, LEFT, LocalTime, ReportPDF, amount, day, field_total, hectares_text, number, per_hectare,
    period_text, plain, span, unit_text,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

KINDS = {
    "irrigation": ("Irrigation report", "Irrigation record", "Irrigation", "irrigations"),
    "fertilisation": ("Fertilisation report", "Fertilisation record", "Fertiliser applications", "applications"),
    "protection": ("Crop protection report", "Crop protection record", "Crop protection treatments", "treatments"),
}


def parse_irrig_fert_operations(
    data: dict,
    irrigation_flag: bool = True,
    fertilization_flag: bool = False,
) -> Optional[
    List[IrrigationOperation | FertilizationOperation | CropProtectionOperation]
]:
    """
    Parse list of irrigation or fertilization operations from JSON data
    """
    try:
        if irrigation_flag:
            return [IrrigationOperation.model_validate(item) for item in data]
        elif fertilization_flag:
            return [FertilizationOperation.model_validate(item) for item in data]
        else:
            return [CropProtectionOperation.model_validate(item) for item in data]
    except Exception as e:
        logger.error(f"Error parsing irrigation/fertilization operations: {e}")
        raise HTTPException(
            status_code=400,
            detail=f"Reporting service failed during PDF generation. File is not correct JSON. {e}",
        )


def _water_m3(value, unit, hectares) -> tuple[Optional[float], Optional[float]]:
    """(m³ per hectare, m³ on the whole field) for an irrigation amount, as far as the units allow."""
    if value is None or not unit:
        return None, None
    text = unit_text(unit)
    if text == "m³/ha":
        return value, value * hectares if hectares else None
    if text == "m³":
        return (value / hectares if hectares else None), value
    if text == "mm":
        return value * 10, value * 10 * hectares if hectares else None
    return None, None


def _parcel_area_ha(names: Names, ref) -> float:
    record = names._record("parcel", ref)
    try:
        return float(record.get("area") or 0) / 10000
    except (TypeError, ValueError):
        return 0.0


def create_pdf_from_operations(
    operations: List[IrrigationOperation] | List[FertilizationOperation | CropProtectionOperation],
    token: dict[str, str] = None,
    data_used: bool = False,
    parcel_id: str = None,
    from_date: datetime.date = None,
    to_date: datetime.date = None,
    irrigation_flag: bool = True,
    fertilization_flag: bool = False,
    report_id: str = None,
    single_record: bool = False,
):
    """
    Create the PDF for irrigation, fertilisation or crop protection operations: one parcel's (with its
    details and map), all parcels' (with a Parcel column), or a single record.
    """
    kind = "irrigation" if irrigation_flag else "fertilisation" if fertilization_flag else "protection"
    report_title, record_title, section_title, counted = KINDS[kind]
    names = Names(token)
    now = dt.datetime.now(dt.timezone.utc)

    op_parcels = {ref_id(op.operatedOn) for op in operations if getattr(op, "operatedOn", None)}
    if not parcel_id and len(op_parcels) == 1:
        parcel_id = next(iter(op_parcels))
    ctx = load_parcel(parcel_id, token, geolocator, with_crops=True) if parcel_id and not data_used else None
    clock = ctx.clock if ctx else LocalTime()
    one_parcel = bool(ctx) or len(op_parcels) <= 1

    def clock_for(op) -> LocalTime:
        if ctx or one_parcel or not getattr(op, "operatedOn", None):
            return clock
        return names.parcel_clock(op.operatedOn)

    def start_of(op):
        return clock_for(op)(op.hasStartDatetime) if op.hasStartDatetime else None

    operations = sorted(operations, key=lambda op: op.hasStartDatetime or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    done = [op for op in operations if not op.hasStartDatetime or op.hasStartDatetime <= now]

    def area_for(op) -> float:
        if ctx:
            return ctx.hectares
        return _parcel_area_ha(names, op.operatedOn) if getattr(op, "operatedOn", None) else 0.0

    pdf = ReportPDF(record_title if single_record else report_title, report_id=report_id, created=clock.today())
    pdf.add_page()
    first = start_of(operations[0]) if operations else None
    if single_record and first:
        lines = [f"{span(first, clock(operations[0].hasEndDatetime), with_times=True).replace(chr(10), ', ')}. "
                 f"Times are {clock.label}."]
    else:
        times = clock.label if one_parcel else "local time at each parcel"
        lines = [f"{period_text(from_date, to_date, today=clock.today())}. Times are {times}."]
    if ctx:
        pdf.title_block(ctx.title, ctx.subtitle, lines)
    else:
        parcels_text = f"{len(op_parcels)} parcels" if len(op_parcels) > 1 else ""
        pdf.title_block("All parcels" if len(op_parcels) != 1 else names.parcel(next(iter(op_parcels))),
                        parcels_text, lines)

    # ---- key figures and chart
    tiles = []
    if ctx and ctx.area_m2:
        tiles.append(("Field area", hectares_text(ctx.area_m2), f"{ctx.area_m2:,.0f} m²"))
    chart_points = []
    if single_record and operations:
        op = operations[0]
        value = op.hasAppliedAmount.numericValue if op.hasAppliedAmount else None
        unit = op.hasAppliedAmount.unit if op.hasAppliedAmount else None
        tiles.append(("Date", day(start_of(op)), span(start_of(op), clock_for(op)(op.hasEndDatetime), with_times=True)
                      .split("\n")[-1] if op.hasEndDatetime else ""))
        if kind == "irrigation":
            per_ha, whole = _water_m3(value, unit, area_for(op))
            tiles.append(("Water", f"{number(per_ha / 10)} mm" if per_ha is not None else amount(value, unit),
                          f"{number(per_ha)} m\u00b3/ha" if per_ha is not None else ""))
            tiles.append(("Whole field", f"{number(whole)} m\u00b3" if whole is not None else DASH,
                          irrigation_system_text(op.usesIrrigationSystem)))
        else:
            ref = op.usesFertilizer if kind == "fertilisation" else op.usesPesticide
            product, what = names.product("fertilizers" if kind == "fertilisation" else "pest", ref)
            tiles.append(("Product", product or DASH, what))
            tiles.append(("Rate" if kind == "fertilisation" else "Dose", amount(value, unit),
                          (field_total(value, unit, area_for(op)) or "") + (" in all" if field_total(value, unit, area_for(op)) else "")))
    elif kind == "irrigation":
        totals = [_water_m3(op.hasAppliedAmount.numericValue, op.hasAppliedAmount.unit, area_for(op))
                  for op in done if op.hasAppliedAmount]
        whole = [t for _, t in totals if t is not None]
        per_ha = [p for p, _ in totals if p is not None]
        tiles.append(("Irrigations", str(len(done)),
                      span(start_of(done[0]), start_of(done[-1])) if len(done) > 1 else (day(start_of(done[0])) if done else "")))
        if whole:
            tiles.append(("Water applied", f"{number(sum(whole))} m³",
                          f"{number(sum(per_ha) / 10)} mm over the field" if per_ha and one_parcel else "all parcels"))
        if per_ha and one_parcel:
            tiles.append(("Per irrigation", f"{number(sum(per_ha) / len(per_ha) / 10)} mm",
                          f"average, {number(sum(per_ha) / len(per_ha))} m³/ha"))
        chart_points = [(start_of(op), p / 10) for op, (p, _) in zip([o for o in done if o.hasAppliedAmount], totals)
                        if p is not None and op.hasStartDatetime] if one_parcel else []
    else:
        product_key = "fertilizers" if kind == "fertilisation" else "pest"
        products = {names.product(product_key, op.usesFertilizer if kind == "fertilisation" else op.usesPesticide)[0]
                    for op in done}
        products.discard("")
        tiles.append((counted.capitalize(), str(len(done)),
                      span(start_of(done[0]), start_of(done[-1])) if len(done) > 1 else (day(start_of(done[0])) if done else "")))
        tiles.append(("Products", str(len(products)), ", ".join(sorted(products))[:60]))
        if ctx and ctx.crops:
            tiles.append(("Crop", ctx.crops[0].get("name") or DASH,
                          f"Variety {(ctx.crops[0].get('cropSpecies') or {}).get('variety')}"
                          if (ctx.crops[0].get("cropSpecies") or {}).get("variety") else ""))
    pdf.key_figures(tiles)

    if len(chart_points) >= 2:
        pdf.heading("Water per irrigation", needs=70)
        image = bar_chart(chart_points, "mm", kind="irrigation")
        y = pdf.get_y()
        pdf.image(image, x=LEFT, y=y, w=CONTENT_WIDTH)
        pdf.set_y(y + 58 + 6)

    if ctx:
        farm_and_parcel(pdf, ctx)

    # ---- the records
    rows = []
    for op in operations:
        value = op.hasAppliedAmount.numericValue if op.hasAppliedAmount else None
        unit = op.hasAppliedAmount.unit if op.hasAppliedAmount else None
        ha = area_for(op)
        when = span(start_of(op), clock_for(op)(op.hasEndDatetime), with_times=True)
        if op.hasStartDatetime and op.hasStartDatetime > now:
            when += "\nPlanned"
        notes = "\n".join(p for p in (plain(op.title), plain(op.details)) if p) or DASH
        row = [when]
        if not one_parcel:
            row.append(plain(names.parcel(op.operatedOn)) or DASH)
        if kind == "irrigation":
            water = f"**{amount(value, unit)}**"
            per_ha, whole = _water_m3(value, unit, ha)
            if per_ha is not None and unit_text(unit) != "mm":
                water += f"\n{number(per_ha / 10)} mm"
            row += [irrigation_system_text(op.usesIrrigationSystem), notes, water,
                    f"{number(whole)} m³" if whole is not None and unit_text(unit) != "m³" else DASH,
                    plain(op.responsibleAgent) or DASH]
        elif kind == "fertilisation":
            product, what = names.product("fertilizers", op.usesFertilizer)
            row += [(f"**{plain(product)}**" if product else DASH) + (f"\n{plain(what)}" if what else ""), notes,
                    plain(op.hasApplicationMethod) or DASH, f"**{amount(value, unit)}**",
                    field_total(value, unit, ha) or DASH, plain(op.responsibleAgent) or DASH]
        else:
            product, substance = names.product("pest", op.usesPesticide)
            row += [(f"**{plain(product)}**" if product else DASH) + (f"\n{plain(substance)}" if substance else ""),
                    notes, f"**{amount(value, unit)}**", field_total(value, unit, ha) or DASH,
                    plain(op.responsibleAgent) or DASH]
        rows.append(row)

    if kind == "irrigation":
        headings = ["Date and time", "System", "Notes", "Water", "Total", "Applied by"]
        widths, aligns = [24, 22, 48, 24, 24, 36], ["LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "LEFT"]
    elif kind == "fertilisation":
        headings = ["Date and time", "Fertiliser", "Purpose", "Method", "Rate", "Total", "Applied by"]
        widths, aligns = [24, 34, 30, 24, 19, 17, 30], ["LEFT", "LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "LEFT"]
    else:
        headings = ["Date and time", "Product and active substance", "Reason", "Dose", "Total", "Applied by"]
        widths, aligns = [24, 38, 46, 19, 19, 32], ["LEFT", "LEFT", "LEFT", "RIGHT", "RIGHT", "LEFT"]
    if not one_parcel:
        headings.insert(1, "Parcel")
        widths.insert(1, 26)
        aligns.insert(1, "LEFT")
        widths[3] -= 14  # notes, purpose or reason
        widths[2] -= 4 if kind == "irrigation" else 6
        widths[-1] -= 2
        widths[-2] -= 2 if kind == "irrigation" else 0

    needed = pdf.table_height(rows, widths) + 12 if rows else 26
    pdf.section("Record" if single_record else section_title, kind,
                "" if single_record or not rows else f"{len(rows)} {counted}", needs=needed if needed < 200 else 60)
    if rows:
        pdf.data_table(headings, rows, widths, aligns)
        if kind != "irrigation" and any(per_hectare(op.hasAppliedAmount.unit) for op in operations if op.hasAppliedAmount):
            pdf.note("Totals are the rate times the parcel area, assuming the whole parcel was treated."
                     if kind == "protection" else "Totals are the rate times the parcel area.")
        if kind == "irrigation":
            pdf.note("1 mm of water is 10 m³ per hectare.")
    else:
        pdf.nothing(f"No {section_title.lower()} were recorded in this period.")

    # ---- totals
    if not single_record and len(done) > 1:
        if kind == "irrigation":
            figures = [_water_m3(op.hasAppliedAmount.numericValue, op.hasAppliedAmount.unit, area_for(op))
                       for op in done if op.hasAppliedAmount]
            per_ha = [p for p, _ in figures if p is not None]
            whole = [w for _, w in figures if w is not None]
            if per_ha and one_parcel:
                summary = [
                    ["**Water applied**", f"{number(sum(per_ha) / 10)} mm", f"{number(sum(per_ha))} m³/ha",
                     f"{number(sum(whole))} m³" if whole else DASH],
                    ["Average irrigation", f"{number(sum(per_ha) / len(per_ha) / 10)} mm",
                     f"{number(sum(per_ha) / len(per_ha))} m³/ha",
                     f"{number(sum(whole) / len(whole))} m³" if whole else DASH],
                    ["Largest irrigation", f"{number(max(per_ha) / 10)} mm", f"{number(max(per_ha))} m³/ha",
                     f"{number(max(whole))} m³" if whole else DASH],
                    ["Smallest irrigation", f"{number(min(per_ha) / 10)} mm", f"{number(min(per_ha))} m³/ha",
                     f"{number(min(whole))} m³" if whole else DASH],
                ]
                pdf.section("Totals", kind, needs=50)
                pdf.data_table(["", "Depth", "Per hectare", "Whole field"], summary, (70, 36, 36, 36),
                               ("LEFT", "RIGHT", "RIGHT", "RIGHT"))
        else:
            product_key = "fertilizers" if kind == "fertilisation" else "pest"
            per_product: dict = {}
            for op in done:
                if not op.hasAppliedAmount:
                    continue
                product = names.product(product_key, op.usesFertilizer if kind == "fertilisation" else op.usesPesticide)[0] or "No product named"
                value, unit, ha = op.hasAppliedAmount.numericValue, op.hasAppliedAmount.unit, area_for(op)
                total_text = field_total(value, unit, ha)
                base = unit_text(unit).replace("/ha", "") if per_hectare(unit) else unit_text(unit)
                entry = per_product.setdefault((product, base), {"count": 0, "total": 0.0, "known": True})
                entry["count"] += 1
                if total_text and ha:
                    entry["total"] += value * ha
                elif not per_hectare(unit):
                    entry["total"] += value
                else:
                    entry["known"] = False
            if per_product:
                summary = [[f"**{plain(product)}**", str(e["count"]),
                            f"{number(e['total'])} {base}" if e["known"] else DASH]
                           for (product, base), e in sorted(per_product.items())]
                pdf.section("Totals by product", kind, needs=pdf.table_height(summary, (90, 40, 48)) + 12)
                pdf.data_table(["Product", counted.capitalize(), "Total used"], summary, (90, 40, 48),
                               ("LEFT", "RIGHT", "RIGHT"))

    pdf.ln(3)
    pdf.paragraph("About this report: it lists what was recorded in OpenAgri's farm calendar. Check the records "
                  "with the people who did the work before relying on them.", size=7.6, color=(80, 91, 102))
    return pdf


def process_irrigation_fertilization_data(
    data,
    token: dict[str, str],
    pdf_file_name: str,
    from_date: datetime.date = None,
    to_date: datetime.date = None,
    operation_id: str = None,
    parcel_id: str = None,
    irrigation_flag: bool = True,
    fertilization_flag: bool = False,
    pesticides_flag: bool = False,
) -> None:
    """
    Process irrigation data and generate PDF report
    """
    data_used = False
    url_use = "irrigations"
    kind = "irrigation"

    if fertilization_flag:
        url_use = "fertilization"
        kind = "fertilisation"
    elif pesticides_flag:
        url_use = "pesticides"
        kind = "crop protection"

    if operation_id:
        json_data = make_get_request(
            url=f"{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS[url_use]}{operation_id}/",
            token=token,
            params={"format": "json"},
        )
        if not json_data:
            raise HTTPException(
                status_code=422,
                detail=f"Couldn't read {kind} operation {operation_id} from Farm Calendar; it may have been deleted.",
            )

        json_data = [json_data]

    else:
        if not data:
            params = {"format": "json"}
            if parcel_id:
                params["parcel"] = parcel_id

            decode_dates_filters(params, from_date, to_date)
            json_data = make_get_request(
                url=f"{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS[url_use]}",
                token=token,
                params=params,
            )
            if json_data is None:
                raise HTTPException(
                    status_code=500,
                    detail=f"Couldn't read the {kind} operations from Farm Calendar. Please try again later.",
                )

        else:
            data_used = True
            json_data = json.loads(data)
            if json_data:
                json_data = json_data["@graph"]

    if json_data:
        operations = parse_irrig_fert_operations(
            json_data,
            irrigation_flag=irrigation_flag,
            fertilization_flag=fertilization_flag,
        )
    else:
        operations = []

    try:
        pdf = create_pdf_from_operations(
            operations,
            token,
            data_used,
            parcel_id=parcel_id,
            from_date=from_date,
            to_date=to_date,
            irrigation_flag=irrigation_flag,
            fertilization_flag=fertilization_flag,
            report_id=pdf_file_name.split("/")[-1],
            single_record=bool(operation_id),
        )
    except Exception as e:
        logger.exception(f"PDF generation of the {kind} report failed: {e}")
        raise HTTPException(
            status_code=500, detail=f"PDF generation of the {kind} report failed."
        ) from e
    pdf_dir = f"{settings.PDF_DIRECTORY}{pdf_file_name}"
    os.makedirs(os.path.dirname(f"{pdf_dir}.pdf"), exist_ok=True)
    pdf.output(f"{pdf_dir}.pdf")
    notify_stress_test_callback(pdf_file_name)
