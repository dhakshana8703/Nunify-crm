"""Stage source inputs and run promotion in a separate, restartable worker."""

import argparse
import csv
import hashlib
import hmac
import io
import itertools
import json
import re
import secrets
import time
from datetime import date, datetime
from contextlib import closing
from pathlib import Path
from xml.parsers import expat
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile, ZipFile

from flask import Blueprint, abort, current_app, flash, g, jsonify, redirect, render_template, request, session, url_for
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from crm_core import source_runs
from crm_core.directory_fields import DEFAULT_DIRECTORY_POLICY, directory_upload_policy_reason
from crm_core.ingest import evaluate_intake, evaluate_saved
from crm_core.source_worker import SAVED_EXPORT_BATCH_SIZE
from crm_core.source_runs import MAX_COLUMNS, MAX_ROWS
from crm_store import configured_database, connect, initialize as initialize_crm
from ingest_store import FileUploadPreviewStore, SourceStore, account_sources, evidence_for_account
from source_connectors import CVENT_DIR, DIRECTORY_DIR, SAVED_EXPORT_MODULES, configured_saved_exports
from source_run_store import _new_run as _new_run
from source_run_store import SqlSourceRuns, _saved_source_policy, initialize, saved_source_policy
from source_worker_service import work_one as work_source_run
from source_worker_store import SourceWorkerStore
from workflow_store import timestamp, transaction, utcnow
from file_upload_store import (
    account_attributes as read_upload_attributes, ensure_directory_template, mark_upload_runs_preview_stale,
    error_rows as upload_error_rows, matching_content, queue_confirmed_run,
    register_source as register_upload_source, row_states as upload_row_states,
    run_config as file_upload_config, run_summary as file_upload_summary, save_mapping as persist_upload_mapping,
    save_filters as persist_upload_filters, save_template as persist_upload_template, staged_rows,
    templates as list_upload_templates, mark_preview as persist_upload_preview, confirm as confirm_file_upload,
    upload_source as read_upload_source,
)
from crm_core.file_uploads import (
    FIELD_LABELS, MAX_FILE_COLUMNS, MAX_FILE_ROWS, map_row, matches_filters, preview_rows,
    suggest_mapping, validate_defaults, validate_filters, validate_mapping,
)
from crm_core.account_profile import ORGANIZATION_TYPES


bp = Blueprint("source_ops", __name__)
MAX_UPLOAD = 50 * 1024 * 1024
MAX_API_REQUEST = 2 * 1024 * 1024


@bp.before_app_request
def limit_upload_request_size():
    # Run before app-level CSRF form parsing while keeping non-upload and anonymous requests capped at 12 MiB.
    if request.endpoint == "source_ops.upload" and session.get("user_id"):
        request.max_content_length = MAX_UPLOAD + 2 * 1024 * 1024


def _cell(value):
    return "" if value is None else str(value).strip()


def _file_rows(matrix):
    headers = [_cell(item) for item in next(matrix, [])]
    while headers and not headers[-1].strip():
        headers.pop()
    folded = [header.casefold() for header in headers]
    if (not headers or len(headers) > MAX_FILE_COLUMNS or not all(header.strip() for header in headers)
            or len(folded) != len(set(folded))):
        raise ValueError(f"Use unique, non-empty headers with no more than {MAX_FILE_COLUMNS} columns.")

    rows = []
    for row_number, values in enumerate(matrix, 2):
        if not any(_cell(value) for value in values):
            continue
        if any(_cell(value) for value in values[len(headers):]):
            raise ValueError(f"Row {row_number} contains data beyond the headers.")
        if len(rows) >= MAX_FILE_ROWS:
            raise ValueError(f"Use no more than {MAX_FILE_ROWS:,} non-empty data rows per sheet.")
        rows.append((row_number, dict(zip(headers, values))))
    if not rows:
        raise ValueError("The file has no data rows.")
    return rows


def _upload_content(upload):
    filename = Path(upload.filename).name
    content = upload.stream.read(MAX_UPLOAD + 1)
    if len(content) > MAX_UPLOAD:
        raise ValueError("Use a CSV, Excel or JSON file no larger than 50 MiB.")
    return filename, content


