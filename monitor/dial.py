"""Seat side of the three-digit paper short-code workflow."""
import json
import os
import sqlite3
import uuid

from monitor.seats import read_operator
from rehearsal_contract import Problem, exact_fields, label, position, short_code
from release.dial_documents import envelope, parse
from release.distribution import decode_edition


SCHEMA = """
CREATE TABLE IF NOT EXISTS dial_grants (
    grant_id TEXT PRIMARY KEY,
    seat TEXT NOT NULL,
    issuer TEXT NOT NULL,
    return_mode TEXT NOT NULL CHECK (return_mode IN ('code', 'grant')),
    created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dial_code_allocations (
    seat TEXT NOT NULL,
    code TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('allocated', 'printed', 'returned')),
    PRIMARY KEY (seat, code, grant_id),
    FOREIGN KEY (grant_id) REFERENCES dial_grants(grant_id)
);
CREATE TABLE IF NOT EXISTS dial_prints (
    seat TEXT NOT NULL,
    code TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    edition INTEGER NOT NULL,
    origin TEXT NOT NULL,
    package TEXT NOT NULL,
    PRIMARY KEY (seat, code, grant_id)
);
CREATE TABLE IF NOT EXISTS dial_documents (
    doc_id TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dial_requests (
    seat TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    request TEXT NOT NULL,
    parameters TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (seat, endpoint, request)
);
CREATE TABLE IF NOT EXISTS dial_listen_events (
    sequence INTEGER PRIMARY KEY,
    seat TEXT NOT NULL,
    request TEXT NOT NULL,
    code TEXT NOT NULL,
    grant_id TEXT NOT NULL,
    issuer TEXT NOT NULL,
    edition INTEGER NOT NULL,
    frame INTEGER NOT NULL CHECK (frame > 0),
    operator TEXT NOT NULL,
    sample INTEGER NOT NULL CHECK (sample BETWEEN -127 AND 127),
    origin TEXT NOT NULL,
    UNIQUE (seat, request)
);
CREATE TABLE IF NOT EXISTS dial_sequences (
    seat TEXT PRIMARY KEY,
    next_sequence INTEGER NOT NULL
);
"""


# 全席统一口径，默认逐码交回，可用 DIAL_RETURN_MODE 选择整单结清做联排核验。
RETURN_MODE = os.environ.get("DIAL_RETURN_MODE", "code")


def _mode():
    mode = RETURN_MODE
    if mode not in ("code", "grant"):
        raise Problem(500, "invalid_return_mode_configuration")
    return mode


def _memo(db, seat, endpoint, request, parameters, build):
    row = db.execute(
        """SELECT result FROM dial_requests
           WHERE seat = ? AND endpoint = ? AND request = ?""",
        (seat, endpoint, request),
    ).fetchone()
    if row is not None:
        stored = db.execute(
            "SELECT parameters FROM dial_requests WHERE seat = ? AND endpoint = ? AND request = ?",
            (seat, endpoint, request),
        ).fetchone()
        if json.loads(stored["parameters"]) != parameters:
            raise Problem(409, "request_conflict", request=request)
        return 200, json.loads(row["result"])
    status, result = build()
    # 待办（202）和拒绝不占用成功号，只有 200 才持久绑定原参数。
    if status == 200:
        try:
            db.execute(
                """INSERT INTO dial_requests (seat, endpoint, request, parameters, result)
                   VALUES (?, ?, ?, ?, ?)""",
                (seat, endpoint, request, json.dumps(parameters, sort_keys=True),
                 json.dumps(result, sort_keys=True, ensure_ascii=False)),
            )
        except sqlite3.IntegrityError as error:
            raise Problem(409, "request_conflict", request=request) from error
    return status, result


def _active_allocation(db, seat, code):
    return db.execute(
        """SELECT a.grant_id, a.status, g.issuer, g.return_mode
           FROM dial_code_allocations AS a JOIN dial_grants AS g
           ON a.seat = g.seat AND a.grant_id = g.grant_id
           WHERE a.seat = ? AND a.code = ? AND a.status != 'returned'""",
        (seat, code),
    ).fetchone()


