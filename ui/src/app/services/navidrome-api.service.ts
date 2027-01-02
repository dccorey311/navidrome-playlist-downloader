import { HttpClient, HttpErrorResponse } from '@angular/common/http';
import { Injectable, inject } from '@angular/core';
import { Observable, map, repeat, retry, switchMap, takeWhile, throwError, timer } from 'rxjs';

export interface SourceTrack {
  title: string;
  artists: string[];
  album: string;
  duration_ms: number | null;
  /** The song's id where the playlist came from: a video id on YouTube. */
  source_id: string | null;
}

export interface Candidate {
  id: string;
  title: string;
  artist: string;
  album: string;
  duration_s: number;
  score: number;
}

export type MatchStatus = 'matched' | 'uncertain' | 'missing';

export interface ImportRow {
  index: number;
  source: SourceTrack;
  status: MatchStatus;
  candidates: Candidate[];
}

/** What every background job reports while it runs. */
export interface JobProgress {
  id: string;
  state: string;
  total: number;
  done: number;
  error: string | null;
}

export interface ImportJob extends JobProgress {
  playlist_name: string;
  source: 'spotify' | 'youtube' | '';
  warnings: string[];
  /** Only once the state is 'done', as what follows. */
  rows?: ImportRow[];
  /** The video that was sent to the download queue, by the row's index. */
  downloads?: Record<string, string>;
  search?: VideoSearch | null;
}

export interface Video {
  id: string;
  title: string;
  channel: string;
  duration_s: number | null;
  score: number;
  /** Why it can't be downloaded, such as having no album. */
  problem: string;
  url: string;
}

/** What YouTube has for a song: a clear match, choices to look at, or nothing. */
export interface VideoMatch {
  /** 'unchecked' when YouTube didn't answer. */
  status: MatchStatus | 'unchecked';
  choices: Video[];
  /** Why it isn't matched. */
  reason: string;
}

export interface VideoSearch extends JobProgress {
  /** Ended by the user before every song was looked up. */
  stopped?: boolean;
  results: (VideoMatch & { index: number })[];
}

export interface VideoRef {
  index: number;
  video_id: string;
}

export interface CreatedPlaylist {
  id: string;
  name: string;
  added: number;
  url: string;
}

export interface PlaylistSummary {
  id: string;
  name: string;
  song_count: number;
  duration_s: number;
  public: boolean;
  url: string;
}

export interface PlaylistTrack {
  index: number;
  id: string;
  title: string;
  artist: string;
  album: string;
  duration_s: number;
}

export interface PlaylistDetail extends PlaylistSummary {
  tracks: PlaylistTrack[];
}

const part = encodeURIComponent;
export const running = (job: JobProgress) => job.state !== 'done' && job.state !== 'error';

const ASK_MS = 1000;
/** How often to ask a server that is out of reach: about as long as a restart takes. */
const ATTEMPTS = 120;

const isOutOfReach = (err: unknown) =>
  err instanceof HttpErrorResponse && (err.status === 0 || err.status >= 502);

/** The work goes on without the page: a phone that wakes up offline just asks again. */
const patiently = <T>(request: Observable<T>) =>
  request.pipe(
    retry({
      count: ATTEMPTS,
      delay: (err) => (isOutOfReach(err) ? timer(ASK_MS) : throwError(() => err)),
    }),
  );

/** The API behind the Import playlist and My playlists tabs. */
@Injectable({ providedIn: 'root' })
export class NavidromeApi {
  private http = inject(HttpClient);

  startImport(url: string) {
    return this.http.post<ImportJob>('api/import', { url });
  }

  /** The review the user left off at, maybe on another device. */
  currentImport() {
    return patiently(this.http.get<{ id: string | null }>('api/import'));
  }

  importJob(id: string) {
    return patiently(this.http.get<ImportJob>(`api/import/${part(id)}`));
  }

  followImport(id: string): Observable<ImportJob> {
    return this.follow<ImportJob>(`api/import/${part(id)}`);
  }

  createPlaylist(
    jobId: string,
    body: { name: string; song_ids: string[]; public: boolean; append_to: string | null },
  ) {
    return this.http.post<CreatedPlaylist>(`api/import/${part(jobId)}/create`, body);
  }

  /** Match the songs without a certain match again; follow with followImport(). */
  checkAgain(jobId: string) {
    return this.http.post<ImportJob>(`api/import/${part(jobId)}/check-again`, {});
  }

  startSearch(jobId: string, rows: number[]) {
    return this.http.post<VideoSearch>(`api/import/${part(jobId)}/search`, { rows });
  }

  search(jobId: string) {
    return patiently(this.http.get<VideoSearch>(`api/import/${part(jobId)}/search`));
  }

  followSearch(jobId: string): Observable<JobProgress> {
    return this.follow<JobProgress>(`api/import/${part(jobId)}/search`);
  }

  cancelSearch(jobId: string) {
    return this.http.post(`api/import/${part(jobId)}/search/cancel`, {});
  }

  download(jobId: string, songs: VideoRef[]) {
    return this.http.post<{ queued: number }>(`api/import/${part(jobId)}/download`, { songs });
  }

  playlists(): Observable<PlaylistSummary[]> {
    return this.http
      .get<{ playlists: PlaylistSummary[] }>('api/playlists')
      .pipe(map((reply) => reply.playlists));
  }

  playlist(id: string) {
    return this.http.get<PlaylistDetail>(`api/playlists/${part(id)}`);
  }

  updatePlaylist(id: string, change: { name?: string; public?: boolean }) {
    return this.http.patch(`api/playlists/${part(id)}`, change);
  }

  removeTracks(id: string, entries: { index: number; id: string }[]) {
    return this.http.post(`api/playlists/${part(id)}/remove`, { entries });
  }

  reorder(id: string, songIds: string[]) {
    return this.http.put(`api/playlists/${part(id)}/tracks`, { song_ids: songIds });
  }

  deletePlaylist(id: string) {
    return this.http.delete(`api/playlists/${part(id)}`);
  }

  /** A job's progress until it finishes: as it happens, or by asking when a proxy blocks that. */
  private follow<T extends JobProgress>(path: string): Observable<T> {
    // One after another: on a slow line an answer can take longer than the pause.
    const poll = timer(0).pipe(
      switchMap(() => patiently(this.http.get<T>(path)).pipe(repeat({ delay: ASK_MS }))),
    );
    const live = new Observable<T>((subscriber) => {
      if (!window.EventSource) {
        return poll.subscribe(subscriber);
      }
      const source = new EventSource(`${path}/events`);
      source.onmessage = (message) => subscriber.next(JSON.parse(message.data));
      source.onerror = () => {
        source.close();
        subscriber.add(poll.subscribe(subscriber));
      };
      return () => source.close();
    });
    return live.pipe(takeWhile((job) => running(job), true));
  }
}