def _json_rows(content):
    try:
        text = content.decode("utf-8-sig")
        del content
        data = json.loads(text)
        del text
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("Could not read this JSON file.") from None
    if not isinstance(data, list) or not data:
        raise ValueError("The JSON file must contain a non-empty list of record objects.")
    header_folds = {}
    rows = []
    for row_number, record in enumerate(data, 1):
        if not isinstance(record, dict):
            raise ValueError(f"Record {row_number} in the JSON file must be an object.")
        if not any(_cell(value) for value in record.values()):
            continue
        if len(rows) >= MAX_FILE_ROWS:
            raise ValueError(f"Use no more than {MAX_FILE_ROWS:,} non-empty data rows.")
        normalized_row = {}
        for raw_key, value in record.items():
            header = _cell(raw_key)
            if not header:
                raise ValueError(f"Use unique, non-empty headers with no more than {MAX_FILE_COLUMNS} columns.")
            folded = header.casefold()
            existing = header_folds.get(folded)
            if existing is None:
                if len(header_folds) >= MAX_FILE_COLUMNS:
                    raise ValueError(f"Use unique, non-empty headers with no more than {MAX_FILE_COLUMNS} columns.")
                header_folds[folded] = header
            elif existing != header:
                raise ValueError(f"Use unique, non-empty headers with no more than {MAX_FILE_COLUMNS} columns.")
            if isinstance(value, (dict, list)):
                raise ValueError(f"Row {row_number} contains nested objects or arrays; flatten columns first.")
            normalized_row[header] = value
        rows.append((row_number, normalized_row))
    if not rows or not header_folds:
        raise ValueError("The file has no data rows.")
    return list(header_folds.values()), rows


def _workbook_sheets(filename, content):
    suffix = Path(filename).suffix.lower()
    if suffix == ".xlsx":
        data = io.BytesIO(content)
        with ZipFile(data) as zipped:
            _verify_workbook_xml(zipped)
        data.seek(0)
        workbook = load_workbook(data, read_only=True, keep_links=False, data_only=True)
        try:
            return workbook.sheetnames
        finally:
            workbook.close()
    if suffix == ".xls":
        import xlrd

        try:
            workbook = xlrd.open_workbook(file_contents=content, on_demand=True, formatting_info=True)
        except (xlrd.XLRDError, OSError, ValueError, EOFError):
            raise ValueError("Could not read this legacy .xls workbook.") from None
        try:
            return workbook.sheet_names()
        finally:
            workbook.release_resources()
    return []


def _uploaded_rows(upload, selected_sheet=None):
    filename, content = _upload_content(upload)
    digest = hashlib.sha256(content).hexdigest()
    suffix = Path(filename).suffix.lower()
    if suffix == ".csv":
        rows = _file_rows(csv.reader(io.StringIO(content.decode("utf-8-sig"))))
        return filename, "", list(rows[0][1]), rows, digest
    if suffix == ".json":
        headers, rows = _json_rows(content)
        return filename, "", headers, rows, digest
    sheets = _workbook_sheets(filename, content)
    if not sheets:
        raise ValueError("Choose a .csv, .xlsx, .xls or .json file.")
    if selected_sheet not in sheets:
        if len(sheets) == 1:
            selected_sheet = sheets[0]
        else:
            return filename, None, sheets, None, digest
    if suffix == ".xlsx":
        data = io.BytesIO(content)
        workbook = load_workbook(data, read_only=True, keep_links=False, data_only=True)
        try:
            sheet = workbook[selected_sheet]
            sheet.reset_dimensions()
            matrix = ([ _spreadsheet_cell(cell) for cell in row ]
                      for row in sheet.iter_rows(max_col=MAX_FILE_COLUMNS + 1, values_only=False))
            headers = [_cell(item) for item in next(matrix, [])]
            rows = _file_rows(itertools.chain((headers,), matrix))
            return filename, selected_sheet, list(rows[0][1]), rows, digest
        finally:
            workbook.close()
    if suffix == ".xls":
        import xlrd

        try:
            workbook = xlrd.open_workbook(file_contents=content, on_demand=True, formatting_info=True)
        except (xlrd.XLRDError, OSError, ValueError, EOFError):
            raise ValueError("Could not read this legacy .xls workbook.") from None
        try:
            sheet = workbook.sheet_by_name(selected_sheet)
            if sheet.ncols > MAX_FILE_COLUMNS + 1:
                raise ValueError(f"Use no more than {MAX_FILE_COLUMNS} columns.")
            def read_rows():
                for row_index in range(sheet.nrows):
                    values = []
                    for cell in sheet.row(row_index):
                        values.append(_legacy_xls_cell(cell, workbook, xlrd))
                    yield values
            matrix = read_rows()
            header_values = next(matrix, [])
            headers = [_cell(item) for item in header_values]
            rows = _file_rows(itertools.chain((headers,), matrix))
            return filename, selected_sheet, list(rows[0][1]), rows, digest
        finally:
            workbook.release_resources()
    raise ValueError("Choose a .csv, .xlsx, .xls or .json file.")


def _verify_workbook_xml(zipped):
    def reject_doctype(*_args):
        raise ValueError("Excel uploads cannot contain a document type declaration.")

    members = zipped.infolist()
    if sum(member.file_size for member in members) > 100 * 1024 * 1024:
        raise ValueError("The workbook is too large after opening.")
    for member in members:
        if member.filename.lower().endswith((".xml", ".rels", ".vml")):
            parser = expat.ParserCreate()
            parser.StartDoctypeDeclHandler = reject_doctype
            with zipped.open(member) as contents:
                parser.ParseFile(contents)


