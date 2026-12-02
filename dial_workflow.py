"""Replay the ordinary or short-code workflow over the public HTTP interfaces."""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection, RemoteDisconnected
import json
import os
from pathlib import Path
from selectors import DefaultSelector, EVENT_READ
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from monitor.listen_service import MonitorRequestHandler, serve_monitor
from studio.source_service import SourceRequestHandler, serve_source
from tests.support import PROGRAM, SEAT, listen_request, record_request, revision_request


class Client:
    def __init__(self, address):
        self.address = address

    def call(self, endpoint, body=None, status=200, **query):
        path = '/' + endpoint
        if query:
            path += '?' + urlencode(query)
        connection = HTTPConnection(*self.address, timeout=5)
        try:
            if body is None:
                connection.request('GET', path)
            else:
                connection.request('POST', path, json.dumps(body).encode(),
                                   {'Content-Type': 'application/json'})
            with connection.getresponse() as response:
                result = json.loads(response.read())
                if response.status != status:
                    raise AssertionError(f'{path}: expected {status}, got {response.status} {result!r}')
                return result
        finally:
            connection.close()


def serve(role, db, drop):
    if role == 'monitor':
        factory, base = serve_monitor, MonitorRequestHandler
    else:
        factory, base = serve_source, SourceRequestHandler

    class Handler(base):
        def send_result(self, status, payload):
            if drop and self.command == 'POST' and self.path == '/' + drop and status == 200:
                self.close_connection = True
                return
            super().send_result(status, payload)

    with factory(db, handler_class=Handler) as server:
        print(json.dumps(server.server_address), flush=True)
        server.serve_forever()


@contextmanager
def service(root, role, drop=''):
    command = [sys.executable, '-B', str(Path(__file__).resolve()), 'serve', role,
               str(root / (role + '.sqlite')), drop]
    environment = dict(os.environ)
    if role != 'monitor':
        environment['DIAL_ISSUER'] = role
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, env=environment) as process:
        try:
            with DefaultSelector() as selector:
                selector.register(process.stdout, EVENT_READ)
                if not selector.select(timeout=10):
                    raise RuntimeError(f'{role} did not start')
                line = process.stdout.readline()
            if not line:
                raise RuntimeError(f'{role} exited during startup')
            yield Client(json.loads(line))
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def expect_lost(client, endpoint, body):
    try:
        client.call(endpoint, body)
    except RemoteDisconnected:
        return
    raise AssertionError(f'{endpoint}: successful response was not dropped')


def publish(source, other_voice):
    recorded = source.call('record_frame', record_request(101, {'m1': 80, 'm3': other_voice}))
    source.call('preview', revision_request('joint', source_frames=[101]))
    frozen = source.call('freeze', revision_request('joint'))
    frame = source.call('program_audio', edition=frozen['edition'], frame=1)
    assert frame['sample'] == 127 and frame['origin'] == recorded['origin']
    return frozen, recorded['origin']


def grant(seat, issuer, codes, request, status=200):
    return seat.call('dial-grants', dict(seat=SEAT, issuer=issuer, codes=codes, request=request), status)


def receive(seat, document, request):
    return seat.call('dial-import', dict(seat=SEAT, document=document, request=request))


def import_grant(source, issued, request, status=200):
    return source.call('dial-grant-import', dict(document=issued['document'], request=request), status)


def issue_args(issued, code, request):
    return dict(grant_id=issued['grant_id'], code=code, edition=1, request=request)


def listen_args(code, request, frame=1):
    return dict(seat=SEAT, code=code, request=request, frame=frame)


def check_listen(receipt, args, issued, issuer, operator, sample, origin, sequence):
    expected = dict(args, grant_id=issued['grant_id'], issuer=issuer, edition=1,
                    operator=operator, sample=sample, origin=origin, sequence=sequence)
    assert {key: receipt[key] for key in expected} == expected, receipt


