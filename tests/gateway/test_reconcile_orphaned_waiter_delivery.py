"""A turn in flight when a platform reconcile restarts its adapter still gets its reply out, once,
on the replacement adapter.

``hermes config set`` makes the profile watcher restart the platform (``_retire_primary_platform``).
With the default ``agent.restart_drain_timeout`` of 0 the retire does not wait: it cancels the old
adapter's background tasks, among them the task awaiting the turn's native delivery waiter
(``admit_message``). The shielded turn ran on in the drain, logged "response ready", and handed its
reply to that orphaned waiter: nothing sent it and nothing was logged. The drain now owns the
delivery whenever that waiter's task is cancelled, and resolves the adapter at send time.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.session_contract import SessionActor, SessionRef, Submission
from tests.waiting import async_wait_until

OLD, NEW = SimpleNamespace(name='old adapter'), SimpleNamespace(name='new adapter')


async def _authority_with_adapters(tmp_path, monkeypatch, answer):
    from gateway import session_ingress
    from tests.gateway.test_prompt_attachments import _authority as _store_authority
    authority = await _store_authority(tmp_path, monkeypatch, answer)
    current = [OLD]  # the platform registry: a reconcile swaps the adapter in place
    authority.runner._adapter_for_source = lambda source: current[0]
    sent = []

    async def deliver(adapter, event, session_key, response):
        sent.append((adapter.name, response))
        return True
    monkeypatch.setattr(session_ingress, 'deliver_response', deliver)
    # Hold the drain until the adapter task registered its waiter: the turn is claimed as a waited one.
    gate = {'open': False}
    schedule = authority._schedule
    authority._schedule = lambda ref: schedule(ref) if gate['open'] else None

    def open_drain():
        gate['open'] = True
        authority._schedule(SessionRef('p', 's'))
    return authority, current, sent, open_drain


def _start_adapter_task(authority, message_id='m1', text='hi'):
    """The receiving adapter's ``_process_message_background``: it awaits ``admit_message`` for the reply."""
    from gateway import session_ingress
    actor = SessionActor('human', 'p', frozenset({'session:submit'}), 't')

    async def admit_native(event):
        return await authority.submit(actor, Submission(message_id, SessionRef('p', 's'), {'text': text}, 'queue'))
    authority.admit_native = admit_native
    source = SessionSource(platform=Platform.DISCORD, chat_id='thread')
    return asyncio.create_task(session_ingress.admit_message(authority, MessageEvent(text=text, source=source)))


async def _reconcile_swaps_adapter(current, adapter_task, replacement=NEW):
    """What the reconcile does to the turn: a new adapter in the registry, the old one's tasks cancelled."""
    current[0] = replacement
    adapter_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await adapter_task


async def _settled(authority):
    """The drain and any delivery it handed to a tracked task have finished."""
    async def idle():
        live = authority.sessions['s']
        tasks = [t for t in (live.task, *getattr(authority, '_mutation_tasks', ())) if t is not None]
        await asyncio.gather(*tasks, return_exceptions=True)
        return all(t.done() for t in tasks) and not getattr(authority, '_mutation_tasks', None)
    await async_wait_until(idle, timeout=10, what='the drain and its deliveries to finish')


@pytest.mark.asyncio
@pytest.mark.parametrize('cancelled', ['queued', 'mid_turn', 'settling', 'handed_over'])
async def test_reply_goes_out_on_the_new_adapter_when_a_reconcile_cancels_its_waiter(
        tmp_path, monkeypatch, cancelled):
    from gateway import session_settlement_recovery as recovery
    started, release, claimed_waited = asyncio.Event(), asyncio.Event(), []

    async def answer(event):
        claimed_waited.append(event._adapter_drains_after)
        started.set()
        await release.wait()
        return 'model reply'
    authority, current, sent, open_drain = await _authority_with_adapters(tmp_path, monkeypatch, answer)
    adapter_task = _start_adapter_task(authority)
    await async_wait_until(lambda: authority.native_waiters, timeout=10, what='the delivery waiter')

    if cancelled == 'queued':
        await _reconcile_swaps_adapter(current, adapter_task)
        release.set()
        open_drain()
    elif cancelled == 'mid_turn':
        open_drain()
        await asyncio.wait_for(started.wait(), 10)
        await _reconcile_swaps_adapter(current, adapter_task)
        release.set()
    elif cancelled == 'settling':
        settling, settle_gate = asyncio.Event(), asyncio.Event()
        settle = recovery.settle_with_retry

        async def held_settle(*args, **kwargs):
            settling.set()
            await settle_gate.wait()
            return await settle(*args, **kwargs)
        monkeypatch.setattr(recovery, 'settle_with_retry', held_settle)
        release.set()
        open_drain()
        await asyncio.wait_for(settling.wait(), 10)
        await _reconcile_swaps_adapter(current, adapter_task)
        settle_gate.set()
    else:  # handed_over: the waiter got the reply; its task is cancelled before it resumes to send it
        resolve = authority._resolve_settled_waiter

        async def resolve_then_reconcile(admission_id, response):
            await resolve(admission_id, response)
            current[0] = NEW
            adapter_task.cancel()
        authority._resolve_settled_waiter = resolve_then_reconcile
        release.set()
        open_drain()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(adapter_task, 10)

    await _settled(authority)
    assert sent == [('new adapter', 'model reply')], f'reply delivered {len(sent)} time(s): {sent}'
    assert claimed_waited == [cancelled != 'queued'], 'the turn was not claimed the way this case needs'
    assert not authority.native_waiters and not authority.pending_deliveries
    assert not getattr(authority, 'orphaned_waiters', None)