def _spreadsheet_cell(cell):
    """Read cached workbook values without executing formulas."""
    value = cell.value
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    number_format = str(getattr(cell, "number_format", "") or "")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if re.fullmatch(r"0+", number_format) and float(value).is_integer():
            return f"{int(value):0{len(number_format)}d}"
        if float(value).is_integer():
            return int(value)
    return value


def _legacy_xls_cell(cell, workbook, xlrd):
    """Read cached XLS values and preserve simple display formats such as phone padding."""
    value = cell.value
    if cell.ctype == xlrd.XL_CELL_DATE:
        try:
            return xlrd.xldate.xldate_as_datetime(value, workbook.datemode).isoformat()
        except (ValueError, OverflowError):
            return ""
    if cell.ctype == xlrd.XL_CELL_ERROR:
        return ""
    if cell.ctype == xlrd.XL_CELL_NUMBER and not isinstance(value, bool):
        format_string = ""
        try:
            format_key = workbook.xf_list[cell.xf_index].format_key
            format_string = workbook.format_map[format_key].format_str
        except (AttributeError, IndexError, KeyError, TypeError):
            pass
        if re.fullmatch(r"0+", str(format_string)) and float(value).is_integer():
            return f"{int(value):0{len(format_string)}d}"
        if float(value).is_integer():
            return int(value)
    return value


def work_one(connection, *, cvent_dir=CVENT_DIR, directory_dir=DIRECTORY_DIR, connectors=None):
    """Adapt configured readers and run one pending source job."""
    return work_source_run(connection, cvent_dir=cvent_dir, directory_dir=directory_dir, connectors=connectors,
                           clock=utcnow, saved_evaluator=evaluate_saved, batch_size=SAVED_EXPORT_BATCH_SIZE)


def _saved_export_run(connection, run_id):
    return SourceWorkerStore(connection).saved_run(run_id)


def _admin_db(connection=None):
    from workflow_web import current_user_for_write, db

    user = current_user_for_write(connection) if connection is not None else g.crm_user
    try:
        source_runs.require_source_admin(user)
    except PermissionError:
        abort(403)
    return connection if connection is not None else db()


def _require_saved_export(slug):
    try:
        return source_runs.saved_connector(slug, SAVED_EXPORT_MODULES, current_app.config["SOURCE_CONNECTORS"])
    except LookupError:
        abort(404)
    except source_runs.SourceRunConflict as error:
        abort(409, str(error))


def _connector_available(run):
    return source_runs.connector_available(run, current_app.config["SOURCE_CONNECTORS"])


def _run_details(connection, run_id):
    run = SqlSourceRuns(connection).run(run_id)
    if run is None:
        abort(404)
    return run


def _history_page_size():
    size = request.args.get("page_size", 25, type=int)
    return size if size in {25, 50, 100} else 25


def _saved_directory_policy(connection):
    return saved_source_policy(connection, "directory", DEFAULT_DIRECTORY_POLICY)


def _save_directory_policy_form(connection, form):
    store = SqlSourceRuns(connection)
    defaults = _saved_directory_policy(connection)
    policy = source_runs.listing_policy(
        defaults,
        form.get("min_members", defaults["min_members"]),
        {field: form.get(field) for field in ("types", "include", "exclude")},
    )
    before = store.saved_policy("directory")
    changed = before != policy
    if changed or before is None:
        store.save_policy("directory", policy)
    if changed:
        store.record(g.crm_user["id"], "source_policy_changed", {
            "source": "directory", "before": before, "after": policy,
        })
    return policy, changed


def _file_upload_preview(connection, run_id, filters=None):
    config = file_upload_config(connection, run_id)
    if config is None:
        raise ValueError("This is not a file upload run.")
    run = _run_details(connection, run_id)
    filters = validate_filters(config["filters"] if filters is None else filters, config["headers"])
    repository = FileUploadPreviewStore(connection)
    directory_policy = _saved_directory_policy(connection) if run["source_slug"] == "directory" else None

    result = preview_rows(
        staged_rows(connection, run_id), config["mapping"], config["defaults"], config["keep_columns"], filters,
        lambda payload: evaluate_intake(repository, run["source_slug"], payload, preview=True),
        run_id=run_id, source_slug=run["source_slug"],
        content_sha256=config["content_sha256"], sheet_name=config["sheet_name"],
        policy_reason=(lambda raw, payload: directory_upload_policy_reason(raw, payload, directory_policy))
        if directory_policy is not None else None,
        domain_blocked=repository.organization_blocked if directory_policy is not None else None,
    )
    source_slug = run["source_slug"]
    counts = dict(result["counts"])
    counts["filtered"] = result["filtered"]
    persist_upload_preview(connection, run_id, result["rows"], counts, result["samples"], filters)
    return result, config, source_slug


