export interface ParsedImaCredentials {
  clientId?: string;
  apiKey?: string;
}

/**
 * Parse labeled Tencent ima credentials copied from the ima desktop client's
 * "一键复制" button (e.g. `API Key: ...\nClient ID: ...`) or HTTP header names.
 * Returns null when neither labeled field is present so bare single-field pastes
 * remain untouched.
 */
export function parseImaClipboardCredentials(raw: string): ParsedImaCredentials | null {
  const text = String(raw || "");
  if (!text.trim()) return null;

  const clientIdMatch = text.match(
    /(?:Client\s*ID|ima-openapi-clientid)\s*[:：]\s*["']?([^\s"']{4,})["']?/i,
  );
  const apiKeyMatch = text.match(
    /(?:API\s*Key|ima-openapi-apikey)\s*[:：]\s*["']?([^\s"']{4,})["']?/i,
  );

  const clientId = clientIdMatch?.[1]?.trim();
  const apiKey = apiKeyMatch?.[1]?.trim();

  if (!clientId && !apiKey) return null;
  const result: ParsedImaCredentials = {};
  if (clientId) result.clientId = clientId;
  if (apiKey) result.apiKey = apiKey;
  return result;
}
