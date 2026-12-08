import datetime
import datetime as dt
import itertools
import json
import logging
import os
from typing import Union

from fastapi import HTTPException

from core import settings
from schemas.compost import *
from utils import (
    decode_dates_filters,
    get_farm_operation_data,
    notify_stress_test_callback,
)
from utils.generate_aggregation_data import line_chart
from utils.json_handler import make_get_request
from utils.report_context import Names, farm_and_parcel, load_parcel
from utils.report_style import (
    BLANK, CONTENT_WIDTH, DASH, LEFT, LocalTime, ReportPDF, amount, day, day_long, plain, span, unit_text,
)
from geopy.geocoders import Nominatim

geolocator = Nominatim(user_agent="reporting_open_agri_app", timeout=5)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class FarmCalendarData:
    """Class to process and store connected farm calendar data"""

    def __init__(
        self,
        activity_type_info: str,
        observations: Union[dict, str, list],
        farm_activities: Union[dict, str, list],
        materials: Union[dict, str, list],
    ):
        self.activity_type = activity_type_info
        try:
            self.observations = [
                CropObservation.model_validate(obs) for obs in observations
            ]
            self.operations = [Operation.model_validate(act) for act in farm_activities]
            self.materials = [
                AddRawMaterialOperation.model_validate(mat) for mat in materials
            ]
        except Exception as e:
            logger.exception("Error parsing farm calendar data")
            raise HTTPException(
                status_code=400,
                detail=f"Reporting service failed during data validation. File is not correct JSON. {e}",
            ) from e


def _pile_name(operation) -> str:
    ref = (operation.isOperatedOn or {}).get("@id") if operation and operation.isOperatedOn else None
    return ref.split(":")[-1] if ref else ""


def _record_id(record) -> str:
    return (getattr(record, "id", None) or "").split(":")[-1]