@bp.get("/sources")
def index():
    from scraper_ingest import get_promotion

    connection = _admin_db()
    store = SqlSourceRuns(connection)
    connectors = current_app.config["SOURCE_CONNECTORS"]
    sources = store.source_list()
    search = request.args.get("search", "")[:100].strip()
    source = request.args.get("source", "")[:40]
    state = request.args.get("state", "")[:20]
    oldest = request.args.get("order") == "oldest"
    runs, pagination = store.run_list(search=search, source=source, state=state, oldest=oldest,
                                      size=_history_page_size(), page=request.args.get("page", 1, type=int))
    promotion_modes = {item["slug"]: get_promotion(connection, item["slug"])
                       for item in sources if item["adapter"] == "external"}
    defaults = _saved_directory_policy(connection)
    cvent_latest = store.latest_source_run_summary("cvent")
    directory_latest = store.latest_source_run_summary("directory")
    active_runs = store.active_runs_by_source()
    from collector_store import SqlCollectorStore
    cstore = SqlCollectorStore(connection)
    collector_states = {item["slug"]: cstore.collector_state(item["slug"]) for item in sources if item["adapter"] in ("cvent", "directory")}
    listing_summaries = {item["slug"]: cstore.listing_summary(item["slug"]) for item in sources if item["adapter"] in ("cvent", "directory")}
    external_latest = {
        item["slug"]: store.latest_source_run_summary(item["slug"])
        for item in sources if item["adapter"] == "external"
    }
    return render_template("sources.html", sources=sources, runs=runs, search=search, source_filter=source,
                           state=state, order="ASC" if oldest else "DESC", directory_defaults=defaults,
                           cvent_latest=cvent_latest, directory_latest=directory_latest,
                           external_latest=external_latest, active_runs=active_runs,
                           collector_states=collector_states, listing_summaries=listing_summaries,
                           saved_exports=connectors, health_events=store.health_events(), promotion_modes=promotion_modes,
                           pagination=pagination,
                           upload_sources=[item for item in sources if item["adapter"] in {"upload", "external", "directory"}],
                           upload_templates={item["slug"]: list_upload_templates(connection, item["slug"])
                                             for item in sources if item["adapter"] in {"upload", "external", "directory"}})


@bp.get("/sources/runs/<int:run_id>")
def run_detail(run_id):
    connection = _admin_db()
    store = SqlSourceRuns(connection)
    run = _run_details(connection, run_id)
    full_import = _saved_export_run(connection, run_id)
    upload_config = file_upload_config(connection, run_id)
    counts = store.row_counts(run_id)
    result_filter = request.args.get("result", "")
    if result_filter not in counts:
        result_filter = ""
    search = request.args.get("search", "").strip()[:100]
    newest = request.args.get("order") == "desc"
    rows, pagination = store.rows(run_id, result=result_filter, search=search, newest=newest,
                                  size=_history_page_size(), page=request.args.get("page", 1, type=int))
    upload_states = upload_row_states(connection, run_id, [row["row_number"] for row in rows]) if upload_config and rows else {}
    rendered_rows = []
    for row in rows:
        raw = json.loads(row["payload_json"])
        result, detail = row["result"], row["detail"]
        if upload_config:
            state = upload_states.get(row["row_number"])
            if state:
                raw = json.loads(state["data_json"])
                if state["status"] == "filtered":
                    result = "filtered"
                elif row["result"] != "staged":
                    result = row["result"]
                else:
                    result = state["preview_category"] or state["status"]
                detail = row["detail"] or state["detail"]
            rendered_rows.append(dict(row, record=raw, result=result, detail=detail,
                                      upload_status=state["status"] if state else "staged"))
            continue
        if run["state"] == "ready" and not full_import:
            result, detail = evaluate_intake(SourceStore(connection), run["source_slug"], raw, preview=True)
        if run["adapter"] in {"cvent", "directory"}:
            raw = raw["raw"]
        rendered_rows.append(dict(row, record=raw, result=result, detail=detail))
    live_preview_counts = None
    if run["state"] == "ready" and not full_import and not upload_config:
        source_repo = SourceStore(connection)
        live_preview_counts = store.preview_counts(
            run_id, lambda payload: evaluate_intake(source_repo, run["source_slug"], payload, preview=True),
        )
    return render_template("sources_run.html", run=run, rows=rendered_rows, counts=counts,
                           live_preview_counts=live_preview_counts,
                           full_import=full_import, search=search, result_filter=result_filter,
                           order="DESC" if newest else "ASC", connector_available=_connector_available(run),
                           directory_policy=json.loads(full_import["policy_json"]) if full_import else (
                               _saved_directory_policy(connection) if upload_config and run["source_slug"] == "directory" else None
                           ),
                           pagination=pagination, upload_config=upload_config,
                           upload_templates=list_upload_templates(connection, run["source_slug"]) if upload_config else [],
                           upload_field_labels=FIELD_LABELS,
                           organization_types=ORGANIZATION_TYPES,
                           upload_duplicate=file_upload_summary(connection, upload_config["duplicate_run_id"])
                           if upload_config and upload_config["duplicate_run_id"] else None)


