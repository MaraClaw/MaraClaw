import { randomUUID, timingSafeEqual } from "node:crypto";
import { assertNever, BridgeFault, closedPayload, isRead, MAX_FRAME_BYTES, messagePayload } from "./protocol.js";
import type { AuthFailure, ChildFrame, ChildPayload, Json, ParentFrame } from "./protocol.js";
import { diagnostic, safeCategory } from "./diagnostics.js";
import type { Diagnostic } from "./diagnostics.js";
import { mediaPayload } from './media_protocol.js';

type AuthRequest = Extract<ChildPayload, { type: "auth_get" | "auth_set" | "creds_set" | "auth_list_ids" }>;
/** The fixed-enum category and a count an RPC reports; never ids, cursors or values. */
function rpcShape(payload: AuthRequest): Pick<Diagnostic, 'category' | 'categories'> & { readonly count: number } {
  switch (payload.type) {
    case 'auth_get': return { category: safeCategory(payload.category), categories: [], count: payload.ids.length };
    case 'auth_list_ids': return { category: safeCategory(payload.category), categories: [], count: payload.limit };
    case 'creds_set': return { category: 'creds', categories: [], count: 1 };
    case 'auth_set': return { category: 'other', count: payload.batches.reduce((n, batch) => n + Object.keys(batch.values).length, 0),
      categories: [...new Set(payload.batches.map(batch => safeCategory(batch.category)))] };
    default: return assertNever(payload);
  }
}
type Pending = { readonly request: AuthFailure; readonly resolve: (value: Json) => void; readonly reject: (error: BridgeFault) => void; readonly onClose: () => void; readonly timer: NodeJS.Timeout };
export class Peer {
  private readonly pending = new Map<string, Pending>();
  private active = true;
  private failedWrite: AuthFailure | undefined;
  constructor(readonly token: string, private readonly write: (line: string) => void) {}
  authenticate(token: string): void {
    const expected = Buffer.from(this.token);
    const received = Buffer.from(token);
    if (received.length !== expected.length || !timingSafeEqual(expected, received)) throw new BridgeFault();
  }
  emit(payload: ChildPayload, id = randomUUID()): void {
    if (!this.active) throw new BridgeFault();
    switch (payload.type) {
      case 'message': messagePayload.parse(payload); break;
      case 'closed': closedPayload.parse(payload); break;
      case 'media_chunk': case 'media_end': case 'media_error': mediaPayload.parse(payload); break;
    }
    const frame: ChildFrame = { ...payload, id, token: this.token };
    const line = JSON.stringify(frame);
    if (Buffer.byteLength(line) > MAX_FRAME_BYTES) throw new BridgeFault();
    this.write(`${line}\n`);
  }
  request(payload: AuthRequest): Promise<Json> {
    if (this.pending.size >= 128 || !this.active) return Promise.reject(new BridgeFault("auth_store_failed"));
    const id = randomUUID();
    const request: AuthFailure = { operation: payload.type, request_id: id };
    const started = performance.now();
    const { category, categories, count } = rpcShape(payload);
    const context = { type: 'diagnostic', stage: 'auth_rpc', operation: payload.type, category, categories, count, rpc_id: id } as const;
    diagnostic(this, { ...context, event: 'start' });
    return new Promise<Json>((resolve, reject) => {
      const fail = (error: BridgeFault): void => {
        if (!isRead(request.operation)) this.failedWrite ??= request;
        reject(error);
      };
      const timer = setTimeout(() => {
        this.pending.delete(id);
        diagnostic(this, { ...context, event: 'failure', error_kind: 'timeout', elapsed_ms: Math.round(performance.now() - started) });
        fail(new BridgeFault(isRead(request.operation) ? "auth_read_unavailable" : "auth_store_failed", request));
      }, 15_000);
      this.pending.set(id, { request, resolve: value => { diagnostic(this, { ...context, event: 'committed', elapsed_ms: Math.round(performance.now() - started) }); resolve(value); },
        reject: error => { diagnostic(this, { ...context, event: 'failure', error_kind: this.active ? 'parent_rejected' : 'closed', elapsed_ms: Math.round(performance.now() - started) }); fail(error); },
        onClose: () => { diagnostic(this, { ...context, event: 'failure', error_kind: 'closed', elapsed_ms: Math.round(performance.now() - started) }); }, timer });
      try { this.emit(payload, id); }
      catch {
        clearTimeout(timer);
        this.pending.delete(id);
        diagnostic(this, { ...context, event: 'failure', error_kind: 'other', elapsed_ms: Math.round(performance.now() - started) });
        fail(new BridgeFault("auth_store_failed", request));
      }
    });
  }
  /** The first write that failed or is still unanswered: its outcome is unknown, so it outranks any read fault. */
  unsettledWrite(): AuthFailure | undefined {
    if (this.failedWrite) return this.failedWrite;
    for (const { request } of this.pending.values()) if (!isRead(request.operation)) return request;
    return undefined;
  }
  result(frame: Extract<ParentFrame, { type: "result" }>): void {
    const pending = this.pending.get(frame.id);
    if (!pending) throw new BridgeFault();
    this.pending.delete(frame.id);
    clearTimeout(pending.timer);
    if (frame.ok && frame.error === null) { pending.resolve(frame.value); return; }
    const outage = frame.error === "auth_read_unavailable" && isRead(pending.request.operation);
    pending.reject(new BridgeFault(outage ? "auth_read_unavailable" : "auth_store_failed", pending.request));
  }
  close(): void {
    for (const pending of this.pending.values()) pending.onClose();
    this.active = false;
    for (const pending of this.pending.values()) {
      clearTimeout(pending.timer);
      pending.reject(new BridgeFault("auth_store_failed", pending.request));
    }
    this.pending.clear();
  }
}