def workflow(root, feature):
    with service(root, 'monitor') as seat, service(root, 'resident') as resident, service(root, 'guest') as guest:
        ordinary, ordinary_origin = publish(resident, 70)
        visitor, guest_origin = publish(guest, 90)
        assert ordinary['edition'] == visitor['edition'] == 1 and ordinary_origin == guest_origin
        seat.call('load', dict(seat=SEAT, package=ordinary['package']))
        seat.call('load', dict(seat=SEAT, package=visitor['package']), 409)
        seat.call('handover', dict(seat=SEAT, operator='a'))
        original = seat.call('listen_frame', listen_request('ordinary', 1))
        assert original['sample'] == 70 and original['origin'] == ordinary_origin
        if not feature:
            print(json.dumps(dict(program_samples=[127, 127], ordinary=original,
                                  same_number_load_status=409), ensure_ascii=False))
            return
        first = grant(seat, 'guest', ['041', '042', '043'], 'first-grant')
        mode = first['return_mode']
        assert mode in ('code', 'grant')
        seat.call('dial-listen', listen_args('41', 'invalid'), 400)
        seat.call('dial-listen', listen_args('999', 'unknown'), 404)
        import_grant(resident, first, 'wrong-issuer', 409)
        import_grant(guest, first, 'install-first')

    job = issue_args(first, '041', 'print-041')
    returned_args = dict(grant_id=first['grant_id'], request='return-first')
    if mode == 'code':
        # 客团断开席端时印 041，印发失答（事务已落库）。
        with service(root, 'guest', 'dial-issue') as guest:
            expect_lost(guest, 'dial-issue', job)
        returned_args['code'] = '042'

    with service(root, 'guest') as guest:
        # 交回凭据先到：逐码口径只回 042，整单口径结清全部未印码。
        terminal = guest.call('dial-return', returned_args)
        original_print = guest.call('dial-issue', job, 200 if mode == 'code' else 409)
        guest.call('dial-issue', issue_args(first, '041', 'another-041'), 409)
        guest.call('dial-issue', issue_args(first, '042', 'old-042'), 409)
        guest.call('dial-issue', issue_args(first, '043', 'print-043'), 200 if mode == 'code' else 409)

    with service(root, 'monitor') as seat:
        receive(seat, terminal['document'], 'receive-terminal')
        if mode == 'code':
            # 041 仍属客团且节目未到席：分配在、节目未装，首次返听 202。
            seat.call('dial-listen', listen_args('041', 'listen-041'), 202)
            grant(seat, 'resident', ['041'], 'occupied', 409)
            grant(seat, 'resident', ['043'], 'still-with-guest', 409)
        second = grant(seat, 'resident', ['042'] if mode == 'code' else ['042', '043'], 'second-grant')
        assert second['return_mode'] == mode and second['grant_id'] != first['grant_id']

    with service(root, 'guest') as guest:
        assert guest.call('dial-return', returned_args) == terminal
        import_grant(guest, first, 'repeat-install-first')
        guest.call('dial-issue', issue_args(first, '042', 'old-042-after-reuse'), 409)
        if mode == 'code':
            assert guest.call('dial-issue', job) == original_print
    with service(root, 'resident') as resident:
        import_grant(resident, second, 'install-second')
        print_job = issue_args(second, '042', 'print-042')
    if mode == 'grant':
        # 整单口径下用常驻团 042 的印发失答覆盖失答后凭原号原参复领。
        with service(root, 'resident', 'dial-issue') as dropped:
            expect_lost(dropped, 'dial-issue', print_job)
    with service(root, 'resident') as resident:
        new_print = resident.call('dial-issue', print_job)

    with service(root, 'monitor', 'dial-listen') as seat:
        receive(seat, new_print['document'], 'receive-042')
        receive(seat, terminal['document'], 'replay-old-terminal')
        if mode == 'code':
            receive(seat, original_print['document'], 'receive-041-late')
            receive(seat, original_print['document'], 'repeat-old-print')
        # 成功实听在保存首执后失答：客户端收不到回包，但首执已落库。
        expect_lost(seat, 'dial-listen', listen_args('042', 'listen-042'))
        if mode == 'code':
            expect_lost(seat, 'dial-listen', listen_args('041', 'listen-041'))

    with service(root, 'monitor') as seat:
        new = seat.call('dial-listen', listen_args('042', 'listen-042'))
        check_listen(new, listen_args('042', 'listen-042'), second, 'resident', 'a', 70,
                     ordinary_origin, 1)
        if mode == 'code':
            # 失答后凭原号原参复领，查执不再出声、不增加实听序。
            old = seat.call('dial-receipt', seat=SEAT, request='listen-041')
            check_listen(old, listen_args('041', 'listen-041'), first, 'guest', 'a', 90,
                         guest_origin, 2)
        seat.call('handover', dict(seat=SEAT, operator='b'))
        if mode == 'code':
            # 原号原参重投返回同一份首执；改参拒绝；新号才产生下一序。
            assert seat.call('dial-listen', listen_args('041', 'listen-041')) == old
            seat.call('dial-listen', listen_args('041', 'listen-041', 2), 409)
            later = seat.call('dial-listen', listen_args('041', 'after-handover'))
            check_listen(later, listen_args('041', 'after-handover'), first, 'guest', 'b', 80,
                         guest_origin, 3)
        assert seat.call('receipt', seat=SEAT, request='ordinary') == original
    if mode == 'code':
        print(json.dumps(dict(return_mode=mode, ordinary=original, original_print_listen=old,
                              reused_code_listen=new, after_handover=later), ensure_ascii=False))
    else:
        print(json.dumps(dict(return_mode=mode, ordinary=original, reused_code_listen=new),
                         ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    commands.add_parser('baseline')
    commands.add_parser('feature')
    server = commands.add_parser('serve')
    server.add_argument('role', choices=('monitor', 'resident', 'guest'))
    server.add_argument('database')
    server.add_argument('drop')
    args = parser.parse_args()
    if args.mode == 'serve':
        serve(args.role, args.database, args.drop)
    else:
        if not __debug__:
            parser.error('run the checks with Python assertions enabled')
        with TemporaryDirectory(prefix='rehearsal-dial-') as directory:
            workflow(Path(directory), args.mode == 'feature')


if __name__ == '__main__':
    main()
