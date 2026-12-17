import type { BaileysEventMap } from 'baileys';
import { z } from 'zod';
import { ParentAuth } from './auth.js';
import { notifyText, socketIdentity } from './input.js';
import type { Identity } from './input.js';
import { Peer } from './peer.js';
import { assertNever } from './protocol.js';
import type { AuthFailure, BridgeFault, ChildPayload, CloseReason, ParentFrame } from './protocol.js';
import { Sends } from './sends.js';
import type { Transport, TransportFactory } from './transport.js';
import { diagnostic } from './diagnostics.js';
import type { DropReason } from './diagnostics.js';
import { MediaTransport } from './media_transport.js';

const disconnectError = z.object({ output: z.object({ statusCode: z.number().int() }) });
const reconnectMs = [1000, 2000, 4000, 8000, 16000] as const;
const healthyMs = 60_000;
const defaultJitter = (ms: number): number => ms * (0.5 + Math.random() * 0.5);
export type RuntimeHost = {
  readonly factory: TransportFactory;
  readonly write: (line: string) => void;
  readonly exit: () => void;
  readonly jitter?: (ms: number) => number;
};
/** A transient close yields to a write whose outcome is unknown; revocation, shutdown and lease expiry stand. */
function yieldsToWrite(reason: CloseReason): boolean {
  switch (reason) {
    case 'auth_read_unavailable': case 'transport_failed': return true;
    case 'logged_out': case 'replaced': case 'forbidden': case 'auth_store_failed': case 'lease_expired': case 'shutdown': return false;
    default: return assertNever(reason);
  }
}
export class Runtime {
  private peer: Peer | undefined;
  private auth: ParentAuth | undefined;
  private socket: Transport | undefined;
  private identity: Identity | null = null;
  private known: Identity | null = null;
  private connected = false;
  private stopped = false;
  private readonly closing = new WeakSet<Transport>();
  private retries = 0;
  private detach: (() => void) | undefined;
  private lease: ReturnType<typeof setTimeout> | undefined;
  private reconnect: ReturnType<typeof setTimeout> | undefined;
  private healthy: ReturnType<typeof setTimeout> | undefined;
  private pairTimer: ReturnType<typeof setTimeout> | undefined;
  private readonly sends: Sends;
  private readonly media: MediaTransport;
  private pairDeadline = 0;
  constructor(private readonly host: RuntimeHost) {
    this.media = new MediaTransport({ emit: payload => this.emit(payload),
      current: () => this.connected ? this.socket : undefined, barrier: async () => { await this.auth?.barrier(); } });
    this.sends = new Sends({ emit: payload => { if (payload.type === 'send_result') diagnostic(this.peer, { type: 'diagnostic', stage: 'send', event: 'finished', outcome: payload.outcome }); this.emit(payload); },
      barrier: async () => { await this.auth?.barrier(); },
      current: () => this.connected && this.socket && this.identity ? { socket: this.socket, identity: this.identity } : null,
      known: () => this.known,
      failed: () => { void this.stop('transport_failed'); },
    });
  }

  receive(frame: ParentFrame): void {
    if (this.stopped) return;
    if (this.peer) this.peer.authenticate(frame.token);
    else if (frame.type !== 'init') { void this.stop('transport_failed'); return; }
    switch (frame.type) {
      case 'init':
        if (this.peer) { void this.stop('transport_failed'); return; }
        this.peer = new Peer(frame.token, this.host.write);
        diagnostic(this.peer, { type: 'diagnostic', stage: 'init', event: 'start' });
        this.renew(frame.lease_ms);
        void this.initialize(frame.creds).catch(() => this.stop('auth_store_failed'));
        return;
      case 'lease': this.renew(frame.lease_ms); return;
      case 'send': this.sends.submit(frame); return;
      case 'shutdown': void this.stop('shutdown'); return;
      case 'result': this.peer?.result(frame); return;
      case 'media_get': case 'media_ack': case 'media_error': this.media.receive(frame); return;
      default: assertNever(frame);
    }
  }

  private async initialize(creds: string | null): Promise<void> {
    if (!this.peer) return;
    this.auth = new ParentAuth(this.peer, creds, fault => { this.authFailed(fault); });
    if (!this.auth.state.creds.registered) {
      this.pairDeadline = Date.now() + 120_000;
      this.pairTimer = setTimeout(() => { void this.stop('transport_failed'); }, 120_000);
    }
    await this.auth.save();
    if (!this.stopped) this.open();
  }

  private authFailed(fault: BridgeFault): void {
    void this.stop(fault.code === 'auth_read_unavailable' ? 'auth_read_unavailable' : 'auth_store_failed', fault.request);
  }

  private renew(ms: number): void {
    clearTimeout(this.lease);
    this.lease = setTimeout(() => { void this.stop('lease_expired'); }, ms);
  }

  private open(): void {
    if (this.stopped || !this.auth) return;
    const socket = this.host.factory(this.auth);
    this.socket = socket;
    this.detach = socket.onAck(ack => { if (!this.stopped && this.socket === socket) this.sends.ack(socket, ack); });
    socket.ev.on('creds.update', update => {
      if (!this.stopped && this.socket === socket) void this.auth?.save(update);
    });
    socket.ev.on('connection.update', update => {
      if (!this.stopped && this.socket === socket) {
        void this.connection(socket, update).catch(() => this.stop('auth_store_failed'));
      }
    });
    socket.ev.on('messages.upsert', event => {
      if (this.stopped || this.socket !== socket || !this.connected) return;
      const reasons = new Set<DropReason>();
      const accepted = notifyText(event, this.identity, reason => { reasons.add(reason); }, this.media.offers);
      diagnostic(this.peer, { type: 'diagnostic', stage: 'intake', event: 'finished', count: accepted.length, dropped: event.messages.length - accepted.length,
        event_kind: event.type, has_request_id: event.requestId !== undefined, ...(reasons.size === 0 ? {} : { drop_reasons: [...reasons] }) });
      for (const payload of accepted) this.emit(payload);
    });
    socket.ev.on('messages.update', updates => { if (!this.stopped) this.sends.updates(socket, updates); });
    this.emit({ type: 'ready' });
  }

