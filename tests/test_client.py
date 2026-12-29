import socket
import threading
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from custom_components.redmi_buds.mma.client import BudsClient, Session, rfcomm_socket
from custom_components.redmi_buds.mma.connection import InvalidAddress, InvalidChannel
from custom_components.redmi_buds.mma.protocol import (
    GET_CONFIG,
    GET_INFO,
    SET_CONFIG,
    ConnectionError,
    DeviceRejected,
    IncompatibleDevice,
    ProtocolError,
    RequestTimeout,
    StreamParser,
    UnsupportedTransport,
    WriteUnconfirmed,
)

from .support import ADDRESS, FakeSocket, response


class ClientTests(unittest.TestCase):
    def client(self, sock):
        return BudsClient(ADDRESS, socket_factory=lambda: sock)

    def test_snapshot_and_socket_closed(self):
        sock = FakeSocket()
        data = self.client(sock).read()
        self.assertEqual(data.serial, "TEST-SERIAL-000001")
        self.assertEqual(data.equalizer, 5)
        self.assertTrue(data.latency)
        self.assertEqual(data.gestures[2], (5, 4))
        self.assertEqual(sock.target, (ADDRESS, 6))
        self.assertEqual(sock.connect_timeout, 15)
        self.assertTrue(sock.closed)

    def test_serial_with_only_padding_is_missing(self):
        sock = FakeSocket()
        sock.config[0x27] = b"\x00" * 8
        snapshot = self.client(sock).read()
        self.assertIsNone(snapshot.serial)
        self.assertEqual(snapshot.info.batteries[0].level, 100)

    def test_notification_before_ack_not_matching_reply(self):
        sock = FakeSocket()
        client = self.client(sock)
        result = client.set_config(0x2F, 0)
        self.assertFalse(result.latency)
        replies = [f for f in sock.sent if not f.is_request]
        self.assertEqual(len(replies), 1)
        self.assertEqual((replies[0].opcode, replies[0].status), (0xF4, 0))
        self.assertEqual(len([f for f in sock.sent if f.opcode == 0xF2]), 1)

    def test_connection_uses_normalized_mac_and_accepts_channel_limits(self):
        for address, channel in ((" aa-bb-cc-dd-ee-01 ", 1), (ADDRESS.lower(), 30)):
            with self.subTest(channel=channel):
                sock = FakeSocket()
                BudsClient(address, channel, socket_factory=lambda: sock).probe()
                self.assertEqual(sock.target, (ADDRESS, channel))

    def test_invalid_connection_settings_fail_before_creating_socket(self):
        factory = Mock()
        cases = [("not-a-mac", 6, InvalidAddress), (None, 6, InvalidAddress)]
        cases += [
            (ADDRESS, channel, InvalidChannel) for channel in (0, 31, True, 6.5, "6")
        ]
        for address, channel, error in cases:
            with self.subTest(address=address, channel=channel):
                with self.assertRaises(error):
                    BudsClient(address, channel, socket_factory=factory).probe()
                factory.assert_not_called()

    def test_gesture_read_modify_write_preserves_other_side(self):
        sock = FakeSocket()
        result = self.client(sock).set_gesture(1, 0, 1)
        self.assertEqual(result.gestures[1], (1, 3))
        write = next(f for f in sock.sent if f.opcode == 0xF2)
        self.assertEqual(write.data, bytes.fromhex("05 00 02 01 01 03"))
        self.assertEqual(result.gestures[3], (0, 9))

    def test_disallowed_long_and_tap_actions_are_blocked(self):
        for args in (
            (3, 0, 1),
            (3, 0, 5),
            (1, 0, 0),
            (2, 0, 0),
            (4, 0, 0),
            (5, 0, 1),
            (1, 2, 1),
        ):
            sock = FakeSocket()
            with self.assertRaises(ValueError):
                self.client(sock).set_gesture(*args)
            self.assertEqual(sock.sent, [])

    def test_long_press_writes_use_type_03_and_preserve_the_other_side(self):
        for side in (0, 1):
            for action in (8, 0, 9):
                with self.subTest(side=side, action=action):
                    sock = FakeSocket()
                    expected = [0, 9]
                    expected[side] = action
                    data = self.client(sock).set_gesture(3, side, action)
                    self.assertEqual(data.gestures[3], tuple(expected))
                    write = next(frame for frame in sock.sent if frame.opcode == 0xF2)
                    self.assertEqual(write.data, bytes((5, 0, 2, 3, *expected)))

    def test_new_tap_actions_write_readback_and_preserve_opposite_side(self):
        cases = [(gesture, action) for gesture in (1, 2, 4) for action in (8, 9)]
        cases += [(4, 2), (4, 3)]
        for gesture, action in cases:
            with self.subTest(gesture=gesture, action=action):
                sock = FakeSocket()
                previous = self.client(FakeSocket()).read().gestures[gesture]
                result = self.client(sock).set_gesture(gesture, 0, action)
                self.assertEqual(result.gestures[gesture], (action, previous[1]))
                write = next(frame for frame in sock.sent if frame.opcode == 0xF2)
                self.assertEqual(
                    write.data, bytes((5, 0, 2, gesture, action, previous[1]))
                )

    def test_incompatible_product_blocks_write(self):
        sock = FakeSocket()
        sock.info = sock.info.replace(
            bytes.fromhex("27 17 50 9b"), bytes.fromhex("27 17 50 9c")
        )
        with self.assertRaises(IncompatibleDevice):
            self.client(sock).set_config(7, 0)
        self.assertFalse(any(f.opcode == 0xF2 for f in sock.sent))
        self.assertTrue(sock.closed)

    def test_write_uncertain_and_never_retried(self):
        sock = FakeSocket()
        sock.drop_write = True
        with self.assertRaises(WriteUnconfirmed):
            self.client(sock).set_config(7, 0)
        self.assertEqual(len([f for f in sock.sent if f.opcode == 0xF2]), 1)
        self.assertTrue(sock.closed)

    def test_applied_write_without_confirmation_is_not_retried(self):
        class LostAckSocket(FakeSocket):
            def __init__(self, failure):
                super().__init__()
                self.failure = failure

            def sendall(self, data):
                frame = StreamParser().feed(data)[0]
                super().sendall(data)
                if frame.is_request and frame.opcode == SET_CONFIG:
                    if self.failure == "ack_lost":
                        self.pending.clear()
                    elif self.failure == "write_send_timeout":
                        raise TimeoutError("Write send timed out")
                if not frame.is_request and self.failure == "reply_send_timeout":
                    raise TimeoutError("Notification reply timed out")

        for failure, cause in (
            ("ack_lost", ConnectionError),
            ("write_send_timeout", RequestTimeout),
            ("reply_send_timeout", RequestTimeout),
        ):
            with self.subTest(failure=failure):
                sock = LostAckSocket(failure)
                with self.assertRaises(WriteUnconfirmed) as caught:
                    self.client(sock).set_config(7, 0)
                self.assertIsInstance(caught.exception.__cause__, cause)
                self.assertEqual(sock.config[7], b"\x00")
                self.assertEqual(sum(f.opcode == SET_CONFIG for f in sock.sent), 1)
                self.assertTrue(sock.closed)

    def test_readback_failure_after_accepted_write_is_unconfirmed(self):
        class ReadbackFailureSocket(FakeSocket):
            def __init__(self, opcode, config_id, failure):
                super().__init__()
                self.failure_target = (opcode, config_id)
                self.failure = failure

            def sendall(self, data):
                frame = StreamParser().feed(data)[0]
                config_id = (
                    int.from_bytes(frame.data, "big")
                    if frame.opcode == GET_CONFIG
                    else None
                )
                written = any(f.opcode == SET_CONFIG for f in self.sent)
                if (
                    written
                    and frame.is_request
                    and (frame.opcode, config_id) == self.failure_target
                ):
                    self.sent.append(frame)
                    if self.failure == "reject":
                        self.pending.extend(
                            response(frame.opcode, frame.sequence, status=0xFF)
                        )
                    elif self.failure == "oserror":
                        raise OSError("Readback connection failed")
                    return
                super().sendall(data)

        targets = [
            (GET_INFO, None),
            (GET_CONFIG, 0x27),
            (GET_CONFIG, 0x2F),
            (GET_CONFIG, 7),
            (GET_CONFIG, 2),
        ]
        for opcode, config_id in targets:
            for failure in ("reject", "eof", "oserror"):
                with self.subTest(opcode=opcode, config_id=config_id, failure=failure):
                    sock = ReadbackFailureSocket(opcode, config_id, failure)
                    with self.assertRaisesRegex(
                        WriteUnconfirmed, "refresh before trying again"
                    ) as caught:
                        self.client(sock).set_config(7, 0)
                    expected_cause = {
                        "reject": DeviceRejected,
                        "eof": ConnectionError,
                        "oserror": OSError,
                    }[failure]
                    self.assertIsInstance(caught.exception.__cause__, expected_cause)
                    self.assertEqual(sock.config[7], b"\x00")
                    self.assertEqual(sum(f.opcode == SET_CONFIG for f in sock.sent), 1)
                    self.assertTrue(sock.closed)

    def test_rejected_write(self):
        sock = FakeSocket()
        sock.reject_write = True
        with self.assertRaises(DeviceRejected):
            self.client(sock).set_config(7, 0)
        self.assertEqual(sock.config[7], b"\x05")
        self.assertEqual([f.opcode for f in sock.sent], [GET_INFO, SET_CONFIG])
        self.assertTrue(sock.closed)

    def test_connect_failure_closes_socket(self):
        sock = FakeSocket()
        sock.connect_error = True
        with self.assertRaises(ConnectionError):
            self.client(sock).read()
        self.assertTrue(sock.closed)

    def test_read_send_timeout_closes_socket(self):
        class SendTimeoutSocket(FakeSocket):
            def sendall(self, data):
                raise TimeoutError("Read send timed out")

        sock = SendTimeoutSocket()
        with self.assertRaises(RequestTimeout):
            self.client(sock).read()
        self.assertTrue(sock.closed)

    def test_close_is_permanent(self):
        sock = FakeSocket()
        client = self.client(sock)
        client.close()
        with self.assertRaises(ConnectionError):
            client.read()
        self.assertEqual(sock.sent, [])

    def test_close_interrupts_an_active_socket_read(self):
        started, released = threading.Event(), threading.Event()

        class BlockingSocket(FakeSocket):
            def recv(self, size):
                started.set()
                if not released.wait(2):
                    raise AssertionError("Client did not interrupt its socket")
                return b""

            def shutdown(self, how):
                released.set()

            def close(self):
                released.set()
                super().close()

        sock = BlockingSocket()
        client = self.client(sock)
        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(client.read)
            try:
                self.assertTrue(started.wait(1))
                client.close()
                with self.assertRaises(ConnectionError):
                    future.result(timeout=1)
                self.assertTrue(sock.closed)
            finally:
                released.set()

    def test_sequence_wraps(self):
        client = self.client(FakeSocket())
        client._sequence = 255
        self.assertEqual(client._next_sequence(), 0)
        self.assertEqual(client._next_sequence(), 1)

    def test_eof_and_wrong_opcode_sequence(self):
        class Incoming(FakeSocket):
            def sendall(self, data):
                self.pending.extend(response(0xF2, 1) + response(2, 2))

        with self.assertRaises(ConnectionError):
            Session(Incoming(), lambda: 1).request(2, b"\xff" * 4)

    def test_timeout_has_global_deadline(self):
        class NoResponse(FakeSocket):
            def sendall(self, data):
                pass

            def recv(self, size):
                raise TimeoutError

        ticks = iter(range(100))
        with self.assertRaises(RequestTimeout):
            Session(NoResponse(), lambda: 1, clock=lambda: next(ticks)).request(
                2, b"\xff" * 4
            )

    def test_set_gesture_rejects_unreported_gesture_without_writing(self):
        sock = FakeSocket()
        sock.config[2] = b"\x01\x01\x02"
        with self.assertRaisesRegex(ProtocolError, "Requested gesture is not reported"):
            self.client(sock).set_gesture(4, 0, 1)
        self.assertFalse(any(f.opcode == SET_CONFIG for f in sock.sent))
        self.assertEqual(sock.config[2], b"\x01\x01\x02")
        self.assertTrue(sock.closed)

    def test_set_gesture_rejects_unknown_opposite_action_without_writing(self):
        for side, config in (
            (0, b"\x01\x01\xff"),
            (1, b"\x01\xff\x01"),
            (0, b"\x01\x01\x06"),
            (1, b"\x01\x06\x01"),
        ):
            with self.subTest(side=side, config=config.hex()):
                sock = FakeSocket()
                sock.config[2] = config
                with self.assertRaisesRegex(
                    ProtocolError, "Cannot safely preserve the opposite-side gesture"
                ):
                    self.client(sock).set_gesture(1, side, 2)
                self.assertFalse(any(f.opcode == SET_CONFIG for f in sock.sent))
                self.assertEqual(sock.config[2], config)
                self.assertTrue(sock.closed)