def create_grants(db, data):
    exact_fields(data, ("seat", "issuer", "codes", "request"))
    seat = label(data.get("seat"), "seat")
    issuer = label(data.get("issuer"), "issuer")
    request = label(data.get("request"), "request")
    raw_codes = data.get("codes")
    if type(raw_codes) is not list or not raw_codes:
        raise Problem(400, "invalid_input", field="codes")
    codes = [short_code(value, "codes.item") for value in raw_codes]
    if len(set(codes)) != len(codes):
        raise Problem(400, "invalid_input", field="codes")
    parameters = {"seat": seat, "issuer": issuer, "codes": codes}

    def build():
        for code in codes:
            if _active_allocation(db, seat, code) is not None:
                raise Problem(409, "code_unavailable", code=code)
        grant_id = "grant-" + uuid.uuid4().hex
        mode = _mode()
        created = db.execute("SELECT COUNT(*) AS n FROM dial_grants").fetchone()["n"] + 1
        db.execute(
            "INSERT INTO dial_grants (grant_id, seat, issuer, return_mode, created_at) VALUES (?, ?, ?, ?, ?)",
            (grant_id, seat, issuer, mode, created),
        )
        db.executemany(
            "INSERT INTO dial_code_allocations (seat, code, grant_id, status) VALUES (?, ?, ?, 'allocated')",
            [(seat, code, grant_id) for code in codes],
        )
        document = envelope("grant", {"seat": seat, "issuer": issuer, "return_mode": mode,
                                      "grant_id": grant_id, "codes": codes})
        return 200, {"grant_id": grant_id, "document": document, "return_mode": mode}

    status, result = _memo(db, seat, "dial-grants", request, parameters, build)
    return result


def _remember(db, document):
    db.execute(
        "INSERT OR IGNORE INTO dial_documents (doc_id, doc_type, payload) VALUES (?, ?, ?)",
        (document["doc_id"], document["doc_type"], json.dumps(document, sort_keys=True, ensure_ascii=False)),
    )


def import_document(db, data):
    exact_fields(data, ("seat", "request", "document"))
    seat = label(data.get("seat"), "seat")
    request = label(data.get("request"), "request")
    document = parse(data.get("document"))
    parameters = {"seat": seat, "doc_id": document["doc_id"]}

    def build():
        existing = db.execute("SELECT 1 FROM dial_documents WHERE doc_id = ?",
                              (document["doc_id"],)).fetchone()
        if existing is not None:
            return 200, {"seat": seat, "doc_id": document["doc_id"], "accepted": False}
        if document["doc_type"] == "issue":
            _import_issue(db, seat, document)
        elif document["doc_type"] == "return":
            _import_return(db, seat, document)
        else:
            raise Problem(400, "invalid_document", field="document.doc_type")
        _remember(db, document)
        return 200, {"seat": seat, "doc_id": document["doc_id"], "accepted": True}

    status, result = _memo(db, seat, "dial-import", request, parameters, build)
    return result


def _grant_row(db, seat, grant_id):
    row = db.execute("SELECT issuer, return_mode FROM dial_grants WHERE seat = ? AND grant_id = ?",
                     (seat, grant_id)).fetchone()
    if row is None:
        raise Problem(404, "grant_unavailable", grant_id=grant_id)
    return row