  private async connection(socket: Transport, update: BaileysEventMap['connection.update']): Promise<void> {
    const parsedDisconnect = disconnectError.safeParse(update.lastDisconnect?.error);
    const statusCode = parsedDisconnect.success && parsedDisconnect.data.output.statusCode >= 0 && parsedDisconnect.data.output.statusCode <= 999
      ? parsedDisconnect.data.output.statusCode : undefined;
    diagnostic(this.peer, { type: 'diagnostic', stage: 'connection', event: 'update', connection_state: update.connection ?? 'unknown', qr_available: Boolean(update.qr),
      ...(statusCode === undefined ? {} : { status_code: statusCode }) });
    // Revoke intake synchronously before awaiting credential commits from this socket.
    if (this.closing.has(socket)) return;
    if (update.connection === 'close') {
      this.closing.add(socket); this.connected = false; this.identity = null; this.sends.disconnect(socket);
      this.media.close();
      clearTimeout(this.healthy);
    }
    await this.auth?.barrier();
    if (this.stopped || this.socket !== socket) return;
    if (update.qr && this.pairDeadline > Date.now()) this.emit({ type: 'qr', value: update.qr,
      expires_at: new Date(Math.min(this.pairDeadline, Date.now() + 20_000)).toISOString() });
    switch (update.connection) {
      case 'open': {
        if (this.closing.has(socket)) return;
        const identity = socketIdentity(socket.user);
        diagnostic(this.peer, { type: 'diagnostic', stage: 'identity', event: 'finished', identity_accepted: Boolean(identity) });
        if (!identity) { await this.stop('transport_failed'); return; }
        this.identity = identity;
        this.known = identity;
        this.connected = true;
        clearTimeout(this.pairTimer);
        // Only a connection that stays open resets the reconnect budget, so a flapping socket still ends.
        clearTimeout(this.healthy);
        this.healthy = setTimeout(() => { this.retries = 0; }, healthyMs);
        this.emit(identity);
        return;
      }
      case 'close': {
        const parsed = disconnectError.safeParse(update.lastDisconnect?.error);
        const code = parsed.success ? parsed.data.output.statusCode : 0;
        switch (code) {
          case 401: await this.stop('logged_out'); return;
          case 440: await this.stop('replaced'); return;
          case 403: await this.stop('forbidden'); return;
          default: await this.reopen(socket);
        }
        return;
      }
      case 'connecting': case undefined: return;
      default: assertNever(update.connection);
    }
  }

  private async release(socket: Transport): Promise<void> {
    this.detach?.(); this.detach = undefined;
    for (const event of ['creds.update', 'connection.update', 'messages.upsert', 'messages.update'] as const) {
      socket.ev.removeAllListeners(event);
    }
    await socket.end();
  }

  private async reopen(socket: Transport): Promise<void> {
    this.socket = undefined;
    clearTimeout(this.healthy);
    const timeout = setTimeout(() => { void this.stop('transport_failed'); }, 2000);
    await this.release(socket);
    clearTimeout(timeout);
    if (this.stopped) return;
    const base = reconnectMs[this.retries++];
    const delay = base === undefined ? undefined : Math.max(0, Math.round((this.host.jitter ?? defaultJitter)(base)));
    diagnostic(this.peer, { type: 'diagnostic', stage: 'reconnect', event: delay === undefined ? 'failure' : 'start',
      retry_count: this.retries, ...(delay === undefined ? {} : { delay_ms: delay }) });
    if (delay === undefined) { await this.stop('transport_failed'); return; }
    clearTimeout(this.reconnect);
    this.reconnect = setTimeout(() => {
      void this.auth?.barrier().then(() => this.open()).catch(() => this.stop('auth_store_failed'));
    }, delay);
  }

  private emit(payload: ChildPayload): void {
    try { this.peer?.emit(payload); } catch { void this.stop('transport_failed'); }
  }

  async stop(requested: CloseReason, failed?: AuthFailure): Promise<void> {
    if (this.stopped) return;
    const write = yieldsToWrite(requested) ? this.peer?.unsettledWrite() : undefined;
    const reason = write === undefined ? requested : 'auth_store_failed';
    const request = write ?? failed;
    diagnostic(this.peer, { type: 'diagnostic', stage: 'stop', event: 'finished', close_reason: reason });
    this.stopped = true;
    this.connected = false;
    clearTimeout(this.lease); clearTimeout(this.reconnect); clearTimeout(this.pairTimer); clearTimeout(this.healthy);
    this.auth?.close();
    this.sends.close();
    this.media.close();
    const force = setTimeout(() => this.finish(reason, request), 2000);
    try { if (this.socket) await this.release(this.socket); }
    catch { diagnostic(this.peer, { type: 'diagnostic', stage: 'stop', event: 'failure', close_reason: reason, error_kind: 'other' }); }
    clearTimeout(force);
    this.finish(reason, request);
  }
  private finished = false;
  private finish(reason: CloseReason, request?: AuthFailure): void {
    if (this.finished) return;
    this.finished = true;
    this.emit({ type: 'closed', reason, ...request });
    this.peer?.close();
    this.host.exit();
  }
}
