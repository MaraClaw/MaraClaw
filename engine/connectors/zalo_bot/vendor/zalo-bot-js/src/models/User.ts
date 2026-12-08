import type { JsonObject } from "../types";

export class User {
  constructor(
    public readonly id: string,
    public readonly displayName?: string,
    public readonly accountName?: string,
    public readonly accountType?: string,
    public readonly isBot?: boolean,
    public readonly canJoinGroups?: boolean,
    public readonly raw?: JsonObject,
  ) {}

  static fromApi(data?: JsonObject): User | undefined {
    if (!data) {
      return undefined;
    }

    const {
      id,
      display_name: displayName,
      account_name: accountName,
      account_type: accountType,
      is_bot: isBot,
      can_join_groups: canJoinGroups,
    } = data;
    if (typeof id !== "string") {
      return undefined;
    }

    return new User(
      id,
      typeof displayName === "string" ? displayName : undefined,
      typeof accountName === "string" ? accountName : undefined,
      typeof accountType === "string" ? accountType : undefined,
      typeof isBot === "boolean" ? isBot : undefined,
      typeof canJoinGroups === "boolean" ? canJoinGroups : undefined,
      data,
    );
  }
}