@bp.get("/sources/runs/<int:run_id>/status")
def run_status(run_id):
    run = _run_details(_admin_db(), run_id)
    return jsonify(state=run["state"], attempts=run["attempts"])


@bp.get("/sources/runs/<int:run_id>/errors.csv")
def upload_errors(run_id):
    connection = _admin_db()
    run = _run_details(connection, run_id)
    config = file_upload_config(connection, run_id)
    if config is None:
        abort(404)
    rows = upload_error_rows(connection, run_id)

    def safe(value):
        text_value = "" if value is None else str(value)
        if text_value.lstrip(" \t\r\n")[:1] in {"=", "+", "-", "@"}:
            return "'" + text_value
        return text_value

    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow([safe(value) for value in ("sheet", "row_number", "status", "reason", *config["headers"])])
    for row in rows:
        original = json.loads(row["data_json"])
        status = row["status"]
        reason = row["detail"] or ("Pending preview or worker processing." if status == "staged" else "")
        writer.writerow([safe(row["sheet_name"]), safe(row["row_number"]), safe(status), safe(reason),
                         *(safe(original.get(header)) for header in config["headers"])])
    with transaction(connection):
        _admin_db(connection)
        SqlSourceRuns(connection).record(g.crm_user["id"], "source_upload_error_export", {
            "run_id": run_id, "source_slug": run["source_slug"], "row_count": len(rows),
        })
    response = current_app.response_class(output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f'attachment; filename="upload-{run_id}-errors.csv"'
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/sources/upload")
def upload():
    connection = _admin_db()
    _admin_db(connection)
    try:
        incoming = request.files.get("source_file")
        if not incoming or not incoming.filename:
            raise ValueError("Choose a CSV, XLSX, XLS or JSON file.")
        filename, sheet_name, headers, rows, digest = _uploaded_rows(incoming, request.form.get("sheet_name"))
    except (BadZipFile, InvalidFileException, UnicodeError, csv.Error, ValueError, ParseError, expat.ExpatError,
            OSError, KeyError, IndexError, RuntimeError) as exc:
        flash(str(exc) if type(exc) is ValueError else "Could not read this CSV, Excel or JSON file.", "error")
        return redirect(url_for("source_ops.index"), code=303)
    except ImportError:
        flash("Legacy .xls support is unavailable on this server. Install the configured xlrd dependency.", "error")
        return redirect(url_for("source_ops.index"), code=303)
    if rows is None:
        return render_template("source_upload_sheet.html", filename=filename, sheet_names=headers,
                               source_slug=request.form.get("source_slug", "upload"),
                               source_name=request.form.get("source_name", "")), 200

    source_choice = request.form.get("source_slug", "upload") or "upload"
    try:
        with transaction(connection):
            _admin_db(connection)
            if source_choice == "__new__":
                source_slug = register_upload_source(connection, request.form.get("source_name", ""))
            else:
                source = read_upload_source(connection, source_choice)
                if source is None or source["adapter"] not in {"upload", "external", "directory"}:
                    abort(400, "Choose an upload source or create a new file-upload source.")
                source_slug = source["slug"]
            if source_slug == "directory":
                ensure_directory_template(connection, g.crm_user["id"])
            saved_templates = list_upload_templates(connection, source_slug)
            template_name = request.form.get("template_name", "")
            template = next((item for item in saved_templates if item["template_name"] == template_name), None)
            if template is None and saved_templates and not template_name:
                template = saved_templates[0]
            candidate_keep = [header for header in (template["keep_columns"] if template else []) if header in headers]
            mapping = suggest_mapping(headers, template["mapping"] if template else None, keep_columns=candidate_keep)
            defaults = validate_defaults(template["defaults"] if template else {})
            mapped_headers = set(mapping.values())
            keep_columns = [header for header in candidate_keep if header not in mapped_headers]
            duplicate = matching_content(connection, digest)
            run_id = SqlSourceRuns(connection).stage_file_upload(
                source_slug, filename, rows, actor_id=g.crm_user["id"], digest=digest, sheet_name=sheet_name,
                headers=headers, mapping=mapping, defaults=defaults, keep_columns=keep_columns,
                duplicate_run_id=duplicate["run_id"] if duplicate else None,
            )
            SqlSourceRuns(connection).record(g.crm_user["id"], "source_upload_staged", {
                "run_id": run_id, "source_slug": source_slug, "filename": filename, "sheet_name": sheet_name or "",
                "row_count": len(rows), "content_sha256": digest,
            })
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("source_ops.index"), code=303)
    return redirect(url_for("source_ops.run_detail", run_id=run_id), code=303)


