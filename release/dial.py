"""Issuer side of the three-digit paper short-code workflow."""
import json
import os
import sqlite3

from rehearsal_contract import Problem, exact_fields, label, position, short_code
from release.dial_documents import envelope, parse
from release.distribution import encode_edition
from release.edition import read_edition


SCHEMA = """
CREATE TABLE IF NOT EXISTS dial_grants (
    grant_id TEXT PRIMARY KEY,
    seat TEXT NOT NULL,
    issuer TEXT NOT NULL,
    return_mode TEXT NOT NULL CHECK (return_mode IN ('code', 'grant')),
    installed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS dial_code_allocations (
    code TEXT PRIMARY KEY,
    grant_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('allocated', 'printed', 'returned')),
    FOREIGN KEY (grant_id) REFERENCES dial_grants(grant_id)
);
CREATE TABLE IF NOT EXISTS dial_prints (
    grant_id TEXT NOT NULL,
    code TEXT PRIMARY KEY,
    edition INTEGER NOT NULL,
    doc_id TEXT NOT NULL,
    FOREIGN KEY (grant_id) REFERENCES dial_grants(grant_id)
);
CREATE TABLE IF NOT EXISTS dial_documents (
    doc_id TEXT PRIMARY KEY,
    doc_type TEXT NOT NULL,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dial_requests (
    endpoint TEXT NOT NULL,
    request TEXT NOT NULL,
    parameters TEXT NOT NULL,
    result TEXT NOT NULL,
    PRIMARY KEY (endpoint, request)
);
"""


def current_issuer():
    issuer = os.environ.get("DIAL_ISSUER")
    if not issuer:
        raise Problem(409, "issuer_unconfigured")
    return label(issuer, "DIAL_ISSUER")


def _memo(db, endpoint, request, parameters, build):
    row = db.execute("SELECT result FROM dial_requests WHERE endpoint = ? AND request = ?",
                     (endpoint, request)).fetchone()
    if row is not None:
        stored = db.execute("SELECT parameters FROM dial_requests WHERE endpoint = ? AND request = ?",
                            (endpoint, request)).fetchone()
        if json.loads(stored["parameters"]) != parameters:
            raise Problem(409, "request_conflict", request=request)
        return json.loads(row["result"])
    result = build()
    try:
        db.execute(
            "INSERT INTO dial_requests (endpoint, request, parameters, result) VALUES (?, ?, ?, ?)",
            (endpoint, request, json.dumps(parameters, sort_keys=True),
             json.dumps(result, sort_keys=True, ensure_ascii=False)),
        )
    except sqlite3.IntegrityError as error:
        raise Problem(409, "request_conflict", request=request) from error
    return result


def _remember(db, document):
    db.execute(
        "INSERT OR IGNORE INTO dial_documents (doc_id, doc_type, payload) VALUES (?, ?, ?)",
        (document["doc_id"], document["doc_type"], json.dumps(document, sort_keys=True, ensure_ascii=False)),
    )


def import_grant(db, data):
    exact_fields(data, ("request", "document"))
    request = label(data.get("request"), "request")
    document = parse(data.get("document"))
    parameters = {"doc_id": document["doc_id"]}

    def build():
        issuer = current_issuer()
        existing = db.execute("SELECT 1 FROM dial_documents WHERE doc_id = ?",
                              (document["doc_id"],)).fetchone()
        if existing is not None:
            return {"accepted": False, "grant_id": document["grant_id"]}
        exact_fields(document, ("doc_id", "doc_type", "seat", "issuer", "return_mode",
                                "grant_id", "codes"))
        if document["doc_type"] != "grant":
            raise Problem(400, "invalid_document", field="document.doc_type")
        if label(document.get("issuer"), "document.issuer") != issuer:
            raise Problem(409, "document_issuer_mismatch", field="document.issuer")
        grant_id = label(document.get("grant_id"), "document.grant_id")
        seat = label(document.get("seat"), "document.seat")
        mode = label(document.get("return_mode"), "document.return_mode")
        if mode not in ("code", "grant"):
            raise Problem(400, "invalid_document", field="document.return_mode")
        codes = document.get("codes")
        if type(codes) is not list or not codes:
            raise Problem(400, "invalid_document", field="document.codes")
        checked = [short_code(value, "document.codes.item") for value in codes]
        if len(set(checked)) != len(checked):
            raise Problem(400, "invalid_document", field="document.codes")
        for code in checked:
            row = db.execute(
                """SELECT a.status FROM dial_code_allocations AS a
                   JOIN dial_grants AS g ON a.grant_id = g.grant_id
                   WHERE a.code = ? AND g.issuer = ? AND a.status != 'returned'""",
                (code, issuer),
            ).fetchone()
            if row is not None:
                raise Problem(409, "code_unavailable", code=code)
        db.execute(
            "INSERT INTO dial_grants (grant_id, seat, issuer, return_mode, installed) VALUES (?, ?, ?, ?, 1)",
            (grant_id, seat, issuer, mode),
        )
        db.executemany(
            "INSERT INTO dial_code_allocations (code, grant_id, status) VALUES (?, ?, 'allocated')",
            [(code, grant_id) for code in checked],
        )
        _remember(db, document)
        return {"accepted": True, "grant_id": grant_id}

    return _memo(db, "dial-grant-import", request, parameters, build)


