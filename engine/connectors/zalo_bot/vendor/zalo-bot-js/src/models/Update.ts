import type { Bot, BotEvent } from "../core/Bot";
import type { JsonObject, JsonValue } from "../types";
import { Message } from "./Message";
import type { User } from "./User";

export interface ParsedCommand {
  name: string;
  argsRaw: string;
  args: string[];
}

export interface WebhookEventResult {
  eventName: string;
  message?: JsonObject;
}

export interface WebhookPayload {
  ok: boolean;
  result: WebhookEventResult;
}

export class Update {
  constructor(
    public readonly updateId?: number,
    public readonly message?: Message,
    public readonly raw?: JsonObject,
  ) {}

  get effectiveUser(): User | undefined {
    return this.message?.fromUser;
  }

  get eventTypes(): BotEvent[] {
    const eventTypes = new Set<BotEvent>();

    if (this.message) {
      eventTypes.add("message");
    }

    if (this.message?.text) {
      eventTypes.add("text");
      if (this.command) {
        eventTypes.add("command");
      }
    }

    if (this.message?.photoUrl) {
      eventTypes.add("photo");
    }

    if (this.message?.sticker) {
      eventTypes.add("sticker");
    }

    if (this.message?.voiceUrl) {
      eventTypes.add("voice");
    }

    return [...eventTypes];
  }

  hasEventType(eventType: string): boolean {
    return this.eventTypes.some((candidate) => candidate === eventType);
  }

  get command(): ParsedCommand | undefined {
    return parseCommand(this.message?.text, this.message?.bot?.cachedUser?.accountName);
  }

  static fromApi(data?: JsonObject, bot?: Bot): Update | undefined {
    if (!data) {
      return undefined;
    }

    // Handle new Zalo webhook format: { ok: true, result: { event_name, message } }
    const { ok, result, update_id: rawUpdateId, message } = data;
    if (ok === true && result && typeof result === "object" && !Array.isArray(result)) {
      const { message: wrappedMessage } = result;
      if (wrappedMessage) {
        return new Update(undefined, Message.fromApi(asJsonObject(wrappedMessage), bot), data);
      }
    }

    // Handle legacy polling format: { update_id, message }
    const updateId =
      typeof rawUpdateId === "number"
        ? rawUpdateId
        : typeof rawUpdateId === "string"
          ? Number.parseInt(rawUpdateId, 10)
          : undefined;

    return new Update(updateId, Message.fromApi(asJsonObject(message), bot), data);
  }
}

function asJsonObject(value: JsonValue | undefined): JsonObject | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return undefined;
  }

  return value;
}

export function parseCommand(text: string | undefined, botAccountName?: string): ParsedCommand | undefined {
  if (!text) {
    return undefined;
  }

  let normalized = text.trim();

  // Handle @mention in groups: strip "@BotName " prefix
  // If botAccountName is provided, use it for precise matching
  if (normalized.includes("@") && !normalized.startsWith("/")) {
    if (botAccountName) {
      // Precise match: @BotName followed by space
      const escapedName = botAccountName.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
      const mentionRegex = new RegExp(`^@${escapedName}\\s+`, "i");
      normalized = normalized.replace(mentionRegex, "");
    } else {
      // Fallback: match @ followed by non-space chars
      const mentionMatch = normalized.match(/^@[^\s/]+\s+/i);
      if (mentionMatch) {
        normalized = normalized.slice(mentionMatch[0].length);
      }
    }
  }

  if (!normalized.startsWith("/") || normalized.length <= 1) {
    return undefined;
  }

  const body = normalized.slice(1);
  const [rawName, ...rest] = body.split(/\s+/);
  const name = rawName?.trim();
  if (!name) {
    return undefined;
  }

  const argsRaw = rest.join(" ").trim();
  return {
    name,
    argsRaw,
    args: argsRaw ? argsRaw.split(/\s+/) : [],
  };
}