def _number_or_none(value):
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def create_farm_calendar_pdf(
    calendar_data: FarmCalendarData, token: dict[str, str], parcel_id: str | None = None, report_id: str | None = None
) -> ReportPDF:
    """The compost report: one compost operation (pile) or several, with what was added, turned, watered and measured."""
    names = Names(token)
    now = dt.datetime.now(dt.timezone.utc)
    operations = sorted(calendar_data.operations,
                        key=lambda o: o.hasStartDatetime or dt.datetime.min.replace(tzinfo=dt.timezone.utc))
    single = len(operations) == 1
    op_parcel = None
    if operations:
        op_parcel = (operations[0].hasAgriParcel or {}).get("@id") if operations[0].hasAgriParcel else None
        if not op_parcel and operations[0].usesAgriculturalMachinery:
            machine = names._record("machines", operations[0].usesAgriculturalMachinery[0])
            op_parcel = (machine.get("hasAgriParcel") or {}).get("@id")
    ctx = load_parcel(parcel_id or (op_parcel.split(":")[-1] if op_parcel else None), token, geolocator, with_crops=False)
    clock = ctx.clock if ctx else LocalTime()

    def local(value):
        return clock(value) if value else None

    def when_of(record):
        return local(record.hasStartDatetime or getattr(record, "phenomenonTime", None))

    # which pile each nested record belongs to, for the Pile column when there are several
    pile_of = {}
    for op in operations:
        for ref in (op.hasNestedOperation or []) + (op.hasMeasurement or []):
            pile_of[(ref.get("@id") or "").split(":")[-1]] = _pile_name(op) or plain(op.title)

    nested = calendar_data.materials
    added = sorted([m for m in nested if m.type == "AddRawMaterialOperation"], key=lambda r: when_of(r) or now)
    turned = [m for m in nested if m.type == "CompostTurningOperation"]
    watered = [m for m in nested if m.type == "IrrigationOperation"]
    work = sorted(turned + watered, key=lambda r: when_of(r) or now)
    measured = sorted(calendar_data.observations, key=lambda r: when_of(r) or now)

    kind_title = "Compost report" if operations or not calendar_data.activity_type else f"{calendar_data.activity_type} report"
    pdf = ReportPDF(kind_title, report_id=report_id, created=clock.today())
    pdf.add_page()

    if single:
        op = operations[0]
        pile = _pile_name(op)
        start, end = local(op.hasStartDatetime), local(op.hasEndDatetime)
        status = ""
        if end and end > now.astimezone(end.tzinfo):
            status = f" In progress, planned to finish on {day_long(end)}." if start and start <= now.astimezone(start.tzinfo) else " Planned."
        lines = [f"{span(start, end)}.{status} Times are {clock.label}."]
        if op.details:
            lines.append(plain(op.details))
        pile_text = pile if "pile" in pile.lower() else f"Pile {pile}" if pile else ""
        subtitle = "  \u00b7  ".join(p for p in (pile_text, ctx.subtitle if ctx else "") if p)
        pdf.title_block(plain(op.title) or "Compost pile", subtitle, lines)
    else:
        title = "Compost piles" if operations else (calendar_data.activity_type or "Compost")
        subtitle = ctx.subtitle if ctx else ""
        pdf.title_block(title, subtitle, [f"{len(operations)} compost operations. Times are {clock.label}."
                                          if operations else f"Times are {clock.label}."])

    # key figures
    tiles = []
    if single:
        op = operations[0]
        start = local(op.hasStartDatetime)
        days = (min(now, op.hasEndDatetime or now) - op.hasStartDatetime).days if op.hasStartDatetime else None
        tiles.append(("Started", day(start), f"{days} days ago" if days and days > 0 and (not op.hasEndDatetime or op.hasEndDatetime > now)
                      else (f"finished {day(local(op.hasEndDatetime))}" if op.hasEndDatetime else "")))
    elif operations:
        tiles.append(("Piles", str(len(operations)), ""))
    totals = {}
    additions_done = 0
    for m in added:
        if m.hasStartDatetime and m.hasStartDatetime > now:
            continue
        additions_done += 1
        for material in m.hasCompostMaterial or []:
            if material.quantityValue:
                unit = unit_text(material.quantityValue.unit)
                totals[unit] = totals.get(unit, 0) + (material.quantityValue.numericValue or 0)
    if totals:
        main_unit = max(totals, key=lambda u: totals[u])
        tiles.append(("Materials added", amount(totals[main_unit], main_unit),
                      f"in {additions_done} addition{'s' if additions_done != 1 else ''}"
                      + (", other units too" if len(totals) > 1 else "")))
    done_turns = [t for t in turned if not t.hasStartDatetime or t.hasStartDatetime <= now]
    upcoming = [t for t in turned if t.hasStartDatetime and t.hasStartDatetime > now]
    tiles.append(("Turnings", str(len(done_turns)),
                  f"next {day(local(upcoming[0].hasStartDatetime))} (planned)" if upcoming else
                  (f"last {day(when_of(done_turns[-1]))}" if done_turns else "")))
    latest = next((o for o in reversed(measured) if o.hasResult and o.hasResult.hasValue not in (None, "")), None)
    if latest:
        tiles.append(("Latest measurement", f"{plain(latest.hasResult.hasValue)} {unit_text(latest.hasResult.unit)}".strip(),
                      f"{plain(latest.observedProperty or latest.title)}, {day(when_of(latest))}"))
    pdf.key_figures(tiles)

    # at a glance
    lanes = [
        {"label": "Pile", "kind": "compost", "events": [],
         "band": (local(operations[0].hasStartDatetime), local(operations[-1].hasEndDatetime or operations[-1].hasStartDatetime))
         if operations and operations[0].hasStartDatetime else None},
        {"label": "Materials added", "kind": "compost", "events": [{"when": when_of(m)} for m in added if when_of(m)]},
        {"label": "Turning", "kind": "season", "events": [{"when": when_of(t)} for t in turned if when_of(t)]},
        {"label": "Watering", "kind": "irrigation", "events": [{"when": when_of(w)} for w in watered if when_of(w)]},
        {"label": "Measurements", "kind": "observation", "events": [{"when": when_of(o)} for o in measured if when_of(o)]},
    ]
    if operations:
        pdf.timeline(lanes, title="The pile at a glance" if single else "At a glance")

    # chart of the most measured property
    series = {}
    for o in measured:
        value = _number_or_none(o.hasResult.hasValue) if o.hasResult else None
        if value is not None and when_of(o):
            key = (plain(o.observedProperty or o.title), unit_text(o.hasResult.unit))
            series.setdefault(key, []).append((when_of(o), value))
    if series:
        (prop, unit), points = max(series.items(), key=lambda kv: len(kv[1]))
        if len(points) >= 3:
            pdf.heading(prop, needs=64)
            y = pdf.get_y()
            pdf.image(line_chart(points, unit), x=LEFT, y=y, w=CONTENT_WIDTH)
            pdf.set_y(y + 52 + 5)

    if ctx:
        farm_and_parcel(pdf, ctx, heading="Where the pile is" if single else "Farm and parcel")

    def pile_cell(record):
        return plain(pile_of.get(_record_id(record), "")) or DASH

    def when_cell(record, with_times=True):
        text = span(when_of(record), local(record.hasEndDatetime), with_times=with_times)
        start = record.hasStartDatetime or getattr(record, "phenomenonTime", None)
        return text + ("\nPlanned" if start and start > now else "")

    # the piles, when there are several
    if not single and operations:
        rows = [[f"**{plain(_pile_name(op)) or DASH}**", plain(op.title) + (f"\n{plain(op.details)}" if op.details else ""),
                 span(local(op.hasStartDatetime), local(op.hasEndDatetime)), plain(op.responsibleAgent) or DASH]
                for op in operations]
        widths = (34, 74, 36, 34)
        pdf.section("Compost piles", "compost", f"{len(rows)} piles", needs=pdf.table_height(rows, widths) + 12)
        pdf.data_table(["Pile", "Operation", "Period", "Responsible"], rows, widths, ("LEFT", "LEFT", "LEFT", "LEFT"))

    # materials
    rows = []
    for m in added:
        materials = m.hasCompostMaterial or []
        for i, material in enumerate(materials or [None]):
            row = [when_cell(m, with_times=False) if i == 0 else BLANK]
            if not single:
                row.append(pile_cell(m) if i == 0 else BLANK)
            row += [f"**{plain(material.typeName)}**" if material else DASH,
                    amount(material.quantityValue.numericValue, material.quantityValue.unit)
                    if material and material.quantityValue else DASH,
                    ("\n".join(p for p in (plain(m.title), plain(m.details)) if p) or DASH) if i == 0 else BLANK,
                    (plain(m.responsibleAgent) or DASH) if i == 0 else BLANK]
            rows.append(row)
    widths = [26, 44, 24, 50, 34] if single else [24, 26, 36, 22, 40, 30]
    headings = ["Date", "Material", "Amount", "Notes", "Added by"]
    aligns = ["LEFT", "LEFT", "RIGHT", "LEFT", "LEFT"]
    if not single:
        headings.insert(1, "Pile")
        aligns.insert(1, "LEFT")
    if operations or rows:
        pdf.section("Materials added", "compost", f"{len(added)} additions" if added else "",
                    needs=pdf.needs_for(rows, widths))
        if rows:
            pdf.data_table(headings, rows, widths, aligns)
        else:
            pdf.nothing("No materials were recorded as added.")

    # turning and watering
    rows = []
    for w in work:
        what = "Watering" if w.type == "IrrigationOperation" else "Turning"
        quantity = DASH
        if w.type == "IrrigationOperation" and w.hasAppliedAmount:
            quantity = f"**{amount(w.hasAppliedAmount.numericValue, w.hasAppliedAmount.unit)}**"
        row = [when_cell(w)]
        if not single:
            row.append(pile_cell(w))
        row += [f"**{what}**" + (f"\n{plain(w.title)}" if w.title and not w.title.lower().startswith(what.lower()) else "")
                + (f"\n{plain(w.details)}" if w.details else ""),
                quantity, names.machines(w.usesAgriculturalMachinery) or DASH, plain(w.responsibleAgent) or DASH]
        rows.append(row)
    widths = [26, 62, 22, 34, 34] if single else [24, 26, 52, 20, 28, 28]
    headings = ["Date and time", "What happened", "Water", "Machinery", "Done by"]
    aligns = ["LEFT", "LEFT", "RIGHT", "LEFT", "LEFT"]
    if not single:
        headings.insert(1, "Pile")
        aligns.insert(1, "LEFT")
    offset = 0 if single else 1
    for column in (3 + offset, 2 + offset):  # Machinery, then Water: left out when nothing was recorded
        if rows and all(r[column] in (DASH, "") for r in rows):
            spare = widths[column]
            for r in rows:
                del r[column]
            del widths[column], headings[column], aligns[column]
            widths[1 + offset] += spare
    if operations or rows:
        pdf.section("Turning and watering", "season", f"{len(rows)} records" if rows else "",
                    needs=pdf.needs_for(rows, widths))
        if rows:
            pdf.data_table(headings, rows, widths, aligns)
        else:
            pdf.nothing("No turning or watering was recorded.")

    # measurements
    rows = []
    for o in measured:
        result = DASH
        if o.hasResult and o.hasResult.hasValue not in (None, ""):
            unit = unit_text(o.hasResult.unit)
            result = f"**{plain(o.hasResult.hasValue)}**" + ((" " if len(unit) <= 6 else "\n") + unit if unit else "")
        row = [when_cell(o)]
        if not single:
            row.append(pile_cell(o))
        notes = [plain(o.title)] if o.title and o.observedProperty and plain(o.title) != plain(o.observedProperty) else []
        if o.details:
            notes.append(plain(o.details))
        row += [plain(o.observedProperty or o.title) or DASH, result, "\n".join(notes) or DASH]
        rows.append(row)
    widths = [26, 52, 30, 70] if single else [24, 26, 44, 26, 58]
    headings = ["Date and time", "Measured", "Result", "Notes"]
    aligns = ["LEFT", "LEFT", "LEFT", "LEFT"]
    if not single:
        headings.insert(1, "Pile")
        aligns.insert(1, "LEFT")
    pdf.section("Measurements", "observation", f"{len(rows)} measurements" if rows else "",
                needs=pdf.needs_for(rows, widths))
    if rows:
        pdf.data_table(headings, rows, widths, aligns)
    else:
        pdf.nothing("No measurements were recorded.")

    pdf.ln(3)
    pdf.paragraph("About this report: it lists what was recorded in OpenAgri's farm calendar for this compost. "
                  "Check the records with the people who did the work before relying on them.",
                  size=7.6, color=(80, 91, 102))
    return pdf


