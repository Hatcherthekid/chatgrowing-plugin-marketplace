#!/usr/bin/env python3
"""Standalone file transport. No OAuth, platform APIs or private dependencies."""
import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
from urllib.parse import urlsplit


class TransferError(Exception):
    pass


def fail(code):
    raise TransferError(code)


def open_private(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077 or info.st_size > 16384:
        os.close(fd)
        fail('private_state_permissions_invalid')
    return os.fdopen(fd)


def read_state(path):
    with open_private(path) as stream:
        return json.load(stream)


def open_source(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        fail('source_must_be_regular_file')
    return os.fdopen(fd, 'rb')


def fingerprint(stream):
    before = os.fstat(stream.fileno())
    stream.seek(0)
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b''):
        digest.update(chunk)
    after = os.fstat(stream.fileno())
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
        fail('source_changed')
    return before.st_size, digest.hexdigest()


def gateway_url(url):
    try:
        parsed = urlsplit(url)
    except ValueError:
        fail('gateway_url_invalid')
    if (parsed.scheme != 'https' or parsed.netloc.lower() not in ('chatgrowing.com', 'chatgrowing.com:443')
            or parsed.query or parsed.fragment or any(c.isspace() for c in url)
            or not re.fullmatch(r'/[a-zA-Z0-9_./-]+', parsed.path)
            or any(part in ('.', '..') for part in parsed.path.split('/'))):
        fail('gateway_url_invalid')
    return parsed


def gateway_base(url):
    if not gateway_url(url).path.endswith('/mcp'):
        fail('gateway_url_invalid')
    return url[:-4].rstrip('/')


def manifest(state):
    return {key: state[key] for key in ('name', 'byte_size', 'sha256', 'request_key')} | {
        'proof_sha256': hashlib.sha256(state['proof'].encode()).hexdigest()}


def prepare(path, state_path, gateway_url):
    base = gateway_base(gateway_url)
    source = Path(path).absolute()
    if source.suffix.lower() != '.mp4':
        fail('mp4_required')
    with open_source(source) as stream:
        size, digest = fingerprint(stream)
    if size <= 0:
        fail('empty_file')
    if os.path.lexists(state_path):
        state = read_state(state_path)
        if (state['path'], state['byte_size'], state['sha256'], state['base']) != (str(source), size, digest, base):
            fail('source_or_gateway_changed')
    else:
        state = {'path': str(source), 'base': base, 'name': source.name,
                 'byte_size': size, 'sha256': digest,
                 'request_key': 'local_' + secrets.token_hex(16), 'proof': secrets.token_hex(32)}
        fd = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(state, stream)
            stream.flush()
            os.fsync(stream.fileno())
    return manifest(state)


def request(url, proof, method, data=None):
    parsed = gateway_url(url)
    connection = http.client.HTTPSConnection(parsed.hostname, parsed.port or 443, timeout=90)
    headers = {'X-ChatGrowing-Upload-Proof': proof, 'Accept': 'application/json'}
    if data is not None:
        headers.update({'Content-Type': 'application/octet-stream',
                        'Content-Length': str(len(data)),
                        'X-Content-SHA256': hashlib.sha256(data).hexdigest()})
    try:
        connection.request(method, parsed.path, body=data, headers=headers)
        response = connection.getresponse()
        body = response.read(65537)
        if response.status != 200:
            # Never echo response bodies/headers: they may contain secrets.
            fail('transfer_http_' + str(response.status))
        if len(body) > 65536:
            fail('transfer_response_too_large')
        return json.loads(body)
    finally:
        connection.close()


def send(state_path, receipt, transport=request):
    state = read_state(state_path)
    file_id = receipt.get('file_id', '')
    if not re.fullmatch('file_[0-9a-f]{32}', file_id):
        fail('transfer_receipt_invalid')
    gateway_base(state['base'] + '/mcp')
    url = state['base'] + '/control/agent-material/transfers/' + file_id
    if (receipt.get('protocol') != 'chatgrowing.local-transfer.v1'
            or receipt.get('transfer_url') != url
            or receipt.get('expected_sha256') != state['sha256']
            or receipt.get('reserved_bytes') != state['byte_size']):
        fail('transfer_receipt_mismatch')

    def call(method, suffix='', data=None):
        return transport(url + suffix, state['proof'], method, data)

    def validate(status):
        if (status.get('file_id') != file_id or status.get('expected_sha256') != state['sha256']
                or status.get('reserved_bytes') != state['byte_size']):
            fail('transfer_status_mismatch')
        return status

    with open_source(state['path']) as stream:
        if fingerprint(stream) != (state['byte_size'], state['sha256']):
            fail('source_changed')
        status = validate(call('GET'))
        if status['state'] != 'ready':
            if status['state'] != 'receiving':
                fail('transfer_not_receiving')
            offset = status['received_bytes']
            chunk_size = status['chunk_size']
            if (type(offset) is not int or type(chunk_size) is not int
                    or not 0 < chunk_size <= 16 * 1024 * 1024
                    or not 0 <= offset <= state['byte_size']
                    or offset != state['byte_size'] and offset % chunk_size):
                fail('transfer_offset_invalid')
            stream.seek(offset)
            while offset < state['byte_size']:
                data = stream.read(min(chunk_size, state['byte_size'] - offset))
                if not data:
                    fail('source_changed')
                status = validate(call('PUT', '/chunks/' + str(offset), data))
                if status['received_bytes'] != offset + len(data):
                    fail('transfer_offset_invalid')
                offset += len(data)
            if fingerprint(stream) != (state['byte_size'], state['sha256']):
                fail('source_changed')
            status = validate(call('POST', '/complete'))
        if status['state'] != 'ready' or not status['source_available']:
            fail('transfer_not_ready')
        return {key: status[key] for key in ('file_id', 'material_id', 'revision_id', 'state', 'source_available')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prep = commands.add_parser('prepare')
    prep.add_argument('--file', required=True)
    prep.add_argument('--state', required=True, help='New private state file; reuse for retry')
    prep.add_argument('--gateway-url', default='https://chatgrowing.com/mcp')
    upload = commands.add_parser('send')
    upload.add_argument('--state', required=True)
    args = parser.parse_args()
    try:
        result = (prepare(args.file, args.state, args.gateway_url) if args.command == 'prepare'
                  else send(args.state, json.loads(sys.stdin.read(65537))))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except TransferError as exc:
        print(json.dumps({'error': str(exc), 'retry': 'reuse_state_and_original_request_key'}))
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        print(json.dumps({'error': 'local_transfer_failed', 'retry': 'reuse_state_and_original_request_key'}))
    return 1


if __name__ == '__main__':
    sys.exit(main())