@bp.post("/sources/runs/<int:run_id>/mapping")
def save_upload_mapping(run_id):
    connection = _admin_db()
    try:
        with transaction(connection):
            _admin_db(connection)
            run = _run_details(connection, run_id)
            config = file_upload_config(connection, run_id)
            if config is None or run["state"] != "ready" or config["confirmed"]:
                abort(409, "The upload mapping is no longer editable.")
            mapping = validate_mapping(config["headers"], {
                field: request.form.get(f"mapping_{field}", "") for field, _label in FIELD_LABELS
            })
            defaults = validate_defaults({
                "organization_type": request.form.get("default_organization_type", ""),
                "platform": request.form.get("default_platform", ""),
                "region": request.form.get("default_region", ""),
                "tags": request.form.get("default_tags", ""),
            })
            keep_columns = request.form.getlist("keep_columns")
            if len(keep_columns) > MAX_FILE_COLUMNS or any(header not in config["headers"] for header in keep_columns):
                raise ValueError("Choose only columns present in this upload.")
            persist_upload_mapping(connection, run_id, mapping, defaults, keep_columns, g.crm_user["id"])
            template_name = request.form.get("template_name", "").strip()
            if request.form.get("save_template") == "yes":
                if not template_name:
                    raise ValueError("Enter a name for the mapping template.")
                persist_upload_template(connection, run["source_slug"], template_name, mapping, defaults,
                                        keep_columns, g.crm_user["id"])
            SqlSourceRuns(connection).record(g.crm_user["id"], "source_upload_mapping_saved", {
                "run_id": run_id, "source_slug": run["source_slug"],
                "template_name": template_name if request.form.get("save_template") == "yes" else "",
                "mapped_fields": len(mapping), "kept_columns": len(keep_columns),
            })
            _file_upload_preview(connection, run_id, config["filters"])
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("source_ops.run_detail", run_id=run_id), code=303)
    return redirect(url_for("source_ops.run_detail", run_id=run_id), code=303)


@bp.post("/sources/runs/<int:run_id>/preview")
def preview_upload(run_id):
    connection = _admin_db()
    try:
        with transaction(connection):
            _admin_db(connection)
            run = _run_details(connection, run_id)
            config = file_upload_config(connection, run_id)
            if config is None or run["state"] in {"queued", "running"}:
                abort(409, "This upload cannot be previewed while its worker is active.")
            filters = []
            for index in (1, 2):
                column = request.form.get(f"filter_{index}_column", "")
                if not column:
                    continue
                operator = request.form.get(f"filter_{index}_operator", "")
                if operator == "gte":
                    filters.append({"column": column, "operator": operator,
                                    "value": request.form.get(f"filter_{index}_value", "")})
                elif operator == "in":
                    filters.append({"column": column, "operator": operator,
                                    "values": request.form.get(f"filter_{index}_values", "")})
            filters = validate_filters(filters, config["headers"])
            persist_upload_filters(connection, run_id, filters)
            preview, config, source_slug = _file_upload_preview(connection, run_id, filters)
            SqlSourceRuns(connection).record(g.crm_user["id"], "source_upload_previewed", {
                "run_id": run_id, "source_slug": source_slug,
                "selected_count": sum(1 for _row, (_category, _detail, selected) in preview["rows"].items() if selected),
                "filtered_count": preview["filtered"], "preview_counts": preview["counts"],
            })
    except ValueError as error:
        flash(str(error), "error")
    return redirect(url_for("source_ops.run_detail", run_id=run_id), code=303)


@bp.post("/sources/directory/policy")
def save_directory_policy():
    connection = _admin_db()
    stale_count = 0
    try:
        with transaction(connection):
            _admin_db(connection)
            _policy, changed = _save_directory_policy_form(connection, request.form)
            if changed:
                stale_count = mark_upload_runs_preview_stale(connection, "directory")
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("source_ops.index"), code=303)
    if stale_count:
        flash(
            f"Directory promotion filter saved. {stale_count} staged run(s) marked as needing re-preview before promotion.",
            "success",
        )
    else:
        flash("Directory promotion filter saved.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/<slug>/queue")
def queue(slug):
    connection = _admin_db()
    connector = _require_saved_export(slug)
    return _queue_saved_export(connection, slug, connector, _saved_source_policy(connection, slug, connector))


