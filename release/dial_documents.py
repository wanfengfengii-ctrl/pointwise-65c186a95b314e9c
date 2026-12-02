"""Canonical envelopes for the paper short-code handover documents.

The envelope representation is an implementation detail shared by the two
services; only the JSON object handed over by the duty officer is public.
"""
import hashlib
import json

from rehearsal_contract import Problem, object_value


def canonical(payload):
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def envelope(doc_type, body):
    document = {"doc_type": doc_type, **body}
    digest = hashlib.sha256(canonical(document).encode("utf-8")).hexdigest()
    document = {"doc_id": digest, **document}
    return document


def parse(raw):
    document = object_value(raw, "document")
    stored = document.get("doc_id")
    if type(stored) is not str or not stored:
        raise Problem(400, "invalid_document", field="document.doc_id")
    claimed = dict(document)
    claimed.pop("doc_id")
    digest = hashlib.sha256(canonical(claimed).encode("utf-8")).hexdigest()
    if digest != stored:
        raise Problem(400, "document_tampered", field="document")
    return document