def issue(db, data):
    exact_fields(data, ("grant_id", "code", "edition", "request"))
    request = label(data.get("request"), "request")
    grant_id = label(data.get("grant_id"), "grant_id")
    code = short_code(data.get("code"), "code")
    edition = position(data.get("edition"), "edition")
    parameters = {"grant_id": grant_id, "code": code, "edition": edition}

    def build():
        issuer = current_issuer()
        grant = db.execute(
            "SELECT seat, issuer, return_mode, installed FROM dial_grants WHERE grant_id = ?",
            (grant_id,),
        ).fetchone()
        if grant is None:
            raise Problem(404, "grant_unavailable", grant_id=grant_id)
        if grant["issuer"] != issuer:
            raise Problem(409, "document_issuer_mismatch", field="grant_id")
        if not grant["installed"]:
            raise Problem(409, "grant_not_installed", grant_id=grant_id)
        allocation = db.execute(
            "SELECT status FROM dial_code_allocations WHERE code = ? AND grant_id = ?",
            (code, grant_id),
        ).fetchone()
        if allocation is None:
            raise Problem(404, "code_unavailable", code=code)
        if allocation["status"] == "printed":
            raise Problem(409, "code_already_printed", code=code)
        if allocation["status"] == "returned":
            raise Problem(409, "code_returned", code=code)
        snapshot = read_edition(db, edition)
        if snapshot is None:
            raise Problem(404, "edition_unavailable", edition=edition)
        first_frame = snapshot.frame_at(1)
        if first_frame is None:
            raise Problem(404, "frame_unavailable", edition=edition, frame=1)
        package = encode_edition(snapshot)
        origin = {"program": first_frame.origin.program,
                  "source_frame": first_frame.origin.source_frame,
                  "recording_receipt": first_frame.origin.recording_receipt}
        document = envelope("issue", {"seat": grant["seat"], "issuer": issuer, "grant_id": grant_id,
                                      "code": code, "edition": edition,
                                      "package": package, "origin": origin})
        db.execute(
            "UPDATE dial_code_allocations SET status = 'printed' WHERE code = ? AND grant_id = ?",
            (code, grant_id),
        )
        db.execute(
            "INSERT INTO dial_prints (grant_id, code, edition, doc_id) VALUES (?, ?, ?, ?)",
            (grant_id, code, edition, document["doc_id"]),
        )
        _remember(db, document)
        return {"grant_id": grant_id, "code": code, "edition": edition, "document": document}

    return _memo(db, "dial-issue", request, parameters, build)


def return_code(db, data):
    allowed = ("grant_id", "request")
    if "code" in data:
        allowed = ("grant_id", "request", "code")
    exact_fields(data, allowed)
    request = label(data.get("request"), "request")
    grant_id = label(data.get("grant_id"), "grant_id")
    code = None if "code" not in data else short_code(data.get("code"), "code")
    parameters = {"grant_id": grant_id, "code": code}

    def build():
        issuer = current_issuer()
        grant = db.execute(
            "SELECT seat, issuer, return_mode FROM dial_grants WHERE grant_id = ?", (grant_id,)
        ).fetchone()
        if grant is None:
            raise Problem(404, "grant_unavailable", grant_id=grant_id)
        if grant["issuer"] != issuer:
            raise Problem(409, "document_issuer_mismatch", field="grant_id")
        if code is None:
            if grant["return_mode"] != "grant":
                raise Problem(409, "return_mode_mismatch", field="code")
            rows = db.execute(
                "SELECT code, status FROM dial_code_allocations WHERE grant_id = ? ORDER BY code",
                (grant_id,),
            ).fetchall()
            codes = []
            for row in rows:
                if row["status"] == "printed":
                    raise Problem(409, "code_already_printed", code=row["code"])
                if row["status"] == "allocated":
                    codes.append(row["code"])
            if not codes:
                raise Problem(409, "grant_settled", grant_id=grant_id)
        else:
            if grant["return_mode"] != "code":
                raise Problem(409, "return_mode_mismatch", field="code")
            row = db.execute(
                "SELECT status FROM dial_code_allocations WHERE code = ? AND grant_id = ?",
                (code, grant_id),
            ).fetchone()
            if row is None:
                raise Problem(404, "code_unavailable", code=code)
            if row["status"] == "printed":
                raise Problem(409, "code_already_printed", code=code)
            if row["status"] == "returned":
                raise Problem(409, "code_returned", code=code)
            codes = [code]
        document = envelope("return", {"seat": grant["seat"], "grant_id": grant_id,
                                       "return_mode": grant["return_mode"], "codes": codes})
        for value in codes:
            db.execute(
                "UPDATE dial_code_allocations SET status = 'returned' WHERE code = ? AND grant_id = ?",
                (value, grant_id),
            )
        _remember(db, document)
        return {"grant_id": grant_id, "document": document,
                "return_mode": grant["return_mode"], "codes": codes}

    return _memo(db, "dial-return", request, parameters, build)