def _queue_saved_export(connection, source, connector, policy, *, save_policy=False):
    with transaction(connection):
        _admin_db(connection)
        run_id, message = source_runs.queue_saved_export(
            SqlSourceRuns(connection), source, connector.adapter.FILE_NAME, policy, g.crm_user["id"],
            save_policy=save_policy,
        )
    if message:
        flash(message, "error")
    return redirect(url_for("source_ops.run_detail", run_id=run_id), code=303)


@bp.post("/sources/runs/<int:run_id>/queue")
def queue_run(run_id):
    connection = _admin_db()
    warning = None
    message = None
    try:
        with transaction(connection):
            _admin_db(connection)
            run = _run_details(connection, run_id)
            config = file_upload_config(connection, run_id)
            if config is None:
                message = source_runs.queue_run_again(
                    SqlSourceRuns(connection), run, current_app.config["SOURCE_CONNECTORS"],
                    g.crm_user["id"], utcnow(),
                )
            else:
                if run["state"] not in {"ready", "failed", "complete", "partial"}:
                    abort(409, "This file upload is already queued or running.")
                if not config["configured"]:
                    abort(409, "Save a valid column mapping before promoting this upload.")
                if config.get("preview_stale"):
                    abort(409, "Directory promotion rules changed since this preview. Recalculate and review the preview before confirming promotion.")
                validate_mapping(config["headers"], config["mapping"])
                preview, config, source_slug = _file_upload_preview(connection, run_id, config["filters"])
                selected_count = sum(1 for _row, (_category, _detail, selected) in preview["rows"].items() if selected)
                active = SqlSourceRuns(connection).active(source_slug)
                if active and active["id"] != run_id:
                    abort(409, "Another run for this source is queued or in progress.")
                if config["duplicate_run_id"] and request.form.get("allow_duplicate_file") != "yes":
                    warning = f"This file has the same contents as run #{config['duplicate_run_id']}. Review the warning and confirm again to continue."
                else:
                    confirmed_policy = _saved_directory_policy(connection) if source_slug == "directory" else None
                    if confirm_file_upload(connection, run_id, config["filters"], policy=confirmed_policy):
                        if not queue_confirmed_run(connection, run_id, timestamp(utcnow())):
                            abort(409, "This upload has already been queued or processed.")
                        SqlSourceRuns(connection).record(g.crm_user["id"], "source_upload_confirmed", {
                            "run_id": run_id, "source_slug": source_slug,
                            "selected_count": selected_count,
                        })
                    else:
                        abort(409, "Recalculate and review the preview before promoting this upload.")
    except source_runs.SourceRunConflict as error:
        abort(409, str(error))
    if warning:
        flash(warning, "error")
    elif message:
        flash(message, "error")
    return redirect(url_for("source_ops.run_detail", run_id=run_id), code=303)


@bp.post("/sources/<slug>/schedule")
def schedule(slug):
    connection = _admin_db()
    _require_saved_export(slug)
    cadence = request.form.get("cadence")
    day_field = "weekday" if cadence == "weekly" else "month_day"
    try:
        with transaction(connection):
            _admin_db(connection)
            source_runs.save_schedule(
                SqlSourceRuns(connection), slug, g.crm_user["id"], utcnow(), cadence=cadence,
                days=request.form.get("schedule_days", type=int), zone=request.form.get("timezone", ""),
                clock=request.form.get("local_time", ""), day=request.form.get(day_field, type=int),
            )
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("source_ops.index"), code=303)
    flash("Schedule updated.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/<slug>/stop")
def stop_run(slug):
    connection = _admin_db()
    with transaction(connection):
        _admin_db(connection)
        stopped_id = SqlSourceRuns(connection).stop_active_run(slug, g.crm_user["id"], utcnow())
    if stopped_id is None:
        flash("No active run to stop for this source.", "error")
    else:
        flash(f"Stopped run #{stopped_id}.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/<slug>/enabled")
def toggle_enabled(slug):
    from collector_store import SqlCollectorStore

    connection = _admin_db()
    enabled = request.form.get("enabled") == "1"
    with transaction(connection):
        _admin_db(connection)
        SqlCollectorStore(connection).set_enabled(slug, enabled, utcnow())
        SqlSourceRuns(connection).record(g.crm_user["id"], "source_policy_changed", {
            "source": slug, "collector_enabled": enabled,
        })
    flash(f"Collector {'enabled' if enabled else 'disabled'} for {slug}.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/<slug>/collector-settings")
def collector_settings(slug):
    from collector_store import SqlCollectorStore

    connection = _admin_db()
    delay_min = request.form.get("delay_min_seconds", "")
    delay_max = request.form.get("delay_max_seconds", "")
    try:
        with transaction(connection):
            _admin_db(connection)
            low, high = SqlCollectorStore(connection).save_delay_bounds(slug, delay_min, delay_max, utcnow())
            SqlSourceRuns(connection).record(g.crm_user["id"], "source_policy_changed", {
                "source": slug, "delay_min_seconds": low, "delay_max_seconds": high,
            })
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("source_ops.index"), code=303)
    flash(f"Collection delay updated to {low:g}-{high:g} seconds for {slug}.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/<slug>/full-refresh")
