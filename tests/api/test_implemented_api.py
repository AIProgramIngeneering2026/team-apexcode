"""Регрессионное покрытие для API и реализации репозитория в оперативной памяти."""

import json
from concurrent.futures import ThreadPoolExecutor
from fastapi.testclient import TestClient
from notify.api.app import create_app
from notify.api.idempotency import request_hash
from notify.channels.http_sender import FakeSender
from notify.channels.log import LogChannel
from notify.channels.registry import Registry
from notify.channels.webhook import WebhookChannel
from notify.storage.memory import InMemoryNotificationRepository


def setup_client():
    repo=InMemoryNotificationRepository()
    sender=FakeSender([200])
    registry=Registry([LogChannel(),WebhookChannel(sender)])
    return TestClient(create_app(repo,registry),raise_server_exceptions=False),repo,sender


def payload(**changes):
    value={"channel":"log","recipient":"worker","message":"hello"}
    value.update(changes)
    return value


def test_create_idempotency_and_get_attempts():
    client,repo,_=setup_client()
    first=client.post("/notifications",json=payload(),headers={"Idempotency-Key":"key"})
    second=client.post("/notifications",json=payload(),headers={"Idempotency-Key":"key"})
    assert first.status_code==201 and second.status_code==200
    assert first.json()["id"]==second.json()["id"]
    assert client.get("/notifications/"+first.json()["id"]).json()["attempts"]==[]
    assert len(repo.list(None,200,0)[0])==1


def test_validation_errors_are_unified_and_do_not_persist():
    client,repo,_=setup_client()
    cases=[
        (client.post("/notifications",content="{",headers={"Idempotency-Key":"a"}),400,"bad_request"),
        (client.post("/notifications",json=payload()),400,"missing_idempotency_key"),
        (client.post("/notifications",json=payload(channel="fax"),headers={"Idempotency-Key":"b"}),422,"unknown_channel"),
        (client.post("/notifications",json=payload(message=""),headers={"Idempotency-Key":"c"}),422,"invalid_params"),
        (client.get("/notifications/no-such-id"),404,"not_found"),
    ]
    for response,status,code in cases:
        assert response.status_code==status
        error=response.json()["error"]
        assert error["code"]==code and error["correlation_id"]
        assert response.headers["x-correlation-id"]==error["correlation_id"]
    assert repo.list(None,200,0)[1]==0


def test_idempotency_conflict_and_canonical_hash():
    client,repo,_=setup_client()
    a=client.post("/notifications",json=payload(),headers={"Idempotency-Key":"same"})
    b=client.post("/notifications",content=json.dumps(payload(),separators=(",",":")),headers={"Idempotency-Key":"same"})
    c=client.post("/notifications",json=payload(message="different"),headers={"Idempotency-Key":"same"})
    assert a.status_code==201 and b.status_code==200 and c.status_code==409
    assert len(repo.list(None,200,0)[0])==1
    assert request_hash("log","r","m")==request_hash("log","r","m")


def test_parallel_create_is_atomic():
    client,repo,_=setup_client()
    def create():
        return client.post("/notifications",json=payload(),headers={"Idempotency-Key":"race"})
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses=list(pool.map(lambda _:create(),range(8)))
    assert sorted(r.status_code for r in responses)==[200]*7+[201]
    assert len({r.json()["id"] for r in responses})==1
    assert repo.list(None,200,0)[1]==1


def test_body_limit_and_extra_fields():
    client,repo,_=setup_client()
    large=client.post("/notifications",content=b"x"*(64*1024+1),headers={"Idempotency-Key":"large"})
    extra=client.post("/notifications",json=payload(status="delivered"),headers={"Idempotency-Key":"extra"})
    assert large.status_code==413 and large.json()["error"]["code"]=="payload_too_large"
    assert extra.status_code==422 and extra.json()["error"]["code"]=="invalid_params"
    assert repo.list(None,200,0)[1]==0


def test_unicode_escaped_boundary_and_list():
    client,repo,_=setup_client()
    message="я🙂"*2048
    response=client.post("/notifications",content=json.dumps(payload(message=message)),headers={"Idempotency-Key":"unicode","Content-Type":"application/json"})
    assert response.status_code==201
    listing=client.get("/notifications")
    assert listing.status_code==200 and listing.json()["total"]==1
    assert len(listing.json()["items"])==1