@pytest.mark.asyncio
async def test_each_reply_follows_the_adapter_that_received_its_message_across_two_reconciles(
        tmp_path, monkeypatch):
    """The production sequence (Neo, Dec 1 2026): turn A runs (received on adapter 1); a reconcile swaps
    in adapter 2, which receives follow-up B, queued behind A; a second reconcile swaps in adapter 3,
    which receives C. A's and B's replies were lost (00:18:36, and the 00:18:59 "outlier", which was B,
    not a stale session reference), C's went out (00:19:33); likewise 02:36:24 lost, 02:39:29 sent. Loss
    followed the receiving adapter, not the session: all three now go out on adapter 3."""
    release_a, started_a = asyncio.Event(), asyncio.Event()

    async def answer(event):
        if event.text == 'A':
            started_a.set()
            await release_a.wait()
        return f'reply {event.text}'
    authority, current, sent, open_drain = await _authority_with_adapters(tmp_path, monkeypatch, answer)
    adapters = [SimpleNamespace(name=f'adapter {n}') for n in (1, 2, 3)]
    current[0] = adapters[0]

    async def receive(message_id, text):
        waiting = len(authority.native_waiters)
        task = _start_adapter_task(authority, message_id, text)
        await async_wait_until(lambda: len(authority.native_waiters) > waiting, timeout=10, what=f'{text} waiter')
        return task
    task_a = await receive('m1', 'A')
    open_drain()
    await asyncio.wait_for(started_a.wait(), 10)
    await _reconcile_swaps_adapter(current, task_a, adapters[1])  # reconcile 1 retires adapter 1
    task_b = await receive('m2', 'B')  # queued behind A
    await _reconcile_swaps_adapter(current, task_b, adapters[2])  # reconcile 2 retires adapter 2
    task_c = await receive('m3', 'C')  # adapter 3 stays live: its own task sends C's reply
    release_a.set()

    assert await asyncio.wait_for(task_c, 10) == 'reply C'
    await _settled(authority)
    assert sent == [('adapter 3', 'reply A'), ('adapter 3', 'reply B')], f'drain deliveries: {sent}'
    assert not authority.native_waiters and not authority.pending_deliveries


@pytest.mark.asyncio
async def test_a_cancelled_waiter_whose_turn_has_no_reply_sends_nothing(tmp_path, monkeypatch):
    """``/stop`` and ``/new`` cancel the adapter task too: their turn settles with no reply."""
    started, release = asyncio.Event(), asyncio.Event()

    async def answer(event):
        started.set()
        await release.wait()  # no reply
    authority, current, sent, open_drain = await _authority_with_adapters(tmp_path, monkeypatch, answer)
    adapter_task = _start_adapter_task(authority)
    await async_wait_until(lambda: authority.native_waiters, timeout=10, what='the delivery waiter')
    open_drain()
    await asyncio.wait_for(started.wait(), 10)
    await _reconcile_swaps_adapter(current, adapter_task)
    release.set()
    await _settled(authority)
    assert sent == []
    assert not getattr(authority, 'orphaned_waiters', None)


class _Adapter(BasePlatformAdapter):
    """A fake transport; ``retire_mid_send`` makes its first send race a reconcile that replaces it."""

    async def connect(self, **kwargs):
        return True

    async def disconnect(self):
        self._running = False

    async def get_chat_info(self, chat_id):
        return {'name': 'fixture', 'type': 'thread'}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        if self.retire_mid_send is not None:
            self.registry[0] = self.retire_mid_send  # the reconcile publishes the replacement ...
            await self.disconnect()  # ... and closes this one under the in-flight send
            return SendResult(success=False, error=self.refusal)
        self.sent.append(content)
        return SendResult(success=True, message_id='m')

    def _send_retry_is_final(self, result):
        return True  # a closed client's refusal: no backoff in the test


def _adapter(registry, *, retire_mid_send=None, refusal='send_path_degraded'):
    adapter = _Adapter(PlatformConfig(enabled=True), Platform.DISCORD)
    adapter._running, adapter.sent, adapter.registry = True, [], registry
    adapter.retire_mid_send, adapter.refusal = retire_mid_send, refusal
    adapter.gateway_runner = SimpleNamespace(_delivery_adapter_for=lambda source: registry[0])
    adapter._record_delivery_obligation = _no_obligation
    return adapter


