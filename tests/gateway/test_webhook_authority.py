"""Signed TCP ingress must not acknowledge an uncommitted input."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import subprocess
import sys


def test_signed_webhook_storage_failure_is_retryable(tmp_path):
    result = subprocess.run([sys.executable, __file__],
        env=dict(os.environ, HERMES_HOME=str(tmp_path)), capture_output=True, text=True, timeout=90, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    print((tmp_path / 'webhook-receipt.json').read_text())


async def probe(peer):
    import aiohttp
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.webhook import WebhookAdapter
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from tests.fixtures.storage_holder import raw_holder
    from tests.waiting import async_wait_until

    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='webhook-test')
    adapter = WebhookAdapter(PlatformConfig(enabled=True, extra={
        'host': '127.0.0.1', 'port': 0, 'secret': 'owned-hook-secret',
        'routes': {'fixture': {'prompt': '{text}'}}}))
    adapter.gateway_runner = runner
    runner.adapters[Platform.WEBHOOK] = adapter
    runner._wire_adapter_handlers(adapter)
    assert await adapter.connect()
    port = next(iter(adapter._runner.sites))._server.sockets[0].getsockname()[1]
    url = f'http://127.0.0.1:{port}/webhooks/fixture'
    body = json.dumps({'text': 'BLOCK_FIFO'}).encode()
    headers = {'X-GitHub-Delivery': 'stable-provider-id', 'X-GitHub-Event': 'push',
        'X-Hub-Signature-256': 'sha256=' + hmac.new(b'owned-hook-secret', body, hashlib.sha256).hexdigest()}
    def rows():
        return [row for sid in authority.sessions for row in
                authority.persistence.admissions.list(session_id=sid, pending_only=False)]
    try:
        async with aiohttp.ClientSession() as client:
            denied = await client.post(url, data=body, headers={**headers, 'X-Hub-Signature-256': 'sha256=bad'})
            assert denied.status == 404 and not rows()
            raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute("CREATE TRIGGER fail_ingress BEFORE INSERT ON session_admissions BEGIN SELECT RAISE(ABORT, 'owned storage failure'); END"))
            failed = await client.post(url, data=body, headers=headers)
            assert failed.status == 503, (failed.status, await failed.text())
            assert not rows() and not peer.requests
            raw_holder(authority.persistence)._execute_write(lambda conn: conn.execute('DROP TRIGGER fail_ingress'))
            accepted = await client.post(url, data=body, headers=headers)
            assert accepted.status == 202, (accepted.status, await accepted.text())
            assert len(rows()) == 1 and rows()[0].request_id == 'sha256:' + hashlib.sha256(body).hexdigest()
            # 60 s, not 10 s: a first turn in a fresh process pays several
            # cold imports (openai, nemo_relay, …) that take seconds each on
            # a slow filesystem; the gate still fails when no turn starts.
            assert await asyncio.to_thread(peer.blocked.wait, 60)
            duplicate = await client.post(url, data=body, headers=headers)
            assert duplicate.status in (200, 202), await duplicate.text()
            assert len(rows()) == 1
            peer.release.set()
            await async_wait_until(lambda: rows()[0].status == 'terminal', timeout=25,
                                   what='the webhook admission to settle')
            # Lose the process-local optimization: durable identity still suppresses replay.
            adapter._seen_deliveries.clear()
            duplicate = await client.post(url, data=body, headers=headers)
            assert duplicate.status in (200, 202), await duplicate.text()
            assert len(rows()) == 1 and len(peer.requests) == 1
            # The delivery id header is unsigned: the same signed body under a fresh id is the same delivery.
            relabelled = await client.post(url, data=body, headers={**headers, 'X-GitHub-Delivery': 'fresh-id'})
            assert relabelled.status in (200, 202), await relabelled.text()
            assert len(rows()) == 1 and len(peer.requests) == 1
            await async_wait_until(lambda: not adapter._background_tasks, timeout=5,
                                   what='the webhook background tasks to finish')
            assert authority.persistence.sessions.get(rows()[0].target_session_id).ended_at is not None
            Path(os.environ['HERMES_HOME'], 'webhook-receipt.json').write_text(json.dumps({
                'failed_status': failed.status, 'retry_status': accepted.status,
                'admissions': len(rows()), 'inferences': len(peer.requests), 'signature_denied': denied.status}))
    finally:
        peer.release.set()
        await adapter.disconnect()


def main():
    from http.server import ThreadingHTTPServer
    import threading
    # Warm the lazy OpenAI import here: the webhook turn builds its client
    # in a worker thread, and a cold `import openai` (~1k modules) on a slow
    # filesystem can exceed the probe's 10s model gate below. The import is
    # incidental to what this test proves (retryable storage failure).
    import openai

    _ = openai.OpenAI  # touch the client class so the turn worker finds it imported
    # The repo root goes on sys.path BEFORE any hermes import: this probe runs as
    # __main__ under whatever interpreter launched it, and an editable install of a
    # different checkout would otherwise bind `tools` (and everything it imports) to
    # that checkout. The sync's turn start imports NO_REPLY_MARKER from
    # tools.bot_mode_probe, which an older checkout's copy lacks — every turn then
    # dies with ImportError before any model call, and the retryable-storage probe
    # times out waiting for the peer.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.path.insert(1, str(Path(__file__).parent / 'fixtures'))
    # Same for the system-prompt env probe: its worker spawns several python
    # subprocesses on first use (up to its 10 s wait), which on a slow
    # filesystem would eat the probe's 10 s model gate below. Warm it here,
    # outside the timed window.
    from tools.env_probe import get_environment_probe_line

    get_environment_probe_line()
    from shared_authority_peer import ModelPeer
    peer = ThreadingHTTPServer(('127.0.0.1', 0), ModelPeer)
    peer.requests, peer.metadata_requests = [], []
    peer.blocked, peer.release = threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=url)
    Path(os.environ['HERMES_HOME'], 'config.yaml').write_text(
        f'model:\n  default: local-wire-stub\n  provider: custom\n  base_url: {url}\n'
        'streaming:\n  enabled: false\nauxiliary:\n  title_generation:\n    enabled: false\n')
    try:
        asyncio.run(probe(peer))
    finally:
        peer.shutdown()
        peer.server_close()


if __name__ == '__main__':
    import traceback
    status = 0
    try:
        main()
    except BaseException:
        traceback.print_exc()
        status = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