def full_refresh(slug):
    from collector_store import SqlCollectorStore
    from crm_core.directory_collector import CollectorCursor, reset_cursor_for_full_refresh

    connection = _admin_db()
    connector = _require_saved_export(slug)
    with transaction(connection):
        _admin_db(connection)
        cstore = SqlCollectorStore(connection)
        cur = CollectorCursor.from_dict(cstore.collector_state(slug)["cursor"])
        cstore.save_collector_cursor(slug, reset_cursor_for_full_refresh(cur).to_dict(), utcnow())
        run_id, message = source_runs.queue_saved_export(
            SqlSourceRuns(connection), slug, connector.adapter.FILE_NAME,
            _saved_source_policy(connection, slug, connector), g.crm_user["id"],
        )
    if message:
        flash(message, "error")
    else:
        flash(f"Queued full refresh run #{run_id}.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/<slug>/resume/<int:run_id>")
def resume_run(slug, run_id):
    connection = _admin_db()
    with transaction(connection):
        _admin_db(connection)
        store = SqlSourceRuns(connection)
        if store.active(slug) is not None:
            abort(409, "Another run for this source is already active.")
        row = store.run_details(run_id)
        if row is None or row["source_slug"] != slug or row["state"] != "failed":
            abort(404, "Failed run not found for this source.")
        store.requeue_failed_run(run_id)
    flash(f"Resumed run #{run_id}.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/sources/keys")
def create_key():
    connection = _admin_db()
    name = request.form.get("name", "").strip()
    slug = request.form.get("slug", "").strip()
    key = secrets.token_urlsafe(32)
    digest = hashlib.sha256(key.encode()).hexdigest()
    try:
        with transaction(connection):
            _admin_db(connection)
            source_runs.register_key(SqlSourceRuns(connection), slug, name, digest, g.crm_user["id"])
    except source_runs.SourceRunConflict:
        abort(409)
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("source_ops.index"), code=303)
    return render_template("sources_key.html", slug=slug, new_key=key), 200, {"Cache-Control": "no-store"}


@bp.post("/sources/<slug>/keys/revoke")
def revoke_key(slug):
    connection = _admin_db()
    with transaction(connection):
        _admin_db(connection)
        source_runs.revoke_key(SqlSourceRuns(connection), slug, g.crm_user["id"])
    flash("Source key revoked.", "success")
    return redirect(url_for("source_ops.index"), code=303)


@bp.post("/api/sources/<slug>/ingest")
def ingest(slug):
    from workflow_web import db

    connection = db()
    store = SqlSourceRuns(connection)
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    key_hash = hashlib.sha256(token.encode()).hexdigest()
    if scheme.casefold() != "bearer" or not token or not hmac.compare_digest(store.key_digest(slug) or "", key_hash):
        return jsonify(error="Source key is missing or invalid."), 401
    raw = request.stream.read(MAX_API_REQUEST + 1)
    if len(raw) > MAX_API_REQUEST:
        return jsonify(error="The request is larger than 2 MiB."), 413
    try:
        body = json.loads(raw)
    except (ValueError, UnicodeError, RecursionError):
        return jsonify(error="Send a JSON object with idempotency_key and records."), 400
    try:
        key, rows, digest = source_runs.legacy_request(body)
        with transaction(connection):
            run_id, state, created = source_runs.submit_legacy_batch(store, slug, key_hash, key, digest, rows)
    except source_runs.SourceRunConflict as error:
        return jsonify(error=str(error)), 409
    except PermissionError as error:
        return jsonify(error=str(error)), 401
    except ValueError as error:
        return jsonify(error=str(error)), 400
    return jsonify(run_id=run_id, state=state), 202 if created else 200


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="SQLite file or PostgreSQL URL. Defaults to DATABASE_URL when set.")
    parser.add_argument("--cvent-dir", type=Path, default=CVENT_DIR)
    parser.add_argument("--directory-dir", type=Path, default=DIRECTORY_DIR)
    parser.add_argument("--once", action="store_true", help="Process queued and due runs, then exit.")
    args = parser.parse_args()
    from workflow_store import initialize as initialize_workflow

    database = args.db or configured_database()
    connectors = configured_saved_exports(cvent_dir=args.cvent_dir, directory_dir=args.directory_dir)
    initialize_crm(database)
    with closing(connect(database)) as connection:
        initialize_workflow(connection)
        initialize(connection)
        while True:
            run_id = work_one(connection, connectors=connectors)
            if run_id is not None:
                print(f"Processed source run {run_id}.", flush=True)
            elif args.once:
                break
            else:
                time.sleep(2)