def _import_issue(db, seat, document):
    exact_fields(document, ("doc_id", "doc_type", "seat", "issuer", "grant_id", "code",
                            "edition", "package", "origin"))
    if document["seat"] != seat:
        raise Problem(409, "document_destination_mismatch", field="seat")
    grant_id = label(document.get("grant_id"), "document.grant_id")
    code = short_code(document.get("code"), "document.code")
    edition = position(document.get("edition"), "document.edition")
    grant = _grant_row(db, seat, grant_id)
    if grant["issuer"] != label(document.get("issuer"), "document.issuer"):
        raise Problem(409, "document_issuer_mismatch", field="document.issuer")
    allocation = _active_allocation(db, seat, code)
    if allocation is None or allocation["grant_id"] != grant_id:
        raise Problem(409, "code_not_allocated", code=code)
    snapshot = decode_edition(document.get("package"))
    if snapshot.edition != edition:
        raise Problem(400, "invalid_document", field="document.edition")
    if snapshot.frame_at(1) is None:
        raise Problem(400, "invalid_document", field="document.package")
    origin = document["origin"]
    if not isinstance(origin, dict) or origin.get("program") != snapshot.program:
        raise Problem(400, "invalid_document", field="document.origin")
    db.execute(
        "UPDATE dial_code_allocations SET status = 'printed' WHERE seat = ? AND code = ? AND grant_id = ?",
        (seat, code, grant_id),
    )
    db.execute(
        """INSERT INTO dial_prints (seat, code, grant_id, edition, origin, package)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (seat, code, grant_id, edition,
         json.dumps(origin, sort_keys=True, ensure_ascii=False),
         json.dumps(document["package"], sort_keys=True, ensure_ascii=False)),
    )


def _import_return(db, seat, document):
    exact_fields(document, ("doc_id", "doc_type", "seat", "grant_id", "return_mode", "codes"))
    if document["seat"] != seat:
        raise Problem(409, "document_destination_mismatch", field="seat")
    grant_id = label(document.get("grant_id"), "document.grant_id")
    grant = _grant_row(db, seat, grant_id)
    if grant["return_mode"] != label(document.get("return_mode"), "document.return_mode"):
        raise Problem(409, "return_mode_mismatch", field="document.return_mode")
    codes = document.get("codes")
    if type(codes) is not list or not codes:
        raise Problem(400, "invalid_document", field="document.codes")
    checked = [short_code(value, "document.codes.item") for value in codes]
    for code in checked:
        row = db.execute(
            "SELECT status FROM dial_code_allocations WHERE seat = ? AND code = ? AND grant_id = ?",
            (seat, code, grant_id),
        ).fetchone()
        if row is None:
            raise Problem(404, "code_unavailable", code=code)
        if row["status"] == "printed":
            raise Problem(409, "code_already_printed", code=code)
    for code in checked:
        db.execute(
            """UPDATE dial_code_allocations SET status = 'returned'
               WHERE seat = ? AND code = ? AND grant_id = ?""",
            (seat, code, grant_id),
        )


def listen(db, data):
    exact_fields(data, ("seat", "code", "frame", "request"))
    seat = label(data.get("seat"), "seat")
    code = short_code(data.get("code"), "code")
    frame_number = position(data.get("frame"), "frame")
    request = label(data.get("request"), "request")
    parameters = {"seat": seat, "code": code, "frame": frame_number}

    def build():
        allocation = _active_allocation(db, seat, code)
        if allocation is None:
            raise Problem(404, "code_unavailable", code=code)
        printed = db.execute(
            """SELECT edition, origin, package FROM dial_prints
               WHERE seat = ? AND code = ? AND grant_id = ?""",
            (seat, code, allocation["grant_id"]),
        ).fetchone()
        if printed is None:
            return 202, {"code": code, "grant_id": allocation["grant_id"], "status": "program_pending"}
        edition = printed["edition"]
        snapshot = decode_edition(json.loads(printed["package"]))
        frame = snapshot.frame_at(frame_number)
        if frame is None:
            raise Problem(404, "frame_unavailable", edition=edition, frame=frame_number)
        operator = read_operator(db, seat)
        if operator is None:
            raise Problem(409, "seat_unassigned", seat=seat)
        if operator.operator not in snapshot.roster:
            raise Problem(409, "operator_not_in_roster", operator=operator.operator)
        sequence_row = db.execute("SELECT next_sequence FROM dial_sequences WHERE seat = ?",
                                  (seat,)).fetchone()
        if sequence_row is None:
            sequence = 1
            db.execute("INSERT INTO dial_sequences (seat, next_sequence) VALUES (?, 2)", (seat,))
        else:
            sequence = sequence_row["next_sequence"]
            db.execute("UPDATE dial_sequences SET next_sequence = ? WHERE seat = ?",
                       (sequence + 1, seat))
        origin = json.loads(printed["origin"])
        result = {"seat": seat, "request": request, "code": code,
                  "grant_id": allocation["grant_id"], "issuer": allocation["issuer"],
                  "edition": edition, "frame": frame_number, "operator": operator.operator,
                  "sample": frame.monitor_samples[operator.operator], "origin": origin,
                  "sequence": sequence}
        db.execute(
            """INSERT INTO dial_listen_events
                   (sequence, seat, request, code, grant_id, issuer, edition, frame,
                    operator, sample, origin)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (sequence, seat, request, code, allocation["grant_id"], allocation["issuer"],
             edition, frame_number, operator.operator, result["sample"],
             json.dumps(origin, sort_keys=True)),
        )
        return 200, result

    status, result = _memo(db, seat, "dial-listen", request, parameters, build)
    if status == 202:
        raise Problem(202, "program_pending", code=result["code"],
                      grant_id=result["grant_id"], status_name=result["status"])
    return result


def read_receipt(db, data):
    exact_fields(data, ("seat", "request"))
    seat = label(data.get("seat"), "seat")
    request = label(data.get("request"), "request")
    row = db.execute(
        """SELECT seat, request, code, grant_id, issuer, edition, frame, operator,
                  sample, origin, sequence
           FROM dial_listen_events WHERE seat = ? AND request = ?""",
        (seat, request),
    ).fetchone()
    if row is None:
        raise Problem(404, "receipt_unavailable", request=request)
    result = dict(row)
    result["origin"] = json.loads(result["origin"])
    return result
