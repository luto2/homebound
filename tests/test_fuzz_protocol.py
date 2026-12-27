"""A small run of the protocol fuzzer with every change (the long one: ``tools/fuzz_protocol.py --messages 1000000``)."""
from homebound_server import hub
from tools import fuzz_protocol


def test_broken_messages_break_nothing(monkeypatch) -> None:
    """No error on the server, no change without the right to make it, and a map every app can load."""
    monkeypatch.setattr(hub.TokenBucket, "delay", hub.TokenBucket.delay)      # the fuzzer lifts the limits: put them back
    _, problems, log, answers = fuzz_protocol.run(seed=1, count=4000)
    assert problems == [], "\n".join(log[-20:])
    assert answers["editor ack"] > 50 and answers["viewer reject read_only"] > 50
