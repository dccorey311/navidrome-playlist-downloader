import { HttpErrorResponse } from '@angular/common/http';

/** What to tell the user about a failed request. The server words its refusals for them. */
export function errorMessage(err: unknown): string {
  if (err instanceof HttpErrorResponse) {
    if (err.status === 0) {
      return "Can't reach the server. Check your connection.";
    }
    return err.error?.error || err.error?.msg || `Request failed (${err.status}).`;
  }
  return err instanceof Error ? err.message : 'Something went wrong.';
}
