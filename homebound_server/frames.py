"""Messages that are encoded once for every socket they go to.

A change on a map goes to everyone on it. Turning it into JSON, compressing it and framing it takes far longer than
handing the bytes to a socket, so a :class:`SharedMessage` keeps the finished frame. That needs every socket to compress
alike: :class:`SharedFrameProtocol` is uvicorn's WebSocket protocol with compression that starts afresh for each message
(``server_no_context_takeover``, RFC 7692 §7.1.1.1), and with a way to write finished frames. The messages themselves are
the same as before, so clients of any version read them.
"""
import asyncio
import time
import json
from typing import Any, ClassVar

from uvicorn.protocols.utils import ClientDisconnected
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from websockets.extensions.permessage_deflate import PerMessageDeflate, ServerPerMessageDeflateFactory
from websockets.frames import Frame, Opcode
from websockets.protocol import State
from websockets.server import ServerProtocol

UNREAD_MAX_BYTES, BEHIND_SECONDS = 48 * 1024 * 1024, 10      # what all slow clients together may leave unread; see wait_for_memory
COMPRESS_FROM_BYTES = 300
UNPACK_BYTES = 4096
EXTENSION = "homebound.frames"           # where the app finds the protocol in the socket's ASGI scope


def encode(message: dict) -> str:
    """Return a message as JSON text, without the spaces."""
    return json.dumps(message, separators=(",", ":"))


class SharedMessage(dict):
    """A message for several sockets. It must not change any more once it was sent to the first."""

    def __init__(self, message: dict) -> None:
        """Take over a message."""
        super().__init__(message)
        self._text: str | None = None
        self._frames: dict[int, bytes] = {}      # by compression window; 0: not compressed

    @property
    def text(self) -> str:
        """The message as JSON text."""
        if self._text is None:
            self._text = encode(self)
        return self._text

    def frame(self, protocol: "SharedFrameProtocol") -> bytes:
        """Return the finished frame for a socket."""
        window = protocol.shared_window
        if window not in self._frames:
            self._frames[window] = protocol.frame(self.text)
        return self._frames[window]


class SharedGroup:
    """Messages that go to a socket together, and perhaps to several sockets."""

    def __init__(self, messages: list[dict]) -> None:
        """Take over the messages."""
        self.messages = messages
        self._frames: dict[int, bytes] = {}

    def frame(self, protocol: "SharedFrameProtocol") -> bytes:
        """Return the finished frames for a socket, one after the other."""
        window = protocol.shared_window
        if window not in self._frames:
            self._frames[window] = b"".join([protocol.frame_of(message) for message in self.messages])
        return self._frames[window]


