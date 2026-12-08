import type { JsonObject } from "../types";

export class Chat {
  constructor(
    public readonly id: string,
    public readonly type?: string,
    public readonly raw?: JsonObject,
  ) {}

  static fromApi(data?: JsonObject): Chat | undefined {
    if (!data) {
      return undefined;
    }

    const { id, chat_type: chatType } = data;
    if (typeof id !== "string") {
      return undefined;
    }

    return new Chat(id, typeof chatType === "string" ? chatType : undefined, data);
  }
}
