import type { Bot } from "../core/Bot";
import type { JsonObject, JsonValue } from "../types";
import { Chat } from "./Chat";
import { User } from "./User";

export interface MessageInit {
  bot?: Bot | undefined;
  messageId: string;
  date: Date;
  chat: Chat;
  messageType?: string | undefined;
  text?: string | undefined;
  sticker?: string | undefined;
  photoUrl?: string | undefined;
  voiceUrl?: string | undefined;
  caption?: string | undefined;
  fromUser?: User | undefined;
  admin?: boolean | undefined;
  raw?: JsonObject | undefined;
}

export class Message {
  readonly bot?: Bot | undefined;
  readonly messageId: string;
  readonly date: Date;
  readonly chat: Chat;
  readonly messageType: string;
  readonly text?: string | undefined;
  readonly sticker?: string | undefined;
  readonly photoUrl?: string | undefined;
  readonly voiceUrl?: string | undefined;
  readonly caption?: string | undefined;
  readonly fromUser?: User | undefined;
  readonly admin: boolean;
  readonly raw?: JsonObject | undefined;

  constructor(init: MessageInit) {
    this.bot = init.bot;
    this.messageId = init.messageId;
    this.date = init.date;
    this.chat = init.chat;
    this.messageType = init.messageType ?? "CHAT_MESSAGE";
    this.text = init.text;
    this.sticker = init.sticker;
    this.photoUrl = init.photoUrl;
    this.voiceUrl = init.voiceUrl;
    this.caption = init.caption;
    this.fromUser = init.fromUser;
    this.admin = init.admin ?? false;
    this.raw = init.raw;
  }

  static fromApi(data?: JsonObject, bot?: Bot): Message | undefined {
    if (!data) {
      return undefined;
    }

    const { message_id: rawMessageId, chat: rawChat } = data;
    const messageId =
      typeof rawMessageId === "string"
        ? rawMessageId
        : typeof rawMessageId === "number"
          ? String(rawMessageId)
          : undefined;
    if (!messageId) {
      return undefined;
    }

    const chat = Chat.fromApi(asJsonObject(rawChat));
    if (!chat) {
      return undefined;
    }

    const {
      date,
      from,
      message_type: messageType,
      text,
      sticker,
      photo_url: photoUrl,
      voice_url: voiceUrl,
      caption,
    } = data;
    const timestamp = typeof date === "number" ? date : Date.now();
    const fromUser = User.fromApi(asJsonObject(from));

    return new Message({
      bot,
      messageId,
      date: new Date(timestamp),
      chat,
      messageType: typeof messageType === "string" ? messageType : undefined,
      text: typeof text === "string" ? text : undefined,
      sticker: typeof sticker === "string" ? sticker : undefined,
      photoUrl: typeof photoUrl === "string" ? photoUrl : undefined,
      voiceUrl: typeof voiceUrl === "string" ? voiceUrl : undefined,
      caption: typeof caption === "string" ? caption : undefined,
      fromUser,
      admin: bot?.isAdmin(fromUser?.id),
      raw: data,
    });
  }

  replyText(text: string): Promise<Message> {
    return this.requireBot().sendMessage(this.chat.id, text);
  }

  replyPhoto(photo: string, caption = ""): Promise<Message> {
    return this.requireBot().sendPhoto(this.chat.id, caption, photo);
  }

  replySticker(sticker: string): Promise<Message> {
    return this.requireBot().sendSticker(this.chat.id, sticker);
  }

  replyAction(action: string): Promise<boolean> {
    return this.requireBot().sendChatAction(this.chat.id, action);
  }

  replyVoice(voiceUrl: string): Promise<Message> {
    return this.requireBot().sendVoice(this.chat.id, voiceUrl);
  }

  private requireBot(): Bot {
    if (!this.bot) {
      throw new Error("Message is not bound to a bot instance.");
    }

    return this.bot;
  }
}

function asJsonObject(value: JsonValue | undefined): JsonObject | undefined {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return undefined;
  }

  return value;
}
