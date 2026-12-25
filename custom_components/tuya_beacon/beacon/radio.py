"""Raw HCI transmitter and listener that shares the adapter with BlueZ."""
import errno
import fcntl
import logging
import re
import socket
import struct
import time
from contextlib import contextmanager

LOG = logging.getLogger('beacon_cooked')
AIRTIME = 0.7
TIMEOUT = 3  # The kernel gives up on a command after 2 seconds.
HCI_FILTER, EVENT_PACKETS = 2, 1 << 4
COMMAND_COMPLETE, COMMAND_STATUS, LE_META = 0x0e, 0x0f, 0x3e
HCIDEVUP, HCIDEVDOWN, HCIGETDEVINFO = 0x400448c9, 0x400448ca, 0x800448d3
DISALLOWED, UNKNOWN_SET = 0x0c, 0x42
STATUS = {0x07: 'no free advertising slot', DISALLOWED: 'adapter busy', 0x01: 'command not supported'}
REASONS = {errno.ENETDOWN: 'adapter is down', errno.ERFKILL: 'adapter is blocked by rfkill',
           errno.ENODEV: 'adapter not found', errno.EBUSY: 'adapter busy',
           errno.EPERM: 'permission denied, CAP_NET_RAW and CAP_NET_ADMIN are required',
           errno.EACCES: 'permission denied, CAP_NET_RAW and CAP_NET_ADMIN are required'}
HANDLE = b'\xef'  # BlueZ numbers its advertising sets from 1.
# Both: connectable undirected legacy PDU, 20 ms, random own address, all channels.
EXTENDED_PARAMETERS = HANDLE + bytes.fromhex('1300200000200000070100000000000000007f0100010000')
LEGACY_PARAMETERS = bytes.fromhex('200020000001000000000000000700')


class CommandError(RuntimeError):
    def __init__(self, adapter, ocf, status):
        super().__init__(f'{adapter}: {STATUS.get(status, "command refused")} '
                         f'(command {0x2000 | ocf:#x}, status {status:#x})')
        self.status = status


def advertisements(packet):
    """Return (address, data, rssi) for each report in an LE advertising event."""
    found = []
    if len(packet) < 5 or packet[:2] != bytes([4, LE_META]) or packet[3] not in (0x02, 0x0d):
        return found
    # Offsets inside one report: address, RSSI (None: after the data), data length.
    address_at, rssi_at, length_at = (3, 13, 23) if packet[3] == 0x0d else (2, None, 8)
    offset = 5
    for _ in range(packet[4]):
        start = offset + length_at + 1
        if start > len(packet):
            break
        end = start + packet[start - 1]
        rssi = end if rssi_at is None else offset + rssi_at
        offset_next = end + (rssi_at is None)
        if offset_next > len(packet):
            break
        address = packet[offset + address_at:offset + address_at + 6][::-1]
        found.append((address, packet[start:end], struct.unpack_from('b', packet, rssi)[0]))
        offset = offset_next
    return found