def process_farm_calendar_data(
    token: dict[str, str],
    pdf_file_name: str,
    calendar_activity_type: str = None,
    data=None,
    operation_id: str = None,
    from_date: datetime.date = None,
    to_date: datetime.date = None,
    parcel_id: str = None,
) -> None:
    """
    Process farm calendar data and generate PDF report
    """
    try:
        if not data:
            if not settings.REPORTING_USING_GATEKEEPER:
                raise HTTPException(
                    status_code=400,
                    detail=f"Data file must be provided if gatekeeper is not used.",
                )
            params = {"format": "json", "activity_type": ""}
            operation_url = f'{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS["operations"]}'
            obs_url = f'{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS["observations"]}'

            observations = []
            materials = []
            operations = []

            # No operation ID we retrieve all data from this type)
            if not operation_id:
                # Check for generic response
                if calendar_activity_type:
                    if calendar_activity_type.strip() != "Compost Operation":
                        params["name"] = calendar_activity_type
                        farm_activity_type_info = make_get_request(
                            url=f'{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS["activity_types"]}',
                            token=token,
                            params=params,
                        )

                        del params["name"]
                        if farm_activity_type_info:

                            params["activity_type"] = farm_activity_type_info[0][
                                "@id"
                            ].split(":")[3]
                            decode_dates_filters(params, from_date, to_date)
                            observations = make_get_request(
                                url=obs_url,
                                token=token,
                                params=params,
                            )
                    else:
                        if parcel_id:
                            params["parcel"] = parcel_id
                        operations = make_get_request(
                            url=operation_url,
                            token=token,
                            params=params,
                        )
                        if operations:
                            for o in operations:
                                id = o["@id"].split(":")[3]
                                decode_dates_filters(params, from_date, to_date)
                                get_farm_operation_data(
                                    id=id,
                                    materials=materials,
                                    params=params,
                                    observations=observations,
                                    token=token,
                                )

            else:
                operation_url = f"{operation_url}{operation_id}/"
                del params["activity_type"]
                logger.info("Delete act from params")
                operation_params = params.copy()
                operations = make_get_request(
                    url=operation_url,
                    token=token,
                    params=operation_params,
                )

                # Operations are not array it is only one element (ID used)
                if not operations:
                    raise HTTPException(
                        status_code=422,
                        detail=f"Couldn't read compost operation {operation_id} from Farm Calendar; it may have been deleted.",
                    )
                operations = [operations]
                if operations:
                    if not calendar_activity_type:
                        id = operations[0]["activityType"]["@id"].split(":")[3]
                        if id:
                            farm_activity_type_info = make_get_request(
                                url=f'{settings.REPORTING_FARMCALENDAR_BASE_URL}{settings.REPORTING_FARMCALENDAR_URLS["activity_types"]}{id}/',
                                token=token,
                                params=params,
                            )
                            calendar_activity_type = farm_activity_type_info["name"]

                    # Filter Observations by date when operation ID is used
                    params_copy = params.copy()
                    decode_dates_filters(params_copy, from_date, to_date)
                    get_farm_operation_data(
                        id=operation_id,
                        materials=materials,
                        params=params_copy,
                        observations=observations,
                        token=token,
                    )

            calendar_data = FarmCalendarData(
                activity_type_info=calendar_activity_type,
                observations=observations,
                farm_activities=operations,
                materials=materials,
            )
        else:
            dt = json.loads(data)
            if dt:
                farm_act = dt.get("@graph", [])
                obs = [x.get("hasMeasurement") for x in farm_act]
                materials = [x.get("hasNestedOperation") for x in farm_act]

                obs = list(itertools.chain.from_iterable(obs)) if obs else []
                materials = (
                    list(itertools.chain.from_iterable(materials)) if obs else []
                )

                try:
                    obs = [o["hasMember"] for o in obs]
                    obs = list(itertools.chain.from_iterable(obs)) if obs else []
                except (KeyError, TypeError):
                    # If this occurs it means we use new data type (not old)
                    # if Except is not enter data used is using old format (old JSONLD example)
                    # This way it is backward compatible (logger.info should stay, because it is not error)
                    logger.info("Data is new format type, proceed as normal.")

                calendar_data = FarmCalendarData(
                    activity_type_info=calendar_activity_type,
                    observations=obs,
                    farm_activities=farm_act,
                    materials=materials,
                )
            else:
                calendar_data = FarmCalendarData(
                    activity_type_info=calendar_activity_type,
                    observations=[],
                    farm_activities=[],
                    materials=[],
                )

        pdf = create_farm_calendar_pdf(calendar_data, token, parcel_id, report_id=pdf_file_name.split("/")[-1])
        pdf_dir = f"{settings.PDF_DIRECTORY}{pdf_file_name}"
        os.makedirs(os.path.dirname(f"{pdf_dir}.pdf"), exist_ok=True)
        pdf.output(f"{pdf_dir}.pdf")
        notify_stress_test_callback(pdf_file_name)

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=400, detail=f"Error processing farm calendar data: {str(e)}"
        ) from e
