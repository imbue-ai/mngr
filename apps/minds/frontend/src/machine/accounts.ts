// How an account of a service is named and ordered wherever it is shown.

/** The key of a service's single unnamed account. */
export const DEFAULT_ACCOUNT = "";

const DEFAULT_ACCOUNT_LABEL = "Default account";

export function accountLabel(account: string): string {
  return account === DEFAULT_ACCOUNT ? DEFAULT_ACCOUNT_LABEL : account;
}

/** Named accounts alphabetically, the unnamed default last. */
export function compareAccountsForDisplay(left: string, right: string): number {
  const leftIsDefault = left === DEFAULT_ACCOUNT;
  const rightIsDefault = right === DEFAULT_ACCOUNT;
  if (leftIsDefault !== rightIsDefault) return leftIsDefault ? 1 : -1;
  return compareText(left.toLowerCase(), right.toLowerCase());
}

/** Order by code point, so an order never depends on the reader's locale. */
export function compareText(left: string, right: string): number {
  if (left === right) return 0;
  return left < right ? -1 : 1;
}
