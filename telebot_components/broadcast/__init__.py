import asyncio
import datetime
import functools
import json
import logging
import random
import time
from dataclasses import dataclass
from functools import partial
from typing import Any, Awaitable, Callable, Generic, Optional, TypeVar

from telebot import AsyncTeleBot
from telebot import api as telegram_api
from telebot import types as tg
from telebot.graceful_shutdown import PreventShutdown

from telebot_components.broadcast.message_senders import (
    AbstractMessageSender,
    CustomMessageSenderContextT,
    DeleteLastBroadcastSender,
    MessageSenderContext,
)
from telebot_components.broadcast.subscriber import Subscriber
from telebot_components.redis_utils.interface import RedisInterface
from telebot_components.stores.generic import KeyDictStore, KeyListStore, KeySetStore, KeyValueStore
from telebot_components.utils import AsyncFunctionT

prevent_shutdown_on_consuming_queue = PreventShutdown("consuming broadcast queue")
prevent_shutdown_on_broadcasting = PreventShutdown("broadcasting")


def log_fatal_error(function: AsyncFunctionT) -> AsyncFunctionT:
    @functools.wraps(function)
    async def decorated(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except Exception:
            logging.exception(f"Fatal error in {function.__qualname__}, exiting it")

    return decorated  # type: ignore


@dataclass(frozen=True)
class QueuedBroadcast(Generic[CustomMessageSenderContextT]):
    sender: AbstractMessageSender[CustomMessageSenderContextT]
    topic: str
    start_time: float

    def dump(self) -> str:
        return json.dumps(
            {
                "sender": self.sender.dump(),
                "topic": self.topic,
                "start_time": self.start_time,
            }
        )

    @classmethod
    def load(cls, dump: str) -> "QueuedBroadcast[CustomMessageSenderContextT]":
        raw = json.loads(dump)
        return QueuedBroadcast(
            sender=AbstractMessageSender.load(raw["sender"]),
            topic=raw["topic"],
            start_time=raw["start_time"],
        )


TopicActionResultT = TypeVar("TopicActionResultT")
OnBroadcastEndCallback = Callable[[QueuedBroadcast], Awaitable[Any]]
OnBroadcastStartCallback = Callable[[QueuedBroadcast, list[Subscriber]], Awaitable[Any]]


@dataclass(frozen=True)
class MessageBroadcastingConfig:
    batch_size: int = 200  # each batch should take around 10-20 sec to complete
    messages_per_second_limit: int = 20  # telegram rate limit is around 30 msg/sec, but we play safe
    message_send_retries: int = 10

    constant_backoff_sec: float | None = 1.0
    random_exp_backoff_mult_base_sec: tuple[float, float] | None = None
    from_header_backoff: bool = True


class BroadcastHandler(Generic[CustomMessageSenderContextT]):
    def __init__(
        self,
        redis: RedisInterface,
        bot_prefix: str,
        topic_priority_key: Callable[[str], float] = lambda _: random.random(),
        broadcasting_config: MessageBroadcastingConfig = MessageBroadcastingConfig(),
        sender_custom_context: CustomMessageSenderContextT | None = None,
        deletable_broadcasts: bool = False,
        save_errors: bool = False,
    ):
        self.topic_priority_key = topic_priority_key
        self.is_broadcasting = False
        self.next_broadcast_queue_processing_time = 0.0
        self.subscribers_by_topic_store = KeyDictStore[Subscriber](
            name="subscribers-by-topic",
            prefix=bot_prefix,
            redis=redis,
            expiration_time=None,
        )
        self.current_broadcast_by_topic_store = KeyValueStore[QueuedBroadcast[CustomMessageSenderContextT]](
            name="current-message-sender-by-topic",
            prefix=bot_prefix,
            redis=redis,
            expiration_time=None,
            dumper=lambda qb: qb.dump(),
            loader=QueuedBroadcast.load,
        )
        self.current_pending_subscribers_by_topic_store = KeySetStore[Subscriber](
            name="current-pending-subscribers-by-topic",
            prefix=bot_prefix,
            redis=redis,
            expiration_time=None,
        )
        self.broadcast_queue_store = KeySetStore[QueuedBroadcast[CustomMessageSenderContextT]](
            name="queued-broadcasts",
            prefix=bot_prefix,
            redis=redis,
            expiration_time=None,
            dumper=lambda qb: qb.dump(),
            loader=QueuedBroadcast.load,
        )

        self.deletable_broadcasts = deletable_broadcasts
        self.last_sent_msgs_store = KeyValueStore[list[int]](
            name="last-sent-msgs",
            prefix=bot_prefix,
            redis=redis,
            expiration_time=datetime.timedelta(days=3),
        )

        self._save_errors = save_errors
        self.subscriber_error_store = KeyListStore[str](
            name="broadcast-errors",
            prefix=bot_prefix,
            redis=redis,
            expiration_time=None,
        )

        self.logger = logging.getLogger(__name__ + f"[{bot_prefix}]")
        self._broadcasting_config = broadcasting_config
        self._sender_custom_ctx = sender_custom_context

    async def topics(self) -> list[str]:
        """At least one person should be subscribed to the topic"""
        return await self.subscribers_by_topic_store.list_keys()

    async def currently_broadcasting_topics(self) -> list[str]:
        """Topics we're broadcasting on at the moment"""
        return await self.current_broadcast_by_topic_store.list_keys()

    async def subscribe_to_topic(self, topic: str, user: tg.User) -> bool:
        return await self.subscribers_by_topic_store.set_subkey(
            key=topic,
            subkey=user.id,
            value=Subscriber(
                user_id=user.id,
                username=user.username,
                full_name=user.full_name,
                subscribed_at=time.time(),
            ),
        )

    async def _map_topics(self, func: Callable[[str], Awaitable[TopicActionResultT]]) -> dict[str, TopicActionResultT]:
        results: dict[str, TopicActionResultT] = dict()
        for topic in await self.topics():
            results[topic] = await func(topic)
        return results

    async def subscribe_to_all_topics(self, user: tg.User) -> bool:
        subscribe_results = await self._map_topics(partial(self.subscribe_to_topic, user=user))
        return all(subscribe_results.values())

    async def unsubscribe_from_topic(self, topic: str, user: tg.User) -> bool:
        return await self.subscribers_by_topic_store.remove_subkey(key=topic, subkey=user.id)

    async def unsubscribe_from_all_topics(self, user: tg.User) -> bool:
        unsubscribe_results = await self._map_topics(partial(self.unsubscribe_from_topic, user=user))
        return all(unsubscribe_results.values())

    async def topic_subscribers(self, topic: str) -> list[Subscriber]:
        return await self.subscribers_by_topic_store.list_values(topic)

    async def count_subscribers(self, topic: str) -> int:
        return await self.subscribers_by_topic_store.count_values(topic)

    async def all_subscribers(self) -> dict[str, list[Subscriber]]:
        return await self._map_topics(self.topic_subscribers)

    CONST_KEY = "const"

    async def new_broadcast(
        self,
        topic: str,
        sender: AbstractMessageSender[CustomMessageSenderContextT],
        schedule_at: Optional[float] = None,
    ) -> bool:
        new_qb = QueuedBroadcast(sender=sender, topic=topic, start_time=schedule_at or time.time())
        if await self.broadcast_queue_store.add(self.CONST_KEY, new_qb):
            self.next_broadcast_queue_processing_time = min(
                self.next_broadcast_queue_processing_time, new_qb.start_time
            )
            return True
        else:
            return False

    async def delete_last_broadcast(self, topic: str) -> bool:
        if not self.deletable_broadcasts:
            raise RuntimeError(f"Can't delete last broadcast because {self.deletable_broadcasts=}")
        return await self.new_broadcast(topic=topic, sender=DeleteLastBroadcastSender(), schedule_at=None)

    async def background_job(
        self,
        bot: AsyncTeleBot,
        on_broadcast_start: Optional[OnBroadcastStartCallback] = None,
        on_broadcast_end: Optional[OnBroadcastEndCallback] = None,
    ):
        await asyncio.gather(
            self._consume_broadcasts_queue(on_broadcast_start),
            self._send_current_broadcasts(bot, on_broadcast_end),
        )

    @prevent_shutdown_on_consuming_queue
    @log_fatal_error
    async def _consume_broadcasts_queue(self, on_broadcast_start: OnBroadcastStartCallback | None = None):
        while True:
            if time.time() < self.next_broadcast_queue_processing_time:
                async with prevent_shutdown_on_consuming_queue.allow_shutdown():
                    await asyncio.sleep(5)
                continue

            self.logger.info("Processing broadcast queue")
            broadcast_queue = await self.broadcast_queue_store.pop_multiple(
                self.CONST_KEY,
                count=50000,  # NOTE: works only if real queue is shorter than this
            )
            broadcast_queue.sort(key=lambda qb: qb.start_time)
            self.logger.info(f"Found a total of {len(broadcast_queue)} queued broadcasts")
            new_broadcast_queue: list[QueuedBroadcast] = []
            for qb in broadcast_queue:
                if (
                    qb.start_time > time.time()
                    or (await self.current_broadcast_by_topic_store.load(qb.topic)) is not None
                ):
                    self.logger.debug(
                        f"Not starting {qb}, either it's too early "
                        + "or waiting for previous broadcast on the same topic"
                    )
                    new_broadcast_queue.append(qb)
                    continue

                self.is_broadcasting = True
                subscribers = await self.topic_subscribers(qb.topic)
                self.logger.info(
                    f"Starting broadcast on topic {qb.topic} to {len(subscribers)} subscribers with sender {qb.sender}; "
                    + f"was scheduled {time.time() - qb.start_time:3f} sec ago"
                )
                await self.current_pending_subscribers_by_topic_store.add_multiple(qb.topic, subscribers)
                await self.current_broadcast_by_topic_store.save(qb.topic, qb)
                if on_broadcast_start is not None:
                    try:
                        await on_broadcast_start(qb, subscribers)
                    except Exception:
                        self.logger.exception("Unexpected error in on_broadcast_start callback, ignoring")

            self.logger.info(
                f"Of {len(broadcast_queue)} broadcast(s) found in queue, "
                f"{len(broadcast_queue) - len(new_broadcast_queue)} started broadcasting, "
                + f"{len(new_broadcast_queue)} is/are put back in the queue"
            )
            if new_broadcast_queue:
                await self.broadcast_queue_store.add_multiple(self.CONST_KEY, new_broadcast_queue)
                self.next_broadcast_queue_processing_time = max(
                    min([qb.start_time for qb in broadcast_queue]),
                    time.time() + 10,
                )
            else:
                self.next_broadcast_queue_processing_time = time.time() + 300

            self.logger.info(
                "The next broadcast queue processing scheduled "
                + f"in {self.next_broadcast_queue_processing_time - time.time():.2f} sec"
            )

    @prevent_shutdown_on_broadcasting
    @log_fatal_error
    async def _send_current_broadcasts(
        self, bot: AsyncTeleBot, on_broadcast_end: Optional[OnBroadcastEndCallback] = None
    ):
        self.is_broadcasting = bool(await self.currently_broadcasting_topics())
        self.logger.info(f"Starting broadcasting loop, currently is broadcasting: {self.is_broadcasting}")
        while True:
            async with prevent_shutdown_on_broadcasting.allow_shutdown():
                await asyncio.sleep(1.0)
            if not self.is_broadcasting:
                continue

            topics_to_send = await self.currently_broadcasting_topics()
            # sorting in decreasing priority order (top priority = first)
            topics_to_send.sort(key=self.topic_priority_key, reverse=True)
            self.logger.info(f"Broadcasting messages to subscribers; topic priority: {topics_to_send}")

            self.logger.info(f"Loading subscriber batch to send (target size {self._broadcasting_config.batch_size})")
            batch: list[tuple[QueuedBroadcast[CustomMessageSenderContextT], Subscriber]] = []
            for topic in topics_to_send:
                batch_from_topic = self._broadcasting_config.batch_size - len(batch)
                if batch_from_topic <= 0:
                    break
                subscribers = await self.current_pending_subscribers_by_topic_store.pop_multiple(
                    topic, count=batch_from_topic
                )
                broadcast = await self.current_broadcast_by_topic_store.load(topic)
                if not subscribers or broadcast is None:
                    await self.current_broadcast_by_topic_store.drop(topic)
                    await self.current_pending_subscribers_by_topic_store.drop(topic)
                    if broadcast is not None:
                        self.logger.info(f"Broadcast completed: {broadcast}")
                        if on_broadcast_end is not None:
                            try:
                                await on_broadcast_end(broadcast)
                            except Exception:
                                self.logger.exception("Unexpected error in on_broadcast_end callback, ignoring")
                    continue
                self.logger.info(f"{len(subscribers)} subscribers from topic {topic} with sender {broadcast}")
                batch.extend([(broadcast, subscriber) for subscriber in subscribers])

            if not batch:
                self.logger.info("No subscribers to send to, seems like the broadcast is done!")
                self.is_broadcasting = False
                continue

            self.logger.info(f"Sending a batch of {len(batch)} messages...")
            start_time = time.time()

            async def _send_broadcasted_message(
                broadcast: QueuedBroadcast[CustomMessageSenderContextT],
                subscriber: Subscriber,
                predelay: float,
            ) -> str | None:
                await asyncio.sleep(predelay)
                for i_retry in range(self._broadcasting_config.message_send_retries):
                    try:
                        if self.deletable_broadcasts:
                            previously_sent_message_ids = await self.last_sent_msgs_store.load(subscriber["user_id"])
                        else:
                            previously_sent_message_ids = None

                        result = await broadcast.sender.send(
                            MessageSenderContext[CustomMessageSenderContextT](
                                bot,
                                subscriber,
                                previosly_sent_message_ids=previously_sent_message_ids,
                                custom=self._sender_custom_ctx,
                            )
                        )

                        if self.deletable_broadcasts and result is not None and result.sent_message_ids is not None:
                            await self.last_sent_msgs_store.save(subscriber["user_id"], result.sent_message_ids)

                        if result is not None:
                            return None if result.success else "Message sender failed"
                        else:
                            return None

                    except telegram_api.ApiHTTPException as exc:
                        if exc.response.status == 429:
                            self.logger.info(f"Rate limiting error received from Telegram: {exc!r}")
                            if self._broadcasting_config.constant_backoff_sec is not None:
                                await asyncio.sleep(self._broadcasting_config.constant_backoff_sec)
                            if self._broadcasting_config.random_exp_backoff_mult_base_sec is not None:
                                mult, base = self._broadcasting_config.random_exp_backoff_mult_base_sec
                                await asyncio.sleep(random.random() * mult * base**i_retry)
                            if (
                                self._broadcasting_config.from_header_backoff
                                and exc.error_parameters is not None
                                and exc.error_parameters.retry_after is not None
                            ):
                                await asyncio.sleep(exc.error_parameters.retry_after)
                        else:
                            self.logger.info(f"HTTP error received from Telegram: {exc!r}")
                            return f"Telegram API error: {exc!r}"
                    except Exception as e:
                        self.logger.exception(f"Unexpected error sending message to {subscriber = }")
                        return f"Unexpected error: {e!r}"
                self.logger.error("All retry attempts exhausted :(")
                return f"Did not succeed after {self._broadcasting_config.message_send_retries} attempts"

            coroutines = [
                _send_broadcasted_message(
                    broadcast,
                    subscriber,
                    predelay=float(message_idx) / self._broadcasting_config.messages_per_second_limit,
                )
                for message_idx, (broadcast, subscriber) in enumerate(batch)
            ]
            error_messages = await asyncio.gather(*coroutines)

            self.logger.info(
                f"Batch sent: {sum(msg is None for msg in error_messages)} / {len(batch)} messages are successful; "
                + f"took {time.time() - start_time:.3f} sec"
            )

            if self._save_errors:
                for (broadcast, subscriber), error_message in zip(batch, error_messages):
                    if error_message is not None:
                        try:
                            await self.subscriber_error_store.push(subscriber["user_id"], error_message)
                        except Exception as e:
                            self.logger.exception(f"Unexpected error saving subscriber errors: {e!r}")
