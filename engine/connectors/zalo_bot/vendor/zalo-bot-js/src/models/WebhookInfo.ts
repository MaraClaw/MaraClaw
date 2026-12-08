import type { JsonObject } from "../types";

export interface WebhookVerificationResult {
  ok: boolean;
  url: string;
  outcome: string;
  hint?: string | undefined;
}

export interface WebhookResult {
  url: string;
  updatedAt?: number | undefined;
  verification?: WebhookVerificationResult | undefined;
  raw?: JsonObject | undefined;
}

export class WebhookInfo {
  constructor(
    public readonly url: string,
    public readonly updatedAt?: string,
    public readonly raw?: JsonObject,
  ) {}

  static fromApi(data?: JsonObject): WebhookInfo | undefined {
    if (!data) {
      return undefined;
    }

    const { url, updated_at: updatedAt } = data;
    if (typeof url !== "string") {
      return undefined;
    }

    return new WebhookInfo(url, typeof updatedAt === "string" ? updatedAt : undefined, data);
  }
}

export class WebhookResultModel {
  constructor(
    public readonly url: string,
    public readonly updatedAt?: number,
    public readonly verification?: WebhookVerificationResult,
    public readonly raw?: JsonObject,
  ) {}

  static fromApi(data?: JsonObject): WebhookResultModel | undefined {
    if (!data) {
      return undefined;
    }

    const { url, updated_at: updatedAt, verification: verificationRaw } = data;
    if (typeof url !== "string") {
      return undefined;
    }

    const { ok, url: verificationUrl, outcome, hint } =
      verificationRaw && typeof verificationRaw === "object" && !Array.isArray(verificationRaw)
        ? verificationRaw
        : {};
    const verification: WebhookVerificationResult | undefined = verificationRaw
      ? {
          ok: typeof ok === "boolean" ? ok : false,
          url: typeof verificationUrl === "string" ? verificationUrl : url,
          outcome: typeof outcome === "string" ? outcome : "",
          hint: typeof hint === "string" ? hint : undefined,
        }
      : undefined;

    return new WebhookResultModel(
      url,
      typeof updatedAt === "number" ? updatedAt : undefined,
      verification,
      data,
    );
  }
}

export interface TestWebhookResult {
  ok: boolean;
  url: string;
  outcome: string;
  hint?: string | undefined;
}

export class TestWebhookResultModel {
  constructor(
    public readonly ok: boolean,
    public readonly url: string,
    public readonly outcome: string,
    public readonly hint?: string,
    public readonly raw?: JsonObject,
  ) {}

  static fromApi(data?: JsonObject): TestWebhookResultModel | undefined {
    const { ok, result } = data ?? {};
    if (!result) {
      return undefined;
    }

    const { url, outcome, hint } =
      typeof result === "object" && !Array.isArray(result) ? result : {};

    return new TestWebhookResultModel(
      typeof ok === "boolean" ? ok : false,
      typeof url === "string" ? url : "",
      typeof outcome === "string" ? outcome : "",
      typeof hint === "string" ? hint : undefined,
      data,
    );
  }
}
