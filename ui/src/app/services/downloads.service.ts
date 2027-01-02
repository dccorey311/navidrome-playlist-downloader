import { inject, Injectable } from '@angular/core';
import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Observable, of, Subject } from 'rxjs';
import { catchError } from 'rxjs/operators';
import { MeTubeSocket } from './metube-socket.service';
import { Download, FormatCatalog, Status, State } from '../interfaces';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';

// Maximum number of /add or /retry requests to have in flight at once when
// queuing many items (batch import, picked playlist entries, Retry failed).
// Each one is a yt-dlp metadata extraction on the server, which must not be
// hit with hundreds at a time when a list is long.
export const ADD_REQUEST_CONCURRENCY = 4;

export interface BrowseEntry {
  url: string;
  title: string;
  duration: number | null;
}

export interface BrowseResult extends Status {
  title?: string;
  entries?: BrowseEntry[];
}

@Injectable({
  providedIn: 'root'
})
export class DownloadsService {
  private http = inject(HttpClient);
  private socket = inject(MeTubeSocket);
  loading = true;
  queue = new Map<string, Download>();
  done = new Map<string, Download>();
  queueChanged = new Subject<void>();
  doneChanged = new Subject<void>();
  ytdlOptionsChanged = new Subject<Record<string, unknown>>();
  configurationChanged = new Subject<Record<string, unknown>>();
  formatsChanged = new Subject<FormatCatalog>();
  updated = new Subject<void>();

  configuration: Record<string, unknown> = {};
  // Words for the type, quality and format columns; null until the server sends them.
  formats: FormatCatalog | null = null;

  constructor() {
    this.socket.fromEvent('all')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      this.loading = false;
      const data: [[string, Download][], [string, Download][]] = JSON.parse(strdata);
      // Sent again whenever a phone wakes up: what was ticked before stays ticked.
      const refill = (list: Map<string, Download>, entries: [string, Download][]) => {
        const old = new Map(list);
        list.clear();
        entries.forEach(([key, dl]) => list.set(key, { ...dl, checked: !!old.get(key)?.checked }));
      };
      refill(this.queue, data[0]);
      refill(this.done, data[1]);
      this.queueChanged.next();
      this.doneChanged.next();
    });
    this.socket.fromEvent('added')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data: Download = JSON.parse(strdata);
      this.queue.set(data.url, data);
      this.queueChanged.next();
    });
    this.socket.fromEvent('updated')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data: Download = JSON.parse(strdata);
      const dl: Download | undefined  = this.queue.get(data.url);
      // An 'added' event always precedes legitimate updates. If the row is
      // gone (canceled/completed already processed), this update is stale —
      // applying it would resurrect a ghost row until the next full refresh.
      if (!dl) {
        return;
      }
      data.checked = !!dl.checked;
      data.deleting = !!dl.deleting;
      this.queue.set(data.url, data);
      this.updated.next();
    });
    this.socket.fromEvent('completed')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data: Download = JSON.parse(strdata);
      this.queue.delete(data.url);
      this.done.set(data.url, data);
      this.queueChanged.next();
      this.doneChanged.next();
    });
    this.socket.fromEvent('canceled')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data: string = JSON.parse(strdata);
      this.queue.delete(data);
      this.queueChanged.next();
    });
    this.socket.fromEvent('cleared')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data: string = JSON.parse(strdata);
      this.done.delete(data);
      this.doneChanged.next();
    });
    this.socket.fromEvent('formats')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data: FormatCatalog = JSON.parse(strdata);
      this.formats = data;
      this.formatsChanged.next(data);
    });
    this.socket.fromEvent('configuration')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data = JSON.parse(strdata);
      console.debug("got configuration:", data);
      this.configuration = data;
      this.configurationChanged.next(data);
    });
    this.socket.fromEvent('ytdl_options_changed')
    .pipe(takeUntilDestroyed())
    .subscribe((strdata: string) => {
      const data = JSON.parse(strdata);
      this.ytdlOptionsChanged.next(data);
    });
  }

  handleHTTPError(error: HttpErrorResponse) {
    const msg = error.error instanceof ErrorEvent
      ? error.error.message
      : (typeof error.error === 'string'
          ? error.error
          : (error.error?.msg || error.error?.error || error.message || 'Request failed'));
    return of({ status: 'error', msg });
  }

  // The server decides everything else about a download. Empty times mean the whole song.
  public add(url: string, clip?: { start: string; end: string }) {
    const body: Record<string, string> = { url };
    if (clip?.start.trim()) body['clip_start'] = clip.start.trim();
    if (clip?.end.trim()) body['clip_end'] = clip.end.trim();
    return this.http.post<Status>('add', body).pipe(catchError(this.handleHTTPError));
  }

  public browse(url: string): Observable<BrowseResult> {
    return this.http.post<BrowseResult>('browse', { url }).pipe(catchError(this.handleHTTPError));
  }

  public retry(id: string) {
    return this.http.post<Status>('retry', { id: id }).pipe(
      catchError(this.handleHTTPError)
    );
  }

  public startById(ids: string[]) {
    return this.http.post<Status>('start', {ids: ids}).pipe(
      catchError(this.handleHTTPError)
    );
  }

  public delById(where: State, ids: string[], deleteFiles?: boolean) {
    const map = this[where];
    if (map) {
      for (const id of ids) {
        const obj = map.get(id);
        if (obj) {
          obj.deleting = true;
        }
      }
    }
    const body: Record<string, unknown> = {where: where, ids: ids};
    if (deleteFiles !== undefined) {
      body['delete_files'] = deleteFiles;
    }
    return this.http.post<Status>('delete', body).pipe(
      catchError((err: HttpErrorResponse) => {
        // Request failed — the rows would otherwise stay disabled forever
        // with no way to retry, since nothing ever clears `deleting`.
        if (map) {
          for (const id of ids) {
            const obj = map.get(id);
            if (obj) {
              obj.deleting = false;
            }
          }
        }
        (where === 'queue' ? this.queueChanged : this.doneChanged).next();
        return this.handleHTTPError(err);
      })
    );
  }

  public startByFilter(where: State, filter: (dl: Download) => boolean) {
    const ids: string[] = [];
    this[where].forEach((dl: Download) => { if (filter(dl)) ids.push(dl.url) });
    return this.startById(ids);
  }

  public cancelAdd() {
    return this.http.post<Status>('cancel-add', {}).pipe(
      catchError(this.handleHTTPError)
    );
  }

  uploadCookies(file: File) {
    const formData = new FormData();
    formData.append('cookies', file);
    return this.http.post<{ status: string; msg?: string }>('upload-cookies', formData).pipe(
      catchError(this.handleHTTPError)
    );
  }

  deleteCookies() {
    return this.http.post<{ status: string; msg?: string }>('delete-cookies', {}).pipe(
      catchError(this.handleHTTPError)
    );
  }

  getCookieStatus() {
    return this.http.get<{ status: string; has_cookies: boolean }>('cookie-status').pipe(
      catchError(this.handleHTTPError)
    );
  }
}