class TransportAndConfigGuardTests(unittest.TestCase):
    def _patch_platform_socket(self, *, af_bluetooth=True, btproto_rfcomm=True):
        """Patch only mma.client's socket reference, never the global module."""
        fake = types.SimpleNamespace(SOCK_STREAM=6, socket=Mock())
        if af_bluetooth:
            fake.AF_BLUETOOTH = 31
        if btproto_rfcomm:
            fake.BTPROTO_RFCOMM = 3
        return patch("custom_components.redmi_buds.mma.client.socket", fake), fake

    def test_rfcomm_socket_rejects_missing_af_bluetooth(self):
        patcher, fake = self._patch_platform_socket(
            af_bluetooth=False, btproto_rfcomm=True
        )
        with patcher:
            with self.assertRaises(UnsupportedTransport):
                rfcomm_socket()
        fake.socket.assert_not_called()

    def test_rfcomm_socket_rejects_missing_btproto_rfcomm(self):
        patcher, fake = self._patch_platform_socket(
            af_bluetooth=True, btproto_rfcomm=False
        )
        with patcher:
            with self.assertRaises(UnsupportedTransport):
                rfcomm_socket()
        fake.socket.assert_not_called()

    def test_rfcomm_socket_rejects_missing_both_constants(self):
        patcher, fake = self._patch_platform_socket(
            af_bluetooth=False, btproto_rfcomm=False
        )
        with patcher:
            with self.assertRaises(UnsupportedTransport):
                rfcomm_socket()
        fake.socket.assert_not_called()

    def test_rfcomm_socket_uses_rfcomm_constructor(self):
        created = Mock()
        patcher, fake = self._patch_platform_socket()
        fake.socket.return_value = created
        with patcher:
            self.assertIs(rfcomm_socket(), created)
        fake.socket.assert_called_once_with(31, 6, 3)

    def test_socket_factory_oserror_becomes_chained_connection_error(self):
        cause = OSError("factory failed")
        factory = Mock(side_effect=cause)
        with self.assertRaises(ConnectionError) as caught:
            BudsClient(ADDRESS, socket_factory=factory).probe()
        self.assertIs(caught.exception.__cause__, cause)

    def test_close_runs_close_despite_shutdown_oserror(self):
        sock = FakeSocket()
        order: list[str] = []

        def failing_shutdown(how):
            order.append("shutdown")
            raise OSError("shutdown failed")

        def recording_close():
            order.append("close")
            FakeSocket.close(sock)

        sock.shutdown = Mock(side_effect=failing_shutdown)
        sock.close = Mock(side_effect=recording_close)
        client = BudsClient(ADDRESS, socket_factory=lambda: sock)
        client._active = sock
        client.close()
        sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        sock.close.assert_called_once_with()
        self.assertEqual(order, ["shutdown", "close"])

    def test_repeated_close_is_idempotent(self):
        client = BudsClient(ADDRESS, socket_factory=FakeSocket)
        client.close()
        client.close()
        with self.assertRaises(ConnectionError):
            client.read()

    def test_set_config_rejects_unknown_id_before_socket_creation(self):
        factory = Mock()
        with self.assertRaises(ValueError):
            BudsClient(ADDRESS, socket_factory=factory).set_config(0x99, 0)
        factory.assert_not_called()

    def test_set_config_rejects_invalid_latency_before_socket_creation(self):
        factory = Mock()
        with self.assertRaises(ValueError):
            BudsClient(ADDRESS, socket_factory=factory).set_config(0x2F, 2)
        factory.assert_not_called()

    def test_set_config_rejects_invalid_equalizer_before_socket_creation(self):
        factory = Mock()
        with self.assertRaises(ValueError):
            BudsClient(ADDRESS, socket_factory=factory).set_config(7, 2)
        factory.assert_not_called()

    def test_valid_equalizer_write_emits_set_config_and_reads_back(self):
        sock = FakeSocket()
        result = BudsClient(ADDRESS, socket_factory=lambda: sock).set_config(7, 1)
        writes = [f for f in sock.sent if f.opcode == SET_CONFIG]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0].data, bytes.fromhex("03 00 07 01"))
        self.assertEqual(result.equalizer, 1)
        self.assertEqual(sock.config[7], b"\x01")

    def test_unknown_latency_response_is_protocol_error(self):
        sock = FakeSocket()
        sock.config[0x2F] = b"\x02"
        with self.assertRaisesRegex(ProtocolError, "Unrecognized low-latency state"):
            BudsClient(ADDRESS, socket_factory=lambda: sock).read()
        self.assertFalse(any(f.opcode == SET_CONFIG for f in sock.sent))

    def test_unavailable_latency_response_maps_to_none(self):
        sock = FakeSocket()
        sock.config[0x2F] = b"\xff\xff"
        result = BudsClient(ADDRESS, socket_factory=lambda: sock).read()
        self.assertIsNone(result.latency)

    def test_session_expired_before_send_times_out_without_sending(self):
        sock = FakeSocket()
        session = Session(sock, lambda: 1, clock=iter([0, 10, 20]).__next__)
        with self.assertRaises(RequestTimeout):
            session.request(GET_INFO, b"\xff" * 4)
        self.assertEqual(sock.sent, [])
