"""The in-process queue: one message per poll, stamped when it was sent."""

from __future__ import annotations

import pytest

from app.agent.queue import InputQueue, NotRunning
from app.core.messages import ImageContent, content_text
from tests.fakes import FixedClock, SequenceIds


def make_queue(clock: FixedClock | None = None) -> tuple[InputQueue, FixedClock]:
    moment = clock or FixedClock()
    return InputQueue(clock=moment, ids=SequenceIds("input")), moment


def test_a_poll_hands_out_one_message_with_the_time_it_was_queued() -> None:
    queue, clock = make_queue()
    queue.start_run()

    queued = queue.push("steering", "change of plan")
    clock.advance(5)
    messages = queue.take_steering()

    assert [content_text(message.content) for message in messages] == ["change of plan"]
    assert messages[0].timestamp == queued.enqueued_at
    assert queue.take_steering() == []


def test_a_follow_up_is_kept_apart_from_a_steer() -> None:
    queue, _ = make_queue()
    queue.start_run()

    queue.push("steering", "now")
    queue.push("follow_up", "afterwards")

    assert [content_text(item.content) for item in queue.take_follow_up()] == [
        "afterwards"
    ]
    assert [content_text(item.content) for item in queue.take_steering()] == ["now"]


def test_a_message_can_carry_an_image_block() -> None:
    queue, _ = make_queue()
    queue.start_run()
    image = ImageContent(data="aGVsbG8=", mime_type="image/png")

    queue.push("steering", "look", (image,))
    messages = queue.take_steering()

    assert [block.type for block in messages[0].content] == ["text", "image"]
    assert messages[0].content[0].text == "look"
    assert messages[0].content[1].mime_type == "image/png"


def test_a_queue_for_an_earlier_run_reads_nothing() -> None:
    queue, _ = make_queue()
    first = queue.start_run()
    queue.push("steering", "for this run")
    queue.finish_run(None)

    queue.start_run()

    assert queue.take_steering() == []
    assert queue.get("input-1").token == first
    assert queue.get("input-1").status == "unanswered"


def test_pushing_while_idle_is_refused() -> None:
    queue, _ = make_queue()

    with pytest.raises(NotRunning):
        queue.push("steering", "too late")


def test_an_unknown_id_is_not_reported_as_queued() -> None:
    queue, _ = make_queue()
    assert queue.get("no-such-input") is None


def test_a_run_that_ends_closes_what_it_never_read() -> None:
    queue, _ = make_queue()
    queue.start_run()
    queue.push("steering", "read this")
    queue.push("steering", "never reached")
    queue.take_steering()

    queue.finish_run(None)

    assert queue.get("input-1").status == "done"
    assert (queue.get("input-2").status, queue.get("input-2").reason) == (
        "unanswered",
        "run_ended",
    )


def test_a_failed_run_says_why_a_message_was_closed() -> None:
    queue, _ = make_queue()
    queue.start_run()
    queue.push("follow_up", "one more thing")

    queue.finish_run("max_steps")

    item = queue.get("input-1")
    assert (item.status, item.reason) == ("unanswered", "max_steps")