class Radio:
    def __init__(self, adapter):
        if not re.fullmatch(r'hci\d+', adapter):
            raise ValueError('Invalid adapter')
        self.adapter = adapter
        self.index = int(adapter[3:])
        self.extended = None
        self.sender = None
        self.prepared = False

    @contextmanager
    def _channel(self, *events, opcode=0):
        mask = sum(1 << event for event in events)
        try:
            with socket.socket(socket.AF_BLUETOOTH, socket.SOCK_RAW, socket.BTPROTO_HCI) as channel:
                channel.bind((self.index,))
                channel.setsockopt(0, HCI_FILTER, struct.pack(
                    '<IIIH2x', EVENT_PACKETS, mask & 0xffffffff, mask >> 32, opcode))
                yield channel
        except TimeoutError as error:
            raise TimeoutError(f'{self.adapter}: adapter does not answer') from error
        except OSError as error:
            if error.errno not in REASONS:
                raise
            raise OSError(error.errno, f'{self.adapter}: {REASONS[error.errno]}') from error

    def command(self, ocf, payload=b'', allowed=()):
        code = (0x2000 | ocf).to_bytes(2, 'little')
        with self._channel(COMMAND_COMPLETE, COMMAND_STATUS, opcode=0x2000 | ocf) as channel:
            deadline = time.monotonic() + TIMEOUT
            channel.settimeout(TIMEOUT)
            channel.send(b'\x01' + code + bytes([len(payload)]) + payload)
            while True:
                channel.settimeout(max(0.01, deadline - time.monotonic()))
                packet = channel.recv(512)
                if len(packet) >= 7 and packet[1] == COMMAND_COMPLETE and packet[4:6] == code:
                    status, reply = packet[6], packet[7:]
                    break
                if len(packet) >= 7 and packet[1] == COMMAND_STATUS and packet[5:7] == code and packet[3]:
                    status, reply = packet[3], b''
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError
        if status and status not in allowed:
            raise CommandError(self.adapter, ocf, status)
        return reply

    def probe(self):
        """Check that the adapter answers; use the same extended-mode test as the kernel."""
        features = self.command(0x03)
        self.extended = len(features) > 1 and bool(features[1] & 0x10)

    def address(self):
        info = bytearray(struct.pack('<H', self.index).ljust(128, b'\0'))
        with self._channel() as channel:
            fcntl.ioctl(channel, HCIGETDEVINFO, info)
        return bytes(info[10:16][::-1]).hex(':').upper()

    def recover(self):
        """Power-cycle a stuck adapter. HCIDEVRESET would leave LE events masked."""
        LOG.warning('%s does not answer, restarting it', self.adapter)
        self.prepared = False
        with self._channel() as channel:
            fcntl.ioctl(channel, HCIDEVDOWN, self.index)
            try:
                fcntl.ioctl(channel, HCIDEVUP, self.index)
            except OSError as error:
                if error.errno != errno.EALREADY:
                    raise

    def _recovering(self, operation):
        try:
            return operation()
        except TimeoutError as error:
            try:
                self.recover()
            except OSError as failure:
                raise TimeoutError(f'{error}; restart failed: {failure}') from failure
            return operation()

    def _quietly(self, ocf, payload, allowed=()):
        try:
            self.command(ocf, payload, allowed)
        except (OSError, RuntimeError) as error:
            LOG.warning('Bluetooth cleanup failed: %s', error)
            return False
        return True

    def _disable(self):
        if self.extended:
            return 0x39, b'\0\x01' + HANDLE + b'\0\0\0', (DISALLOWED, UNKNOWN_SET)
        return 0x0a, b'\0', (DISALLOWED,)  # Legacy adapters have a single, shared slot.

    def stop(self):
        """End our own transmission only. Never raises: it must not hide an earlier error."""
        self.prepared = False
        if self.extended is None:
            try:
                self.probe()
            except (OSError, RuntimeError) as error:
                LOG.warning('Bluetooth cleanup failed: %s', error)
                return False
        done = self._quietly(*self._disable())
        if done and self.extended:
            done = self._quietly(0x3c, HANDLE, (DISALLOWED, UNKNOWN_SET))
        return done

    def prepare(self, sender):
        self.sender = sender
        self._recovering(self._prepare)

    def _prepare(self):
        self.prepared = False
        self.probe()
        self.command(*self._disable())
        if self.extended:
            self.command(0x36, EXTENDED_PARAMETERS)
            self.command(0x35, HANDLE + self.sender[::-1])
        else:
            self._set_address(self.sender[::-1])
            self.command(0x06, LEGACY_PARAMETERS)
            self.command(0x09, b'\0' * 32)  # Empty scan response.
        self.prepared = True

    def _set_address(self, address):
        try:
            self.command(0x05, address)
            return
        except CommandError as error:
            if error.status != DISALLOWED:
                raise
        # Refused while anybody scans: interrupt that scan and resume it.
        self.command(0x0c, b'\0\0')
        scanning = True
        try:
            self.command(0x05, address)
        except CommandError as error:
            scanning = error.status != DISALLOWED  # Still refused: a connection, not a scan.
            raise
        finally:
            if scanning:
                # Duplicates stay unfiltered: the kernel no longer restarts this scan by itself.
                self._quietly(0x0c, b'\x01\0')

    def send(self, raw):
        if len(raw) != 31:
            raise ValueError('Invalid advertising frame')
        try:
            self._recovering(lambda: self._transmit(raw))
            time.sleep(AIRTIME)
        finally:
            self._quietly(*self._disable())

    def _transmit(self, raw):
        if not self.prepared:
            self._prepare()
        if self.extended:
            self.command(0x37, HANDLE + b'\x03\x01\x1f' + raw)
            # The controller stops by itself shortly after AIRTIME, even if this process dies.
            duration = round(AIRTIME * 100) + 20
            self.command(0x39, b'\x01\x01' + HANDLE + duration.to_bytes(2, 'little') + b'\0')
        else:
            self.command(0x08, b'\x1f' + raw)
            self.command(0x0a, b'\x01')

    def _start_scan(self):
        """Start a passive scan; False when one is already running and can be shared."""
        self.probe()
        # An active raw scan would leave the kernel's discovery state stuck.
        parameters = (0x41, '0000010010001000') if self.extended else (0x0b, '00100010000000')
        try:
            self.command(parameters[0], bytes.fromhex(parameters[1]))
        except CommandError as error:
            if error.status != DISALLOWED:
                raise
            return False
        self._scan(True)
        return True

    def _scan(self, enable):
        send = self.command if enable else self._quietly
        if self.extended:
            send(0x42, bytes([enable]) + b'\0' * 5, () if enable else (DISALLOWED,))
        else:
            send(0x0c, bytes([enable, 0]), () if enable else (DISALLOWED,))

    def listen(self, seconds, stop_when=None):
        """Return the distinct (address, data, rssi) heard, most recent last."""
        heard = {}
        own = self._recovering(self._start_scan)
        try:
            # Opened after our own commands: any scan command seen here is somebody else's.
            with self._channel(COMMAND_COMPLETE, LE_META) as channel:
                deadline = time.monotonic() + seconds
                while (left := deadline - time.monotonic()) > 0:
                    channel.settimeout(left)
                    try:
                        packet = channel.recv(4096)
                    except TimeoutError:
                        break
                    if packet[1:2] == bytes([COMMAND_COMPLETE]):
                        if packet[4:6] in (b'\x0b\x20', b'\x0c\x20', b'\x41\x20', b'\x42\x20'):
                            own = False
                        continue
                    for address, data, rssi in advertisements(packet):
                        heard.pop((address, data), None)
                        heard[address, data] = rssi
                        if stop_when and stop_when(address, data, rssi):
                            return [(*key, value) for key, value in heard.items()]
        finally:
            if own:
                self._scan(False)
        return [(*key, value) for key, value in heard.items()]
