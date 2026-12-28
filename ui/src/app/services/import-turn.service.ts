import { HttpClient } from '@angular/common/http';
import { Injectable, computed, inject, signal } from '@angular/core';
import { EMPTY, Observable, catchError, exhaustMap, filter, tap, timer } from 'rxjs';

interface Turn {
  /** Who is using the importer; null when it is free. */
  holder: string | null;
  mine: boolean;
}

const URL = 'api/importer';
const POLL_MS = 5_000;
/** How often to tell the server that somebody is still busy on the page. */
const KEEP_MS = 60_000;

/** Whose turn it is to import playlists: one person at a time. The server decides. */
@Injectable({ providedIn: 'root' })
export class ImportTurnService {
  private http = inject(HttpClient);
  private readonly turn = signal<Turn>({ holder: null, mine: false });
  private kept = 0;

  readonly mine = computed(() => this.turn().mine);
  /** The other person using the importer, if there is one. */
  readonly other = computed(() => (this.turn().mine ? null : this.turn().holder));

  /** Keeps up with who it is, for as long as this is subscribed to. */
  watch(): Observable<Turn> {
    return timer(0, POLL_MS).pipe(
      filter(() => !document.hidden),
      exhaustMap(() => this.ask(this.http.get<Turn>(URL))),
    );
  }

  refresh() {
    this.ask(this.http.get<Turn>(URL)).subscribe();
  }

  /** The user did something on the page that the server doesn't see, like ticking a song. */
  keep() {
    const now = Date.now();
    if (this.mine() && now - this.kept >= KEEP_MS) {
      this.kept = now;
      this.ask(this.http.post<Turn>(URL, {})).subscribe();
    }
  }

  finish(): Observable<Turn> {
    return this.http.delete<Turn>(URL).pipe(tap((turn) => this.turn.set(turn)));
  }

  private ask(request: Observable<Turn>): Observable<Turn> {
    return request.pipe(
      tap((turn) => this.turn.set(turn)),
      catchError(() => EMPTY),
    );
  }
}