async def _no_obligation(*args, **kwargs):
    return None


@pytest.mark.asyncio
async def test_reconcile_mid_turn_reply_reaches_the_chat_through_the_new_adapter(tmp_path, monkeypatch):
    """The same over the real pieces: the old adapter's ``_process_message_background`` awaiting the
    turn, the watcher's ``_retire_primary_platform`` (no drain wait, ``cancel_background_tasks``,
    disconnect), and the drain's ``deliver_response`` -> ``send_final_ledgered`` on the replacement."""
    from unittest.mock import AsyncMock
    from gateway import session_ingress
    from gateway.run_adapters import GatewayAdapterLifecycleMixin
    from gateway.run_platform_reconcile import GatewayPlatformReconcileMixin
    from gateway.session_authority import LiveSession
    from tests.gateway.test_prompt_attachments import _authority as _store_authority
    session_key = 'agent:main:discord:thread:t:t'

    class Runner(GatewayPlatformReconcileMixin, GatewayAdapterLifecycleMixin):
        """The gateway's one-platform registry and the reconcile's retire path over it."""

        def __init__(self):
            self.adapters, self._failed_platforms, self._running = {}, {}, True

        def _snapshot_running_agents(self):
            return {session_key: object()}  # the turn the reconcile "waits" for

        def _get_cached_session_source(self, key):
            return None

        def _update_platform_runtime_status(self, *args, **kwargs):
            pass

        def _delivery_adapter_for(self, source):
            return self.adapters.get(Platform.DISCORD)
        _adapter_for_source = _delivery_adapter_for

    started, release = asyncio.Event(), asyncio.Event()

    async def answer(event):
        started.set()
        await release.wait()
        return 'model reply'
    authority = await _store_authority(tmp_path, monkeypatch, answer)
    source = SessionSource(platform=Platform.DISCORD, chat_id='thread')
    authority.sessions['s'] = LiveSession(source, 's')
    runner = Runner()
    authority.runner._adapter_for_source = runner._adapter_for_source
    registry = [None]
    old, new = _adapter(registry), _adapter(registry)
    for adapter in (old, new):
        adapter.gateway_runner = runner
        adapter._start_typing_refresh = lambda *args: None
        adapter._stop_typing_refresh = AsyncMock()
        adapter._run_processing_hook = AsyncMock()
    runner.adapters[Platform.DISCORD] = old
    actor = SessionActor('human', 'p', frozenset({'session:submit'}), 't')

    async def admit_native(event):
        return await authority.submit(actor, Submission('m1', SessionRef('p', 's'), {'text': 'hi'}, 'queue'))
    authority.admit_native = admit_native
    gate, schedule = {'open': False}, authority._schedule
    authority._schedule = lambda ref: schedule(ref) if gate['open'] else None
    old._message_handler = lambda event: session_ingress.admit_message(authority, event)
    old._start_session_processing(MessageEvent(text='hi', source=source), session_key)
    await async_wait_until(lambda: authority.native_waiters, timeout=10, what='the delivery waiter')
    gate['open'] = True
    authority._schedule(SessionRef('p', 's'))
    await asyncio.wait_for(started.wait(), 10)

    await runner._retire_primary_platform(Platform.DISCORD)  # restart=['discord']: down ...
    runner.adapters[Platform.DISCORD] = new  # ... and back up (_hot_start_primary_platforms)
    release.set()
    await _settled(authority)

    assert new.sent == ['model reply'] and old.sent == []
    assert not old._background_tasks and not old.is_connected


@pytest.mark.asyncio
async def test_final_send_retried_once_on_the_replacement_when_its_adapter_is_retired_mid_send(caplog):
    """Unledgered (``delivery_ledger: false``, ephemeral and slash replies): nothing else resends it. A
    ledgered final is marked failed and the reconnect sweep resends it (test_delivery_ledger_producer)."""
    registry = [None]
    new = _adapter(registry)
    old = _adapter(registry, retire_mid_send=new)
    registry[0] = old
    event = MessageEvent(text='hi', source=SessionSource(platform=Platform.DISCORD, chat_id='thread'))

    with caplog.at_level(logging.WARNING, logger='gateway.platforms.base'):
        result, sender = await old.send_final_ledgered(event, 'session', 'model reply', {}, reply_to=None)

    assert result.success and sender is new and new.sent == ['model reply'] and old.sent == []
    assert any('retrying once on the current one' in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_a_timed_out_final_is_not_resent_on_the_replacement():
    """The request may have landed: a second copy is the ledger's call (duplicate marker), not ours."""
    registry = [None]
    new = _adapter(registry)
    old = _adapter(registry, retire_mid_send=new, refusal='Timed out')
    registry[0] = old
    event = MessageEvent(text='hi', source=SessionSource(platform=Platform.DISCORD, chat_id='thread'))

    result, sender = await old.send_final_ledgered(event, 'session', 'model reply', {}, reply_to=None)

    assert not result.success and sender is old and new.sent == []
