import { HttpClient, HttpErrorResponse, HttpInterceptorFn } from '@angular/common/http';
import { Injectable, inject, signal } from '@angular/core';
import { Observable, catchError, map, of, switchMap, tap, throwError } from 'rxjs';
import { errorMessage } from '../error-message';

export interface SessionInfo {
  username: string;
  csrf_token: string;
  max_tracks: number;
  navidrome_url: string;
}

type SessionReply = { authenticated: false } | ({ authenticated: true } & SessionInfo);

/** Who is logged in. The session itself is a cookie this page cannot read. */
@Injectable({ providedIn: 'root' })
export class SessionService {
  private http = inject(HttpClient);

  /** null while nobody is logged in. */
  readonly info = signal<SessionInfo | null>(null);
  /** Whether the server has answered once, so the login form doesn't flash up. */
  readonly ready = signal(false);
  readonly error = signal('');
  /** Why somebody who was logged in sees the login page. */
  readonly notice = signal('');

  /** Ask the server; emits whether there is a session. An unreachable server changes nothing. */
  check(): Observable<boolean> {
    return this.http.get<SessionReply>('api/session').pipe(
      map((reply) => {
        if (!reply.authenticated && this.info()) {
          this.expire();
        }
        this.info.set(reply.authenticated ? reply : null);
        this.error.set('');
        this.ready.set(true);
        return reply.authenticated;
      }),
      catchError((err: HttpErrorResponse) => {
        this.error.set(errorMessage(err));
        this.ready.set(true);
        return of(this.info() !== null);
      }),
    );
  }

  login(username: string, password: string): Observable<SessionInfo> {
    return this.http.post<SessionInfo>('api/login', { username, password }).pipe(
      tap((info) => {
        this.error.set('');
        this.notice.set('');
        this.info.set(info);
      }),
    );
  }

  logout(): void {
    // The session may already be gone, which is as good as logged out.
    this.http
      .post('api/logout', {})
      .pipe(catchError(() => of(null)))
      .subscribe(() => this.end());
  }

  end(): void {
    this.info.set(null);
  }

  expire(reason = 'Your login has ended. Please log in again.'): void {
    this.notice.set(`${reason} Your import and the downloads are still there.`);
    this.end();
  }
}

const isTokenError = (err: unknown) =>
  err instanceof HttpErrorResponse &&
  err.status === 403 &&
  String(err.error?.error ?? '').startsWith('Security token');

/** Sends the CSRF token with every change, and returns to the login page once the session is gone. */
export const sessionInterceptor: HttpInterceptorFn = (req, next) => {
  if (req.url === 'api/login' || req.url === 'api/session') {
    return next(req);
  }
  const session = inject(SessionService);
  const send = () => {
    const token = req.method === 'GET' ? undefined : session.info()?.csrf_token;
    return next(token ? req.clone({ setHeaders: { 'X-CSRF-Token': token } }) : req);
  };
  return send().pipe(
    catchError((err: unknown) => {
      if (err instanceof HttpErrorResponse && err.status === 401) {
        session.expire(err.error?.error);
      } else if (isTokenError(err)) {
        // Another tab has logged in again: this one still has the old token.
        return session.check().pipe(switchMap((ok) => (ok ? send() : throwError(() => err))));
      }
      return throwError(() => err);
    }),
  );
};
