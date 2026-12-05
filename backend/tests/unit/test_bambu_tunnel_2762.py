"""Dispatch to internal storage over the port-6000 file tunnel (#2762).

A P2S or H2 without a USB stick answers every FTPS ``STOR`` with 553, so the
dispatcher uploads over the printer's file tunnel instead and starts the job
from ``brtc://emmc/<name>``. These tests run the upload against a fake TLS
printer that checks the wire the way the P2S does: login bytes, setup, media
ability, then a pipelined chunked upload with the md5 on the last chunk only
and no reply until the whole file is in.
"""

import asyncio
import datetime
import hashlib
import json
import ssl
import struct
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from backend.app.services import bambu_tunnel as bt
from backend.app.services.bambu_mqtt import BambuMQTTClient

pytestmark = pytest.mark.unit

ACCESS_CODE = "12345678"


@pytest.fixture(scope="module")
def server_ssl(tmp_path_factory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "22E8BJ000000000")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    d = tmp_path_factory.mktemp("tls")
    (d / "c.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (d / "k.pem").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(d / "c.pem", d / "k.pem")
    return ctx


class FakePrinter:
    """A P2S-like tunnel: replies only to login, setup, ability, upload init and upload end."""

    def __init__(self, chunk_kib=1, init_result=1, final_result=0, storages=("emmc", "udisk")):
        self.chunk_kib = chunk_kib
        self.init_result = init_result
        self.final_result = final_result
        self.storages = list(storages)
        self.login_payload = None
        self.chunks = []
        self.init_req = None
        self.received = b""

    async def handle(self, reader, writer):
        def send(magic, obj):
            payload = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
            writer.write(struct.pack("<IIII", len(payload), magic, 0, 0) + payload)

        try:
            while True:
                header = await reader.readexactly(16)
                length, magic, _seq, _ = struct.unpack("<IIII", header)
                payload = await reader.readexactly(length)
                if magic == bt.MAGIC_LOGIN_CLIENT:
                    self.login_payload = payload
                    send(bt.MAGIC_LOGIN_PRINTER, b"\0\0\0\0")
                    continue
                assert magic == bt.MAGIC_CTRL_CLIENT
                head, _, data = payload.partition(b"\n\n")
                msg = json.loads(head)
                if msg.get("mtype") == bt.MTYPE_SETUP:
                    ok = self.login_payload == b"bblp\0\0\0\0" + ACCESS_CODE.encode()
                    send(bt.MAGIC_CTRL_PRINTER, {"mtype": bt.MTYPE_SETUP, "sequence": 0, "result": 0 if ok else 3})
                elif msg["cmdtype"] == bt.CMD_MEDIA_ABILITY:
                    send(
                        bt.MAGIC_CTRL_PRINTER,
                        {
                            "cmdtype": 7,
                            "mtype": bt.MTYPE_CTRL,
                            "sequence": msg["sequence"],
                            "result": 0,
                            "reply": {"storage": self.storages, "upload_storage": self.storages},
                        },
                    )
                elif msg["cmdtype"] == bt.CMD_UPLOAD and "total" in msg["req"]:
                    self.init_req = msg["req"]
                    send(
                        bt.MAGIC_CTRL_PRINTER,
                        {
                            "cmdtype": 5,
                            "mtype": bt.MTYPE_CTRL,
                            "sequence": msg["sequence"],
                            "result": self.init_result,
                            "reply": {"chunk_size": self.chunk_kib, "offset": 0},
                        },
                    )
                elif msg["cmdtype"] == bt.CMD_UPLOAD:
                    req = msg["req"]
                    assert req["size"] == len(data)
                    assert req["offset"] == len(self.received)
                    self.chunks.append(req)
                    self.received += data
                    if "file_md5" in req:
                        send(
                            bt.MAGIC_CTRL_PRINTER,
                            {
                                "cmdtype": 5,
                                "mtype": bt.MTYPE_CTRL,
                                "sequence": msg["sequence"],
                                "result": self.final_result,
                            },
                        )
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            writer.close()


@pytest.fixture
async def printer(server_ssl):
    servers = []

    async def start(**kwargs):
        fake = FakePrinter(**kwargs)
        server = await asyncio.start_server(fake.handle, "127.0.0.1", 0, ssl=server_ssl)
        servers.append(server)
        return fake, server.sockets[0].getsockname()[1]

    yield start
    for s in servers:
        s.close()
        await s.wait_closed()


class TestUpload:
    async def test_multi_chunk_upload_reaches_the_printer_intact(self, printer, tmp_path):
        fake, port = await printer(chunk_kib=1)
        body = bytes(range(256)) * 10 + b"tail"  # 2564 bytes: three 1 KiB chunks
        f = tmp_path / "Cube.gcode.3mf"
        f.write_bytes(body)
        progress = []

        await bt.upload_to_internal_storage(
            "127.0.0.1",
            ACCESS_CODE,
            f,
            "Cube.gcode.3mf",
            progress_callback=lambda a, b: progress.append((a, b)),
            port=port,
        )

        assert fake.received == body
        assert fake.init_req == {"type": "model", "storage": "emmc", "path": "Cube.gcode.3mf", "total": len(body)}
        assert [c["frag_id"] for c in fake.chunks] == [0, 1, 2]
        assert [c["size"] for c in fake.chunks] == [1024, 1024, 516]
        assert "file_md5" not in fake.chunks[0] and "file_md5" not in fake.chunks[1]
        assert fake.chunks[-1]["file_md5"] == hashlib.md5(body).hexdigest()
        assert progress[-1] == (len(body), len(body))

    async def test_existing_name_is_overwritten(self, printer, tmp_path):
        fake, port = await printer(init_result=bt.RESULT_FILE_EXIST)
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x" * 10)
        await bt.upload_to_internal_storage("127.0.0.1", ACCESS_CODE, f, "a.3mf", port=port)
        assert fake.received == b"x" * 10

    async def test_path_is_sent_as_a_basename(self, printer, tmp_path):
        fake, port = await printer()
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x")
        await bt.upload_to_internal_storage("127.0.0.1", ACCESS_CODE, f, "/sub/a.3mf", port=port)
        assert fake.init_req["path"] == "a.3mf"

    async def test_refused_init_raises(self, printer, tmp_path):
        _fake, port = await printer(init_result=-9203)
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x")
        with pytest.raises(bt.TunnelError) as e:
            await bt.upload_to_internal_storage("127.0.0.1", ACCESS_CODE, f, "a.3mf", port=port)
        assert e.value.result == -9203

    async def test_failed_final_reply_raises(self, printer, tmp_path):
        _fake, port = await printer(final_result=2)
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x")
        with pytest.raises(bt.TunnelError, match="result 2"):
            await bt.upload_to_internal_storage("127.0.0.1", ACCESS_CODE, f, "a.3mf", port=port)

    async def test_wrong_access_code_is_refused_without_leaking_it(self, printer, tmp_path):
        _fake, port = await printer()
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x")
        with pytest.raises(bt.TunnelError) as e:
            await bt.upload_to_internal_storage("127.0.0.1", "87654321", f, "a.3mf", port=port)
        assert "87654321" not in str(e.value)

    async def test_no_internal_storage_offered_is_not_uploaded(self, printer, tmp_path):
        fake, port = await printer(storages=("udisk",))
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x")
        with pytest.raises(bt.TunnelError, match="internal storage"):
            await bt.upload_to_internal_storage("127.0.0.1", ACCESS_CODE, f, "a.3mf", port=port)
        assert fake.init_req is None

    async def test_closed_port_raises_tunnel_error(self, tmp_path):
        f = tmp_path / "a.3mf"
        f.write_bytes(b"x")
        with pytest.raises(bt.TunnelError):
            await bt.upload_to_internal_storage("127.0.0.1", ACCESS_CODE, f, "a.3mf", port=1, timeout=2)


class TestFraming:
    def test_frames_round_trip_and_keep_a_partial_rest(self):
        a = bt.encode_frame(bt.MAGIC_CTRL_PRINTER, 1, b'{"result":0}')
        b = bt.encode_frame(bt.MAGIC_LOGIN_PRINTER, 2, b"\0\0\0\0")
        frames, rest = bt.decode_frames(a + b + b[:5])
        assert frames == [(bt.MAGIC_CTRL_PRINTER, b'{"result":0}'), (bt.MAGIC_LOGIN_PRINTER, b"\0\0\0\0")]
        assert rest == b[:5]

    def test_reply_json_head_before_binary(self):
        r = bt.parse_reply(b'{"cmdtype":5,"sequence":3,"result":1,"reply":{"chunk_size":255}}\n\n\xff\xd8')
        assert (r.cmdtype, r.sequence, r.result, r.reply) == (5, 3, 1, {"chunk_size": 255})
        assert bt.parse_reply(b"\xff\xd8 jpeg") is None


class TestRouting:
    def test_fun_bit_31(self):
        assert bt.fun_has_file_tunnel("64039FD193FF9CB7") is True  # a real P2S report
        assert bt.fun_has_file_tunnel("64039FD113FF9CB7") is False
        assert bt.fun_has_file_tunnel(None) is None

    @pytest.mark.parametrize(
        ("state", "expected"),
        [
            (SimpleNamespace(file_tunnel=True, sdcard_reported=True, sdcard=False), True),
            # Stick in: FTPS as before.
            (SimpleNamespace(file_tunnel=True, sdcard_reported=True, sdcard=True), False),
            # Never said whether a stick is in: FTPS as before.
            (SimpleNamespace(file_tunnel=True, sdcard_reported=False, sdcard=False), False),
            # A1/P1: no "fun", port 6000 is the camera.
            (SimpleNamespace(file_tunnel=None, sdcard_reported=True, sdcard=False), False),
            (None, False),
        ],
    )
    def test_tunnel_only_without_external_storage(self, state, expected):
        assert bt.should_upload_over_tunnel(state) is expected

    def test_report_fun_sets_file_tunnel(self):
        client = BambuMQTTClient(ip_address="10.0.0.9", serial_number="P2S0001", access_code=ACCESS_CODE, model="N7")
        client._process_message({"print": {"fun": "64039FD193FF9CB7", "sdcard": False, "command": "push_status"}})
        assert client.state.file_tunnel is True


class TestStartUrl:
    def _client(self):
        client = BambuMQTTClient(ip_address="10.0.0.9", serial_number="P2S0001", access_code=ACCESS_CODE, model="N7")
        client._client = MagicMock()
        client.state.connected = True
        return client

    def test_internal_storage_url_is_sent(self):
        client = self._client()
        assert client.start_print("Cube.gcode.3mf", url=bt.internal_storage_url("Cube.gcode.3mf")) is True
        sent = json.loads(client._client.publish.call_args.args[1])
        assert sent["print"]["url"] == "brtc://emmc/Cube.gcode.3mf"

    def test_default_stays_ftp(self):
        client = self._client()
        assert client.start_print("Cube.gcode.3mf") is True
        sent = json.loads(client._client.publish.call_args.args[1])
        assert sent["print"]["url"] == "ftp://Cube.gcode.3mf"