class SharedFrameProtocol(WebSocketsSansIOProtocol):
    """uvicorn's WebSocket protocol, plus writing finished frames."""

    behind: "ClassVar[dict[SharedFrameProtocol, float]]" = {}       # clients that are slower than we write -> since when
    shared_window = 0
    held = b""                               # received, but not unpacked yet
    late_pong = b""                          # the answer to the newest ping, while the client is too slow for it

    def data_received(self, data: bytes) -> None:
        """Take in what a client sent."""
        self.held += data
        self.unpack()

    def unpack(self) -> None:
        """Unpack a little at a time, and only once the app has taken what came before.

        A few hundred compressed bytes can hold a message of the largest size, so a single read from the network
        could fill the memory otherwise.
        """
        while self.held and not self.disconnected and (self.queue.empty() or self.close_sent):
            part, self.held = self.held[:UNPACK_BYTES], self.held[UNPACK_BYTES:]
            super().data_received(part)
        if self.held and not self.read_paused and not self.disconnected:
            self.read_paused = True
            self.transport.pause_reading()

    async def send(self, message: Any) -> None:
        """Send as uvicorn does; after a close, read on to the client's own close, which may be held here already."""
        await super().send(message)
        if self.close_sent:
            self.unpack()                        # what comes after a close is thrown away, not queued

    async def receive(self) -> Any:
        """Give the app the next message, then unpack more."""
        message = await self.queue.get()
        self.unpack()
        if self.read_paused and self.queue.empty() and not self.held:
            self.read_paused = False
            self.transport.resume_reading()
        return message

    def __init__(self, *arguments: Any, **keywords: Any) -> None:
        """Set up the connection with compression that keeps nothing between messages."""
        super().__init__(*arguments, **keywords)
        if self.config.ws_per_message_deflate:
            self.conn = ServerProtocol(
                extensions=[ServerPerMessageDeflateFactory(server_no_context_takeover=True, server_max_window_bits=12,
                                                           client_max_window_bits=12, compress_settings={"memLevel": 5})],
                max_size=self.config.ws_max_size, logger=self.logger)

    def handle_connect(self, event: Any) -> None:
        """Accept the handshake as uvicorn does, and show the app this protocol."""
        super().handle_connect(event)
        for extension in self.conn.extensions:
            if isinstance(extension, PerMessageDeflate):
                self.shared_window = extension.local_max_window_bits
        if hasattr(self, "scope"):               # not after a refused handshake
            self.scope["extensions"][EXTENSION] = {"protocol": self}     # type: ignore[index]

    def frame(self, text: str) -> bytes:
        """Return a text message as a finished frame."""
        data = text.encode()
        # a short one hardly shrinks: it goes out plain, which RFC 7692 leaves open for every message (§6)
        extensions = self.conn.extensions if len(data) >= COMPRESS_FROM_BYTES else []
        return Frame(Opcode.TEXT, data).serialize(mask=False, extensions=extensions)

    def frame_of(self, message: "dict | SharedGroup") -> bytes:
        """Return the finished frame of a message, or the frames of a group."""
        if isinstance(message, (SharedMessage, SharedGroup)):
            return message.frame(self)
        return self.frame(encode(message))

    @property
    def has_room(self) -> bool:
        """Whether a message can be written now (False while the client is too slow, or once the socket is closing)."""
        return self.writable.is_set() and self._is_open

    @property
    def _is_open(self) -> bool:
        return not self.disconnected and not self.close_sent and self.conn.state is State.OPEN

    def pause_writing(self) -> None:
        """The client reads more slowly than we write."""
        super().pause_writing()
        self.behind.setdefault(self, time.monotonic())

    def connection_lost(self, exc: Exception | None) -> None:
        """Forget what the client didn't read."""
        self.behind.pop(self, None)
        super().connection_lost(exc)

    @classmethod
    async def wait_for_memory(cls) -> None:
        """Wait until the clients that are behind leave room for another map; one that takes long is dropped for it.

        Each may keep a whole map waiting here for as long as it reads a little, so all of them share one limit.
        """
        while sum(each.unread for each in cls.behind) > UNREAD_MAX_BYTES:
            oldest, since = next(iter(cls.behind.items()))
            if time.monotonic() - since > BEHIND_SECONDS:
                cls.behind.pop(oldest)
                oldest.abort()
            else:
                await asyncio.sleep(0.1)

    def handle_ping(self) -> None:
        """Answer a ping. While the client is still reading a big map, only the newest one, once it caught up.

        RFC 6455 §5.5.3 leaves out the older ones, so a flood of pings can't fill the memory with answers.
        """
        if self.writable.is_set():
            super().handle_ping()
        else:
            self.late_pong = b"".join(self.conn.data_to_send())

    def resume_writing(self) -> None:
        """The client caught up: answer its ping, then go on."""
        super().resume_writing()
        self.behind.pop(self, None)
        pong, self.late_pong = self.late_pong, b""
        if pong and self._is_open:
            self.transport.write(pong)

    @property
    def unread(self) -> int:
        """How many bytes wait for the client to read them."""
        return self.transport.get_write_buffer_size()

    def abort(self) -> None:
        """Drop the connection and everything still waiting to be written."""
        self.transport.abort()

    def write_now(self, message: "dict | SharedGroup") -> None:
        """Write a message to a socket that has room."""
        self.transport.write(self.frame_of(message))

    async def send_messages(self, messages: "list[dict | SharedGroup]") -> None:
        """Write messages in one go, once the socket has room.

        Raises:
            ClientDisconnected: If the socket is closed or closing.
        """
        frames = [self.frame_of(message) for message in messages]
        await self.writable.wait()
        if not self._is_open:
            raise ClientDisconnected()
        self.transport.write(b"".join(frames))


async def next_messages(outbox: asyncio.Queue) -> list:
    """Wait for a message and return it with everything else that is waiting."""
    messages = [await outbox.get()]
    while not outbox.empty():
        messages.append(outbox.get_nowait())
    return messages
