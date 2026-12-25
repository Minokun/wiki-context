export function isStaleCsrfError(status: number, bodyText: string): boolean {
  return status === 403 && /X-WCTX-CSRF|X-WCTX-Admin-Token|session token/i.test(bodyText);
}
